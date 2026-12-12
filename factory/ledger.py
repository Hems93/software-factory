"""Trust and Evidence Ledger: an append-only, hash-chained JSONL event log.

Implements constitution C§8 (Run Ledger) and C§9.3 (evidence integrity), and
workflow W§0.1 (the orchestrator is the only ledger writer).

Guarantees
- Append-only: the file is only ever opened in append mode; existing bytes are
  never rewritten, truncated or reset.
- Hash chain: every event stores the SHA-256 of the previous event, and its own
  SHA-256 over a canonical JSON encoding, so altering, deleting, inserting or
  reordering events is detectable by ``verify_ledger``.
- Evidence, not claims: evidence references are hashed by the writer from the
  actual files; command evidence is captured by executing the command here.
- Honest usage: token counts and costs are recorded only when actually reported
  or computable from a price table; otherwise they are recorded as
  ``"unavailable"``. Nothing is estimated or invented.

Limitation (see docs/EVIDENCE_LEDGER.md): a hash chain is tamper-EVIDENT, not
tamper-PROOF. Anyone able to rewrite the whole file can recompute a consistent
chain. Checkpoint the head hash outside the ledger and verify against it.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Union

SCHEMA_VERSION = 1
GENESIS_HASH = "0" * 64
UNAVAILABLE = "unavailable"
RECORDED_BY = "orchestrator"
TS_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"

# Event types from constitution C§8.1.
EVENT_TYPES = frozenset(
    {
        "policy_frozen",
        "reveal",
        "state_transition",
        "handoff",
        "handoff_rejected",
        "commit",
        "merge",
        "test_run",
        "negative_control",
        "model_call",
        "tool_call",
        "decision",
        "assumption",
        "failure",
        "classification",
        "gate",
        "escalation",
        "human_input",
        "budget",
        "delivery",
    }
)

# The party on whose behalf an event is recorded. The writer is always the
# orchestrator (``recorded_by``); ``actor`` says whose action it records.
ACTORS = frozenset({"orchestrator", "manager", "builder", "tester", "reviewer", "human"})

REQUIRED_FIELDS = (
    "schema",
    "event_id",
    "seq",
    "ts",
    "type",
    "actor",
    "recorded_by",
    "run_id",
    "task_id",
    "evidence",
    "payload",
    "prev_hash",
    "hash",
)

_HEX64 = re.compile(r"^[0-9a-f]{64}$")

PathLike = Union[str, "os.PathLike[str]"]


class LedgerError(Exception):
    """Invalid use of the ledger (bad event, bad evidence, bad usage data)."""


class LedgerIntegrityError(LedgerError):
    """The existing ledger failed verification; the writer refuses to append."""


class LedgerLockedError(LedgerError):
    """Another writer holds the ledger."""


class UnauthorizedLedgerAccess(LedgerError):
    """A LedgerWriter was requested without orchestrator authority."""


# ---------------------------------------------------------------------------
# Orchestrator authority
# ---------------------------------------------------------------------------

_AUTHORITY_TOKEN = object()


class OrchestratorAuthority:
    """Capability object required to open a LedgerWriter.

    This is a guardrail against accidental misuse inside the factory's own
    code, not a security boundary. The real boundary is architectural (W§0.1):
    agents never run code in the orchestrator's process and never receive
    filesystem or process access; they only return structured actions.
    """

    __slots__ = ()

    def __init__(self, token: object) -> None:
        if token is not _AUTHORITY_TOKEN:
            raise UnauthorizedLedgerAccess(
                "OrchestratorAuthority can only be issued by the orchestrator"
            )


def issue_orchestrator_authority() -> OrchestratorAuthority:
    """Issue the ledger-writing capability. Called only by the orchestrator."""
    return OrchestratorAuthority(_AUTHORITY_TOKEN)


# ---------------------------------------------------------------------------
# Hashing helpers
# ---------------------------------------------------------------------------


def canonical_json(obj: Any) -> bytes:
    """Deterministic JSON encoding used for hashing and storage."""
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def compute_event_hash(event: Mapping[str, Any]) -> str:
    """SHA-256 of the canonical encoding of an event, excluding its ``hash``."""
    body = {k: v for k, v in event.items() if k != "hash"}
    return hashlib.sha256(canonical_json(body)).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime(TS_FORMAT)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _safe_relative(path_text: str) -> bool:
    candidate = Path(path_text)
    return not candidate.is_absolute() and ".." not in candidate.parts and path_text != ""


# ---------------------------------------------------------------------------
# Checkpoints and verification
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Checkpoint:
    """A (seq, hash) pair recorded OUTSIDE the ledger (docs/EVIDENCE_LEDGER.md)."""

    run_id: str
    seq: int
    head_hash: str
    ts: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {"run_id": self.run_id, "seq": self.seq, "head_hash": self.head_hash, "ts": self.ts}


@dataclass
class VerificationResult:
    events_checked: int = 0
    last_seq: int = 0
    head_hash: str = GENESIS_HASH
    run_id: Optional[str] = None
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def verify_ledger(
    path: PathLike,
    *,
    run_id: Optional[str] = None,
    evidence_root: Optional[PathLike] = None,
    checkpoint: Optional[Checkpoint] = None,
) -> VerificationResult:
    """Verify a ledger file without modifying it.

    Detects: altered events (hash mismatch), broken hash links, invalid or
    duplicate sequence numbers, deleted or reordered events, malformed or
    incomplete lines, missing/extra fields, invalid field values, run ID
    mismatches, altered or missing evidence files (if ``evidence_root`` is
    given) and truncation or full rewrites relative to ``checkpoint``.
    """
    result = VerificationResult(run_id=run_id)
    ledger_path = Path(path)
    if not ledger_path.exists():
        result.errors.append(f"ledger not found: {ledger_path}")
        return result

    data = ledger_path.read_bytes()
    if not data:
        _check_checkpoint(result, checkpoint, {})
        return result

    lines = data.split(b"\n")
    incomplete_final = lines[-1] != b""
    if not incomplete_final:
        lines.pop()

    root = Path(evidence_root).resolve() if evidence_root is not None else None
    prev_hash: Optional[str] = GENESIS_HASH
    prev_seq = 0
    prev_ts: Optional[str] = None
    seen_ids: set = set()
    hashes_by_seq: Dict[int, str] = {}

    for lineno, raw in enumerate(lines, start=1):
        where = f"line {lineno}"
        if incomplete_final and lineno == len(lines):
            result.errors.append(
                f"{where}: incomplete final line (no trailing newline): interrupted or altered write"
            )
            break
        try:
            event = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            result.errors.append(f"{where}: not valid JSON ({exc})")
            prev_hash, prev_seq = None, prev_seq + 1
            continue
        if not isinstance(event, dict):
            result.errors.append(f"{where}: event is not a JSON object")
            prev_hash, prev_seq = None, prev_seq + 1
            continue

        result.events_checked += 1
        missing = [name for name in REQUIRED_FIELDS if name not in event]
        extra = sorted(set(event) - set(REQUIRED_FIELDS))
        if missing:
            result.errors.append(f"{where}: missing field(s): {', '.join(missing)}")
        if extra:
            result.errors.append(f"{where}: unexpected field(s): {', '.join(extra)}")

        stored_hash = event.get("hash")
        try:
            actual_hash = compute_event_hash(event)
        except (TypeError, ValueError) as exc:
            actual_hash = None
            result.errors.append(f"{where}: cannot be canonically encoded ({exc})")
        if not isinstance(stored_hash, str) or not _HEX64.match(stored_hash):
            result.errors.append(f"{where}: hash is not a 64-character SHA-256 hex digest")
        elif actual_hash is not None and actual_hash != stored_hash:
            result.errors.append(f"{where}: hash mismatch: event content was altered")

        seq = event.get("seq")
        if not _is_int(seq):
            result.errors.append(f"{where}: seq is not an integer")
        elif seq != prev_seq + 1:
            result.errors.append(
                f"{where}: invalid sequence number {seq}, expected {prev_seq + 1}"
                " (event missing, duplicated or reordered)"
            )

        if prev_hash is not None and event.get("prev_hash") != prev_hash:
            result.errors.append(
                f"{where}: broken hash link: prev_hash does not match the previous event's hash"
            )

        _check_fields(event, where, result, seen_ids, root)

        ts = event.get("ts")
        if isinstance(ts, str) and prev_ts is not None and ts < prev_ts:
            result.warnings.append(f"{where}: timestamp earlier than previous event (clock change?)")
        if isinstance(ts, str):
            prev_ts = ts

        if _is_int(seq):
            prev_seq = seq
            if isinstance(stored_hash, str):
                hashes_by_seq.setdefault(seq, stored_hash)
        else:
            prev_seq += 1
        prev_hash = stored_hash if isinstance(stored_hash, str) else None
        if result.run_id is None and isinstance(event.get("run_id"), str):
            result.run_id = event["run_id"]

    result.last_seq = prev_seq
    if isinstance(prev_hash, str):
        result.head_hash = prev_hash
    _check_checkpoint(result, checkpoint, hashes_by_seq)
    return result


def _check_fields(
    event: Mapping[str, Any],
    where: str,
    result: VerificationResult,
    seen_ids: set,
    evidence_root: Optional[Path],
) -> None:
    errors = result.errors
    if "schema" in event and event["schema"] != SCHEMA_VERSION:
        errors.append(f"{where}: unsupported schema {event['schema']!r}")

    event_id = event.get("event_id")
    if not isinstance(event_id, str) or not event_id:
        errors.append(f"{where}: event_id must be a non-empty string")
    elif event_id in seen_ids:
        errors.append(f"{where}: duplicate event_id {event_id}")
    else:
        seen_ids.add(event_id)

    ts = event.get("ts")
    try:
        datetime.strptime(ts, TS_FORMAT)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        errors.append(f"{where}: ts is not a UTC timestamp in format {TS_FORMAT}")

    if event.get("type") not in EVENT_TYPES:
        errors.append(f"{where}: unknown event type {event.get('type')!r}")
    if event.get("actor") not in ACTORS:
        errors.append(f"{where}: unknown actor {event.get('actor')!r}")
    if event.get("recorded_by") != RECORDED_BY:
        errors.append(f"{where}: recorded_by must be {RECORDED_BY!r}")

    event_run = event.get("run_id")
    if not isinstance(event_run, str) or not event_run:
        errors.append(f"{where}: run_id must be a non-empty string")
    elif result.run_id is not None and event_run != result.run_id:
        errors.append(f"{where}: run_id {event_run!r} does not match ledger run {result.run_id!r}")

    task_id = event.get("task_id")
    if task_id is not None and (not isinstance(task_id, str) or not task_id):
        errors.append(f"{where}: task_id must be null or a non-empty string")

    if not isinstance(event.get("payload"), dict):
        errors.append(f"{where}: payload must be a JSON object")

    prev_hash = event.get("prev_hash")
    if not isinstance(prev_hash, str) or not _HEX64.match(prev_hash):
        errors.append(f"{where}: prev_hash is not a 64-character SHA-256 hex digest")

    evidence = event.get("evidence")
    if not isinstance(evidence, list):
        errors.append(f"{where}: evidence must be a list")
        return
    for index, ref in enumerate(evidence):
        label = f"{where}: evidence[{index}]"
        if not isinstance(ref, dict) or set(ref) != {"path", "sha256", "bytes"}:
            errors.append(f"{label}: must have exactly path, sha256 and bytes")
            continue
        if not isinstance(ref["path"], str) or not _safe_relative(ref["path"]):
            errors.append(f"{label}: path must be relative to the evidence root without '..'")
            continue
        if not isinstance(ref["sha256"], str) or not _HEX64.match(ref["sha256"]):
            errors.append(f"{label}: sha256 is not a hex digest")
            continue
        if not _is_int(ref["bytes"]) or ref["bytes"] < 0:
            errors.append(f"{label}: bytes must be a non-negative integer")
            continue
        if evidence_root is None:
            continue
        target = evidence_root / ref["path"]
        if not target.is_file():
            errors.append(f"{label}: evidence file missing: {ref['path']}")
        elif target.stat().st_size != ref["bytes"] or _sha256_file(target) != ref["sha256"]:
            errors.append(f"{label}: evidence file altered: {ref['path']}")


def _check_checkpoint(
    result: VerificationResult, checkpoint: Optional[Checkpoint], hashes_by_seq: Mapping[int, str]
) -> None:
    if checkpoint is None:
        return
    if checkpoint.run_id and result.run_id is not None and checkpoint.run_id != result.run_id:
        result.errors.append(
            f"checkpoint is for run {checkpoint.run_id!r}, ledger is run {result.run_id!r}"
        )
    if checkpoint.seq > result.last_seq:
        result.errors.append(
            f"checkpoint records seq {checkpoint.seq} but ledger ends at seq {result.last_seq}:"
            " events missing (truncated)"
        )
    elif checkpoint.seq > 0 and hashes_by_seq.get(checkpoint.seq) != checkpoint.head_hash:
        result.errors.append(
            f"event at seq {checkpoint.seq} does not match checkpoint hash: history was rewritten"
        )


# ---------------------------------------------------------------------------
# Writer
# ---------------------------------------------------------------------------


class LedgerWriter:
    """The only component that appends to the ledger. Owned by the orchestrator.

    Opening verifies the existing ledger (and its evidence files) and refuses
    to continue if anything is wrong; it never truncates, repairs or resets.
    An exclusive lock prevents a second writer.
    """

    def __init__(
        self,
        path: PathLike,
        *,
        run_id: str,
        evidence_root: PathLike,
        authority: OrchestratorAuthority,
    ) -> None:
        if not isinstance(authority, OrchestratorAuthority):
            raise UnauthorizedLedgerAccess("LedgerWriter requires OrchestratorAuthority")
        if not isinstance(run_id, str) or not run_id:
            raise LedgerError("run_id must be a non-empty string")

        self.path = Path(path)
        self.run_id = run_id
        self.evidence_root = Path(evidence_root).resolve()
        self.evidence_root.mkdir(parents=True, exist_ok=True)
        self.path.parent.mkdir(parents=True, exist_ok=True)

        # O_APPEND: every write goes to the end; no code path opens for rewrite.
        self._fd: Optional[int] = os.open(
            self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644
        )
        try:
            fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(self._fd)
            self._fd = None
            raise LedgerLockedError(f"ledger is held by another writer: {self.path}") from exc

        existing = verify_ledger(self.path, run_id=run_id, evidence_root=self.evidence_root)
        if not existing.ok:
            self.close()
            raise LedgerIntegrityError(
                "existing ledger failed verification; refusing to append:\n  "
                + "\n  ".join(existing.errors)
            )
        self._last_seq = existing.last_seq
        self._head_hash = existing.head_hash

    # -- lifecycle ---------------------------------------------------------

    def close(self) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None

    def __enter__(self) -> "LedgerWriter":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    @property
    def last_seq(self) -> int:
        return self._last_seq

    @property
    def head_hash(self) -> str:
        return self._head_hash

    def checkpoint(self) -> Checkpoint:
        """Current head, to be stored OUTSIDE the ledger (docs/EVIDENCE_LEDGER.md)."""
        return Checkpoint(self.run_id, self._last_seq, self._head_hash, _utc_now())

    # -- appending ---------------------------------------------------------

    def append(
        self,
        event_type: str,
        *,
        actor: str,
        payload: Optional[Mapping[str, Any]] = None,
        task_id: Optional[str] = None,
        evidence: Iterable[PathLike] = (),
    ) -> Dict[str, Any]:
        """Append one event. Evidence is given as file paths; the writer hashes them."""
        if self._fd is None:
            raise LedgerError("ledger writer is closed")
        if event_type not in EVENT_TYPES:
            raise LedgerError(f"unknown event type {event_type!r}")
        if actor not in ACTORS:
            raise LedgerError(f"unknown actor {actor!r}")
        if task_id is not None and (not isinstance(task_id, str) or not task_id):
            raise LedgerError("task_id must be None or a non-empty string")
        if payload is None:
            payload = {}
        if not isinstance(payload, Mapping):
            raise LedgerError("payload must be a mapping")

        body: Dict[str, Any] = {
            "schema": SCHEMA_VERSION,
            "event_id": str(uuid.uuid4()),
            "seq": self._last_seq + 1,
            "ts": _utc_now(),
            "type": event_type,
            "actor": actor,
            "recorded_by": RECORDED_BY,
            "run_id": self.run_id,
            "task_id": task_id,
            "evidence": [self._evidence_ref(item) for item in evidence],
            "payload": dict(payload),
            "prev_hash": self._head_hash,
        }
        try:
            event_hash = hashlib.sha256(canonical_json(body)).hexdigest()
        except (TypeError, ValueError) as exc:
            raise LedgerError(f"event is not representable as canonical JSON: {exc}") from exc
        event = dict(body, hash=event_hash)
        line = canonical_json(event) + b"\n"

        view = memoryview(line)
        while view:
            written = os.write(self._fd, view)
            view = view[written:]
        os.fsync(self._fd)

        self._last_seq = event["seq"]
        self._head_hash = event_hash
        return event

    def _evidence_ref(self, item: PathLike) -> Dict[str, Any]:
        candidate = Path(item)
        if not candidate.is_absolute():
            candidate = self.evidence_root / candidate
        resolved = candidate.resolve()
        try:
            relative = resolved.relative_to(self.evidence_root)
        except ValueError:
            raise LedgerError(f"evidence must be inside the evidence root: {item}") from None
        if not resolved.is_file():
            raise LedgerError(f"evidence file does not exist: {item}")
        return {
            "path": relative.as_posix(),
            "sha256": _sha256_file(resolved),
            "bytes": resolved.stat().st_size,
        }

    # -- execution evidence --------------------------------------------------

    def capture_command(
        self,
        argv: Sequence[str],
        *,
        actor: str,
        task_id: Optional[str] = None,
        cwd: Optional[PathLike] = None,
        timeout: Optional[float] = None,
        env: Optional[Mapping[str, str]] = None,
    ) -> Dict[str, Any]:
        """Execute a command and record what actually happened as a ``tool_call``.

        stdout and stderr are stored byte-for-byte as evidence files that are
        never overwritten. No shell is used.
        """
        if not argv or not all(isinstance(part, str) for part in argv):
            raise LedgerError("argv must be a non-empty list of strings")

        started_at = _utc_now()
        start = time.monotonic()
        exit_code: Optional[int] = None
        error: Optional[str] = None
        stdout: bytes = b""
        stderr: bytes = b""
        try:
            completed = subprocess.run(
                list(argv),
                cwd=None if cwd is None else str(cwd),
                env=None if env is None else dict(env),
                capture_output=True,
                timeout=timeout,
                check=False,
            )
            exit_code, stdout, stderr = completed.returncode, completed.stdout, completed.stderr
        except FileNotFoundError as exc:
            error, stderr = "command_not_found", str(exc).encode("utf-8")
        except subprocess.TimeoutExpired as exc:
            error = "timeout"
            stdout = exc.stdout or b""
            stderr = exc.stderr or b""
        except OSError as exc:
            error, stderr = "os_error", str(exc).encode("utf-8")
        duration_ms = round((time.monotonic() - start) * 1000, 3)

        seq = self._last_seq + 1
        evidence = [
            self._store_evidence(f"tool_calls/{seq:06d}.stdout", stdout),
            self._store_evidence(f"tool_calls/{seq:06d}.stderr", stderr),
        ]
        payload = {
            "argv": list(argv),
            "cwd": None if cwd is None else str(cwd),
            "exit_code": exit_code,
            "error": error,
            "started_at": started_at,
            "duration_ms": duration_ms,
            "timeout_s": timeout,
        }
        return self.append("tool_call", actor=actor, task_id=task_id, payload=payload, evidence=evidence)

    def _store_evidence(self, relative: str, content: bytes) -> Path:
        target = self.evidence_root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as handle:  # "x": fail rather than overwrite
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        return target

    # -- model usage ------------------------------------------------------------

    def record_model_call(
        self,
        *,
        actor: str,
        provider: str,
        model: str,
        version: Optional[str],
        usage: Optional[Mapping[str, Any]],
        latency_ms: float,
        price: Optional[Mapping[str, Any]] = None,
        task_id: Optional[str] = None,
        evidence: Iterable[PathLike] = (),
    ) -> Dict[str, Any]:
        """Record a model call with usage exactly as reported (C§8.2).

        ``usage`` is the provider's usage report (``input_tokens``,
        ``output_tokens``) or None. Missing values are recorded as
        ``"unavailable"``. Cost is computed only from a ``price`` table and
        only when both token counts were reported.
        """
        payload = {
            "provider": provider,
            "model": model,
            "version": version if version is not None else UNAVAILABLE,
            **normalize_usage(usage, price),
            "latency_ms": _non_negative_number(latency_ms, "latency_ms"),
        }
        return self.append("model_call", actor=actor, task_id=task_id, payload=payload, evidence=evidence)



def normalize_usage(
    usage: Optional[Mapping[str, Any]], price: Optional[Mapping[str, Any]] = None
) -> Dict[str, Any]:
    """Turn a provider usage report into ledger fields without inventing values."""
    tokens_in = _token_value(usage, "input_tokens")
    tokens_out = _token_value(usage, "output_tokens")
    reported = tokens_in != UNAVAILABLE or tokens_out != UNAVAILABLE
    fields: Dict[str, Any] = {
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "usage_source": "provider_reported" if reported else UNAVAILABLE,
        "cost": UNAVAILABLE,
    }
    if price is not None and tokens_in != UNAVAILABLE and tokens_out != UNAVAILABLE:
        per_in = _decimal(price, "input_per_token")
        per_out = _decimal(price, "output_per_token")
        currency = price.get("currency")
        source = price.get("source")
        if not isinstance(currency, str) or not currency:
            raise LedgerError("price.currency must be a non-empty string")
        if not isinstance(source, str) or not source:
            raise LedgerError("price.source must cite where the price comes from")
        amount = per_in * tokens_in + per_out * tokens_out
        fields["cost"] = {
            "amount": str(amount),
            "currency": currency,
            "method": "tokens x frozen price table",
            "price_source": source,
        }
    return fields


def _token_value(usage: Optional[Mapping[str, Any]], key: str) -> Union[int, str]:
    if usage is None:
        return UNAVAILABLE
    if not isinstance(usage, Mapping):
        raise LedgerError("usage must be a mapping or None")
    value = usage.get(key)
    if value is None:
        return UNAVAILABLE
    if not _is_int(value) or value < 0:
        raise LedgerError(f"usage.{key} must be a non-negative integer or absent, got {value!r}")
    return value


def _decimal(price: Mapping[str, Any], key: str) -> Decimal:
    value = price.get(key)
    if isinstance(value, bool) or isinstance(value, float) or value is None:
        raise LedgerError(f"price.{key} must be an int, Decimal or numeric string (not float)")
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise LedgerError(f"price.{key} is not numeric: {value!r}") from None
    if result < 0:
        raise LedgerError(f"price.{key} must be non-negative")
    return result


def _non_negative_number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise LedgerError(f"{name} must be a non-negative number")
    return value


# ---------------------------------------------------------------------------
# Command-line verifier
# ---------------------------------------------------------------------------


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m factory.ledger")
    sub = parser.add_subparsers(dest="command", required=True)
    verify = sub.add_parser("verify", help="verify a ledger file (read-only)")
    verify.add_argument("ledger")
    verify.add_argument("--run-id")
    verify.add_argument("--evidence-root")
    verify.add_argument("--checkpoint-seq", type=int)
    verify.add_argument("--checkpoint-hash")
    args = parser.parse_args(argv)

    checkpoint = None
    if (args.checkpoint_seq is None) != (args.checkpoint_hash is None):
        parser.error("--checkpoint-seq and --checkpoint-hash must be given together")
    if args.checkpoint_seq is not None:
        checkpoint = Checkpoint(args.run_id or "", args.checkpoint_seq, args.checkpoint_hash)

    result = verify_ledger(
        args.ledger, run_id=args.run_id, evidence_root=args.evidence_root, checkpoint=checkpoint
    )
    print(
        json.dumps(
            {
                "ok": result.ok,
                "events_checked": result.events_checked,
                "last_seq": result.last_seq,
                "head_hash": result.head_hash,
                "run_id": result.run_id,
                "errors": result.errors,
                "warnings": result.warnings,
            },
            indent=2,
        )
    )
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())
