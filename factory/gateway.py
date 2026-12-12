"""Model gateway: the only way any role reaches a language model.

Speaks the OpenAI-compatible chat-completions protocol, so switching provider
or model is a change of environment variables (base URL, key, model name).
Rules enforced here (constitution OR1, C§8.2, workflow W§0.4, W§7.2):

- Only allow-listed models; anything containing "claude" or "opus" is refused,
  before any request is sent and again if the provider reports such a model.
- Every successful call is recorded in the ledger with usage exactly as the
  provider reported it ("unavailable" when missing); every refusal or failed
  call is recorded as a failure. Nothing is estimated.
- Every prompt and response is saved as evidence (with secrets redacted) under
  the run's evidence folder, which lives in factory-logs/ during a real run.
- The API key is never logged, stored or put in an exception message.
- Rate limits: honours Retry-After, backs off, optional minimum interval.
"""

from __future__ import annotations

import json
import os
import re
import socket
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlparse

from factory.ledger import UNAVAILABLE, LedgerWriter
from factory.roles import ROLES, Permissions, load_contract, parse_output, validate_output

FORBIDDEN_MODEL = re.compile(r"claude|opus", re.IGNORECASE)
SECRET_PATTERNS = (
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{8,}"),
    re.compile(r"sk-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"npm_[A-Za-z0-9]{20,}"),
    re.compile(r"_authToken=[^\s\"']+"),
)
REDACTED = "[REDACTED]"
AGENT_LOG = "agent-log.txt"
MAX_STORED_CHARS = 400_000

# transport(url, headers, body, timeout) -> (status, headers, body)
Transport = Callable[[str, Mapping[str, str], bytes, float], Tuple[int, Mapping[str, str], bytes]]


class GatewayError(Exception):
    """Configuration or usage error."""


class ModelRefused(GatewayError):
    """The model is forbidden or not on the allowlist."""


class ModelCallFailed(GatewayError):
    """The provider could not be reached or kept failing after retries."""


class InvalidModelOutput(GatewayError):
    """The model never produced output that passes the role contract."""


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def _split(value: Optional[str]) -> List[str]:
    return [item.strip() for item in (value or "").split(",") if item.strip()]


@dataclass(frozen=True)
class GatewayConfig:
    """Endpoint, models and limits. Build with :meth:`from_env` in real runs."""

    base_url: str
    models: Mapping[str, Tuple[str, ...]]  # role -> (primary, fallback, ...)
    allowed: FrozenSet[str]
    api_key: str = field(default="", repr=False)
    timeout_s: float = 120.0
    max_retries: int = 3
    backoff_s: float = 2.0
    max_backoff_s: float = 60.0
    min_interval_s: float = 0.0
    json_mode: bool = False
    temperature: float = 0.2
    max_tokens: Optional[int] = None

    def __post_init__(self) -> None:
        parsed = urlparse(self.base_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise GatewayError("base URL must be http(s)://host[:port][/path]")
        for name in self.allowed:
            if FORBIDDEN_MODEL.search(name):
                raise ModelRefused(f"model {name!r} is forbidden at runtime (no Claude, no Opus)")
        for role in ROLES:
            chain = tuple(self.models.get(role, ()))
            if not chain:
                raise GatewayError(f"no model configured for {role}")
            for name in chain:
                if FORBIDDEN_MODEL.search(name):
                    raise ModelRefused(f"model {name!r} is forbidden at runtime (no Claude, no Opus)")
                if name not in self.allowed:
                    raise ModelRefused(f"model {name!r} for {role} is not on the allowlist")
        if self.max_retries < 0 or self.timeout_s <= 0:
            raise GatewayError("max_retries must be >= 0 and timeout_s > 0")

    @property
    def provider(self) -> str:
        return urlparse(self.base_url).hostname or "unknown"

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "GatewayConfig":
        """Read FACTORY_LLM_* variables (see .env.example)."""
        env = os.environ if env is None else env
        base_url, model = env.get("FACTORY_LLM_BASE_URL", ""), env.get("FACTORY_LLM_MODEL", "")
        if not base_url or not model:
            raise GatewayError("set FACTORY_LLM_BASE_URL and FACTORY_LLM_MODEL")
        fallbacks = _split(env.get("FACTORY_LLM_FALLBACK_MODELS"))
        models: Dict[str, Tuple[str, ...]] = {}
        for role in ROLES:
            primary = env.get(f"FACTORY_LLM_MODEL_{role.upper()}") or model
            models[role] = tuple([primary] + [f for f in fallbacks if f != primary])
        used = {name for chain in models.values() for name in chain}
        allowed = frozenset(_split(env.get("FACTORY_LLM_ALLOWED_MODELS")) or used)

        def number(key: str, default: float) -> float:
            raw = env.get(key)
            try:
                return float(raw) if raw else default
            except ValueError:
                raise GatewayError(f"{key} must be a number") from None

        max_tokens = env.get("FACTORY_LLM_MAX_TOKENS")
        return cls(
            base_url=base_url,
            api_key=env.get("FACTORY_LLM_API_KEY", ""),
            models=models,
            allowed=allowed,
            timeout_s=number("FACTORY_LLM_TIMEOUT_S", 120.0),
            max_retries=int(number("FACTORY_LLM_MAX_RETRIES", 3)),
            min_interval_s=number("FACTORY_LLM_MIN_INTERVAL_S", 0.0),
            json_mode=env.get("FACTORY_LLM_JSON_MODE", "").lower() in ("1", "true", "yes"),
            max_tokens=int(max_tokens) if max_tokens else None,
        )


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------


def urllib_transport(url: str, headers: Mapping[str, str], body: bytes, timeout: float):
    request = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers or {}), exc.read() if exc.fp else b""


@dataclass(frozen=True)
class ChatResult:
    content: str
    model: str
    reported_model: Optional[str]
    usage: Mapping[str, Any]
    latency_ms: float
    event: Mapping[str, Any]


# ---------------------------------------------------------------------------
# Gateway
# ---------------------------------------------------------------------------


class ModelGateway:
    """Owned by the orchestrator; records everything through its LedgerWriter."""

    def __init__(
        self,
        config: GatewayConfig,
        writer: LedgerWriter,
        *,
        transport: Transport = urllib_transport,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not isinstance(writer, LedgerWriter):
            raise GatewayError("the gateway records through the orchestrator's LedgerWriter")
        self.config = config
        self._writer = writer
        self._transport = transport
        self._sleep = sleep
        self._clock = clock
        self._last_call: Optional[float] = None

    # -- one chat completion ------------------------------------------------

    def chat(
        self,
        role: str,
        messages: Sequence[Mapping[str, str]],
        *,
        model: Optional[str] = None,
        task_id: Optional[str] = None,
    ) -> ChatResult:
        if role not in ROLES:
            raise GatewayError(f"unknown role {role!r}")
        model = model or self.config.models[role][0]
        self._refuse_unless_allowed(role, model, task_id, "requested model")

        body: Dict[str, Any] = {"model": model, "messages": [dict(m) for m in messages],
                                "temperature": self.config.temperature}
        if self.config.json_mode:
            body["response_format"] = {"type": "json_object"}
        if self.config.max_tokens:
            body["max_tokens"] = self.config.max_tokens
        data = json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/json", "User-Agent": "hems-software-factory/1.0 (+https://github.com/Hems93/software-factory)"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        url = self.config.base_url.rstrip("/") + "/chat/completions"

        attempts: List[Dict[str, Any]] = []
        for attempt in range(self.config.max_retries + 1):
            self._respect_min_interval()
            started = self._clock()
            status, response_headers, raw, error = None, {}, b"", None
            try:
                status, response_headers, raw = self._transport(url, headers, data, self.config.timeout_s)
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as exc:
                error = self._redact(f"{type(exc).__name__}: {exc}")
            latency = round((self._clock() - started) * 1000, 3)
            self._last_call = self._clock()
            attempts.append({"attempt": attempt + 1, "status": status, "error": error, "latency_ms": latency})

            if status == 200:
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                    content = parsed["choices"][0]["message"]["content"]
                    if not isinstance(content, str):
                        raise TypeError("message content is not text")
                except (ValueError, KeyError, IndexError, TypeError) as exc:
                    attempts[-1]["error"] = f"malformed provider response: {type(exc).__name__}"
                    break  # a provider that answers 200 with garbage will not fix itself by retrying
                reported = parsed.get("model") if isinstance(parsed.get("model"), str) else None
                if reported and FORBIDDEN_MODEL.search(reported):
                    self._record_failure(role, task_id, "model_refused", model,
                                         {"reason": f"provider reported forbidden model {reported!r}"},
                                         body, parsed, attempts)
                    raise ModelRefused(f"provider answered with forbidden model {reported!r}")
                usage = parsed.get("usage") if isinstance(parsed.get("usage"), dict) else None
                evidence = self._store_record(role, model, body, parsed, attempts)
                event = self._writer.record_model_call(
                    actor=role, provider=self.config.provider, model=model, version=reported,
                    usage=_openai_usage(usage), latency_ms=latency, task_id=task_id, evidence=[evidence],
                )
                self._log(event["seq"], role, task_id, model, "ok",
                          f"{latency:.0f} ms, tokens in/out {event['payload']['tokens_in']}/"
                          f"{event['payload']['tokens_out']}, attempts {len(attempts)}", evidence)
                return ChatResult(content, model, reported, event["payload"], latency, event)

            retryable = status is None or status == 429 or status >= 500
            if not retryable or attempt == self.config.max_retries:
                break
            self._sleep(self._delay(attempt, response_headers))

        self._record_failure(role, task_id, "model_call_failed", model,
                             {"reason": "provider did not return a usable response"},
                             body, raw.decode("utf-8", "replace")[:4000] if raw else None, attempts)
        raise ModelCallFailed(f"{model} failed after {len(attempts)} attempt(s); last status {attempts[-1]['status']}")

    # -- one validated role action -------------------------------------------

    def request_action(
        self,
        context: Mapping[str, Any],
        permissions: Permissions,
        *,
        task_id: Optional[str] = None,
        history: Sequence[Mapping[str, str]] = (),
    ) -> Dict[str, Any]:
        """Ask the role's model for one action and return it only if it passes the contract.

        ``history`` carries the earlier turns of this invocation (action, result).
        W§7.2: retry once on the same model with the errors attached, then
        each fallback model; then record a failure and raise.
        """
        role = context["role"]
        chain = self.config.models[role]
        base = build_messages(context) + [dict(m) for m in history]
        plan = [(chain[0], False), (chain[0], True)] + [(name, True) for name in chain[1:]]
        last_reply: Optional[str] = None
        last_errors: List[str] = []
        for model, with_feedback in plan:
            messages = list(base)
            if with_feedback and last_reply is not None:
                messages += [{"role": "assistant", "content": last_reply},
                             {"role": "user", "content": feedback_message(last_errors)}]
            try:
                result = self.chat(role, messages, model=model, task_id=task_id)
            except ModelCallFailed as exc:
                last_errors = [str(exc)]
                continue
            errors = validate_output(result.content, context=context, permissions=permissions)
            if not errors:
                output, _ = parse_output(result.content)
                return output  # type: ignore[return-value]
            last_reply, last_errors = result.content, errors
        event = self._writer.append("failure", actor=role, task_id=task_id, payload={
            "kind": "invalid_model_output", "classification": "FC-3", "errors": last_errors[:20],
            "models_tried": [model for model, _ in plan],
        })
        self._log(event["seq"], role, task_id, chain[0], "invalid_output", "; ".join(last_errors[:3]))
        raise InvalidModelOutput("; ".join(last_errors[:5]))

    # -- totals for reporting ---------------------------------------------------

    def usage_totals(self) -> Dict[str, Dict[str, int]]:
        return usage_from_ledger(self._writer.path)

    # -- internals --------------------------------------------------------------

    def _refuse_unless_allowed(self, role: str, model: str, task_id: Optional[str], what: str) -> None:
        reason = None
        if FORBIDDEN_MODEL.search(model):
            reason = "forbidden at runtime (no Claude, no Opus)"
        elif model not in self.config.allowed:
            reason = "not on the allowlist"
        if reason:
            event = self._writer.append("failure", actor=role, task_id=task_id, payload={
                "kind": "model_refused", "classification": "FC-1", "model": model, "reason": f"{what} {reason}",
            })
            self._log(event["seq"], role, task_id, model, "refused", reason)
            raise ModelRefused(f"{model!r}: {reason}")

    def _respect_min_interval(self) -> None:
        if self.config.min_interval_s and self._last_call is not None:
            wait = self.config.min_interval_s - (self._clock() - self._last_call)
            if wait > 0:
                self._sleep(wait)

    def _delay(self, attempt: int, headers: Mapping[str, str]) -> float:
        for key, value in headers.items():
            if key.lower() == "retry-after":
                try:
                    return min(max(float(value), 0.0), self.config.max_backoff_s)
                except ValueError:
                    break
        return min(self.config.backoff_s * (2 ** attempt), self.config.max_backoff_s)

    def _redact(self, text: str) -> str:
        if self.config.api_key and len(self.config.api_key) >= 4:
            text = text.replace(self.config.api_key, REDACTED)
        for pattern in SECRET_PATTERNS:
            text = pattern.sub(REDACTED, text)
        return text

    def _store_record(self, role: str, model: str, request: Any, response: Any,
                      attempts: Sequence[Mapping[str, Any]]) -> Path:
        record = {"role": role, "model": model, "provider": self.config.provider,
                  "endpoint_path": "/chat/completions", "request": request, "response": response,
                  "attempts": list(attempts)}
        text = self._redact(json.dumps(record, indent=2, ensure_ascii=False))
        if len(text) > MAX_STORED_CHARS:
            text = text[:MAX_STORED_CHARS] + "\n... [truncated by the gateway]\n"
        path = (self._writer.evidence_root / "model_calls" /
                f"{self._writer.last_seq + 1:06d}-{role}-{uuid.uuid4().hex[:8]}.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        return path

    def _record_failure(self, role, task_id, kind, model, extra, request, response, attempts) -> None:
        evidence = self._store_record(role, model, request, response, attempts)
        payload = {"kind": kind, "model": model, "provider": self.config.provider, "attempts": attempts, **extra}
        event = self._writer.append("failure", actor=role, task_id=task_id,
                                    payload=json.loads(self._redact(json.dumps(payload))), evidence=[evidence])
        self._log(event["seq"], role, task_id, model, kind,
                  f"{len(attempts)} attempt(s), last status {attempts[-1]['status'] if attempts else None}", evidence)

    def _log(self, seq: int, role: str, task_id: Optional[str], model: str, outcome: str,
             detail: str, evidence: Optional[Path] = None) -> None:
        """Human-readable agent log next to the ledger (the ledger stays the authority)."""
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        ref = f" | {evidence.relative_to(self._writer.evidence_root).as_posix()}" if evidence else ""
        line = self._redact(f"{stamp} | ledger #{seq} | {role:<8} | {task_id or '-':<6} | {model} | "
                            f"{outcome} | {detail}{ref}").replace("\n", " ")
        with (self._writer.path.parent / AGENT_LOG).open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _openai_usage(usage: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """Map OpenAI-style usage to the ledger's fields without inventing values."""
    if usage is None:
        return None
    mapped: Dict[str, Any] = {}
    for source, target in (("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens")):
        value = usage.get(source)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            mapped[target] = value
    return mapped


def build_messages(context: Mapping[str, Any]) -> List[Dict[str, str]]:
    """System prompt = frozen brief + output contract; user message = the context package."""
    contract = load_contract(context["role"])
    system = (
        context["brief"].rstrip()
        + "\n\n## Reply format\n"
        + "Reply with exactly one JSON object and nothing else: no prose, no code fences.\n"
        + f"Allowed actions now: {', '.join(context['allowed_actions'])}.\n"
        + "The object must satisfy this JSON Schema (role_output/1):\n"
        + json.dumps(contract.output_schema, separators=(",", ":"))
    )
    package = {key: value for key, value in context.items() if key != "brief"}
    return [{"role": "system", "content": system},
            {"role": "user", "content": json.dumps(package, ensure_ascii=False)}]


def feedback_message(errors: Sequence[str]) -> str:
    return ("Your previous reply was rejected by the orchestrator:\n- " + "\n- ".join(errors[:10])
            + "\nReply again with exactly one corrected JSON object and nothing else.")


def usage_from_ledger(path: Path) -> Dict[str, Dict[str, int]]:
    """Running totals per model, rebuilt from recorded model_call events (restart-safe)."""
    totals: Dict[str, Dict[str, int]] = {}
    for line in Path(path).read_text("utf-8").splitlines():
        event = json.loads(line)
        if event.get("type") != "model_call":
            continue
        payload = event["payload"]
        entry = totals.setdefault(payload["model"], {"calls": 0, "input_tokens": 0, "output_tokens": 0,
                                                     "calls_without_usage": 0})
        entry["calls"] += 1
        if payload["tokens_in"] == UNAVAILABLE or payload["tokens_out"] == UNAVAILABLE:
            entry["calls_without_usage"] += 1
        if payload["tokens_in"] != UNAVAILABLE:
            entry["input_tokens"] += payload["tokens_in"]
        if payload["tokens_out"] != UNAVAILABLE:
            entry["output_tokens"] += payload["tokens_out"]
    return totals
