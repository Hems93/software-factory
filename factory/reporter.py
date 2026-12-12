"""Factory Floor reporter: tells the big screen where the factory is.

Follows the organisers' reporting guide:
- ``pipeline`` with our stage names at the start (1-20 names, <=30 chars);
- ``heartbeat`` every 60 s from its own thread, outside the agent loop, plus an
  immediate message whenever stage or status changes;
- ``done`` at the end — compulsory, so it is retried;
- status is one of working | blocked | waiting_on_human | done;
- usage and human interventions are running totals taken from the ledger;
- at most 30 messages a minute, 32 KB per message, ~5 s timeout;
- reporting never crashes the factory: every error is caught and logged.

The team token is read from the environment and never written anywhere.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Mapping, Optional, Tuple

STAGES = ["received", "analysing", "planning", "test_planning", "building",
          "verifying", "reviewing", "ready_to_deliver", "recovering"]
STATUSES = ("working", "blocked", "waiting_on_human", "done")
MAX_BYTES = 32 * 1024
MAX_PER_MINUTE = 30
REPORT_LOG = "reporter-log.txt"

Transport = Callable[[str, Mapping[str, str], bytes, float], Tuple[int, bytes]]


def urllib_transport(url: str, headers: Mapping[str, str], body: bytes, timeout: float) -> Tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read() if exc.fp else b""


def events_url(server: str) -> str:
    """Accept either the full endpoint or just the server address."""
    server = server.strip().rstrip("/")
    if not server.startswith(("http://", "https://")):
        server = "http://" + server
    if server.endswith("/v1/events"):
        return server
    if server.count(":") < 2:  # no port given
        server += ":8787"
    return server + "/v1/events"


class FactoryFloorReporter:
    """Thread-safe, never-raising reporter. Disabled (log only) without URL and token."""

    def __init__(
        self,
        *,
        url: Optional[str],
        token: Optional[str],
        snapshot: Callable[[], Dict[str, Any]],
        log_dir: Path,
        interval_s: float = 60.0,
        timeout_s: float = 5.0,
        transport: Transport = urllib_transport,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.url = events_url(url) if url else None
        self._token = token or ""
        self.enabled = bool(self.url and self._token)
        self._snapshot = snapshot
        self._log_path = Path(log_dir) / REPORT_LOG
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        self._interval = interval_s
        self._timeout = timeout_s
        self._transport = transport
        self._clock = clock
        self._sent: Deque[float] = deque()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_key: Optional[Tuple[str, str]] = None
        self.done_sent = False

    @classmethod
    def from_env(cls, snapshot: Callable[[], Dict[str, Any]], log_dir: Path, **kwargs: Any) -> "FactoryFloorReporter":
        return cls(url=os.environ.get("FACTORY_FLOOR_URL"), token=os.environ.get("FACTORY_FLOOR_TOKEN"),
                   snapshot=snapshot, log_dir=log_dir, **kwargs)

    # -- lifecycle -------------------------------------------------------------

    def start(self) -> None:
        """Send the pipeline, then heartbeat on a timer until stop()."""
        self.send({"type": "pipeline", "stages": STAGES, **self._safe_snapshot()})
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="factory-floor-heartbeat", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self._timeout + 1)
            self._thread = None

    def _loop(self) -> None:
        while not self._stop.wait(self._interval):
            self.heartbeat()

    # -- messages ----------------------------------------------------------------

    def heartbeat(self) -> bool:
        return self.send({"type": "heartbeat", **self._safe_snapshot()})

    def notify(self) -> bool:
        """Call after any state change; sends immediately only if stage or status changed."""
        snap = self._safe_snapshot()
        key = (snap.get("stage", ""), snap.get("status", ""))
        if key == self._last_key:
            return False
        return self.send({"type": "stage_change", **snap})

    def human_intervention(self, message: str) -> bool:
        return self.send({"type": "human_intervention", "message": message[:200], **self._safe_snapshot()})

    def done(self, message: str, *, attempts: int = 5, wait_s: float = 2.0) -> bool:
        """Compulsory final message. Retried, because no done means not finished."""
        payload = {"type": "done", **self._safe_snapshot(), "status": "done", "message": message[:200]}
        for attempt in range(attempts):
            if self.send(payload, essential=True):
                self.done_sent = True
                return True
            if attempt + 1 < attempts:
                self._stop.wait(wait_s)
        return False

    def send(self, event: Dict[str, Any], *, essential: bool = False) -> bool:
        """POST one event. Returns True on 202. Never raises."""
        try:
            body = self._encode(event)
            if not self.enabled:
                self._log(f"disabled (no FACTORY_FLOOR_URL/TOKEN): would send {event.get('type')}")
                return False
            with self._lock:
                now = self._clock()
                while self._sent and now - self._sent[0] > 60:
                    self._sent.popleft()
                if len(self._sent) >= MAX_PER_MINUTE - (0 if essential else 2):
                    self._log(f"skipped {event.get('type')}: local rate limit")
                    return False
                self._sent.append(now)
            status, reply = self._transport(self.url, {"Authorization": f"Bearer {self._token}",
                                                       "Content-Type": "application/json",
                                                       "User-Agent": "hems-software-factory/1.0 (+https://github.com/Hems93/software-factory)"}, body, self._timeout)
            if status == 202:
                self._last_key = (event.get("stage", ""), event.get("status", ""))
            self._log(f"{event.get('type')} -> {status} {reply[:300].decode('utf-8', 'replace')}")
            return status == 202
        except Exception as exc:  # never crash the factory over a report
            self._log(f"{event.get('type')} -> error {type(exc).__name__}: {exc}")
            return False

    # -- helpers -------------------------------------------------------------------

    def _safe_snapshot(self) -> Dict[str, Any]:
        try:
            return dict(self._snapshot())
        except Exception as exc:
            self._log(f"snapshot failed: {type(exc).__name__}: {exc}")
            return {}

    @staticmethod
    def _encode(event: Dict[str, Any]) -> bytes:
        event = {k: v for k, v in event.items() if v is not None}
        if isinstance(event.get("now"), str):
            event["now"] = event["now"][:200]
        if isinstance(event.get("links"), dict):
            event["links"] = dict(list(event["links"].items())[:5])
        body = json.dumps(event).encode("utf-8")
        if len(body) > MAX_BYTES:  # usage lists are the only thing that can grow
            event.pop("usage", None)
            body = json.dumps(event).encode("utf-8")
        return body

    def _log(self, line: str) -> None:
        try:
            if self._token:
                line = line.replace(self._token, "[REDACTED]")
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            with self._log_path.open("a", encoding="utf-8") as handle:
                handle.write(f"{stamp} | {line}\n")
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Snapshot of a run, for the reporter
# ---------------------------------------------------------------------------


def run_snapshot(orchestrator: Any, *, now: str = "", links: Optional[Mapping[str, str]] = None,
                 waiting_on_human: bool = False) -> Dict[str, Any]:
    """Build heartbeat fields from orchestrator state and the ledger (never from claims)."""
    state = orchestrator.snapshot()
    run_state = state["state"]
    if run_state == "DELIVERED":
        stage = "ready_to_deliver"
    elif run_state == "BLOCKED":
        stage = _last_stage(orchestrator)  # where it stopped
    else:
        stage = run_state.lower()  # every working state and RECOVERING is in STAGES
    if run_state == "DELIVERED":
        status = "done"
    elif run_state == "BLOCKED":
        status = "waiting_on_human" if (state.get("outcome") or {}).get("requires_human") else "blocked"
    elif waiting_on_human:
        status = "waiting_on_human"
    else:
        status = "working"
    tasks = state["tasks"].values()
    snap: Dict[str, Any] = {
        "stage": stage,
        "status": status,
        "now": now or f"{run_state.lower().replace('_', ' ')}",
        "progress": {"done": sum(t["status"] == "COMPLETED" for t in tasks), "total": len(state["tasks"])},
        "agents_active": sum(t["status"] in ("ASSIGNED", "IN_PROGRESS") for t in tasks),
    }
    events = _ledger_events(orchestrator.ledger_path)
    snap["human_interventions"] = sum(e["type"] == "human_input" for e in events)
    test_runs = [e for e in events if e["type"] == "test_run"]
    if test_runs:
        payload = test_runs[-1]["payload"]
        if isinstance(payload.get("passed"), int) and isinstance(payload.get("failed"), int):
            snap["tests"] = {"passed": payload["passed"], "failed": payload["failed"]}
    by_model: Dict[str, Dict[str, Any]] = {}
    calls = 0
    for event in events:
        if event["type"] != "model_call":
            continue
        calls += 1
        p = event["payload"]
        entry = by_model.setdefault(p["model"], {"model": p["model"], "input_tokens": 0, "output_tokens": 0})
        if isinstance(p.get("tokens_in"), int):
            entry["input_tokens"] += p["tokens_in"]
        if isinstance(p.get("tokens_out"), int):
            entry["output_tokens"] += p["tokens_out"]
    if calls:
        snap["usage"] = {"llm_calls": calls, "by_model": list(by_model.values())}
    if links:
        snap["links"] = dict(links)
    return snap


def _ledger_events(path: Path) -> List[Dict[str, Any]]:
    events = []
    for line in Path(path).read_text("utf-8").splitlines():
        try:
            events.append(json.loads(line))
        except ValueError:  # a line being written right now
            continue
    return events


def _last_stage(orchestrator: Any) -> str:
    for event in reversed(_ledger_events(orchestrator.ledger_path)):
        for change in reversed(event.get("payload", {}).get("changes", [])):
            run = change.get("run")
            if run and run["from"].lower() in STAGES:
                return run["from"].lower()
    return STAGES[0]
