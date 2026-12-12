"""Deterministic Orchestrator: run and task state machines, gates, recovery.

Implements workflow W§0.1 and W§4 (with the state names in docs/ORCHESTRATOR.md).
No AI model controls any transition or verdict: every decision here is plain
code over recorded state. Every state change is written to the Evidence
Ledger (factory/ledger.py) through the orchestrator's LedgerWriter.

Persistence protocol (crash-safe, one ledger event per state change):
  1. write the new state to ``state.next.json`` (fsync)
  2. append ONE ledger event whose payload carries ``state_digest``
  3. atomically replace ``state.json`` with ``state.next.json``
On open, the state whose digest matches the last digest-carrying ledger event
wins; anything else is an integrity failure. The ledger is the source of truth.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from factory.ledger import (
    Checkpoint,
    LedgerWriter,
    canonical_json,
    issue_orchestrator_authority,
    verify_ledger,
)

STATE_FILE = "state.json"
NEXT_FILE = "state.next.json"
LEDGER_FILE = "ledger.jsonl"
EVIDENCE_DIR = "evidence"

# ---------------------------------------------------------------------------
# State machines
# ---------------------------------------------------------------------------

WORKING_PHASES = (
    "RECEIVED",
    "ANALYSING",
    "PLANNING",
    "TEST_PLANNING",
    "BUILDING",
    "VERIFYING",
    "REVIEWING",
    "READY_TO_DELIVER",
)
RUN_STATES = WORKING_PHASES + ("RECOVERING", "DELIVERED", "BLOCKED")
TERMINAL_STATES = frozenset({"DELIVERED", "BLOCKED"})
PHASE_INDEX = {phase: index for index, phase in enumerate(WORKING_PHASES)}


def _build_run_transitions() -> Dict[str, frozenset]:
    table: Dict[str, frozenset] = {}
    for index, phase in enumerate(WORKING_PHASES):
        forward = WORKING_PHASES[index + 1] if index + 1 < len(WORKING_PHASES) else "DELIVERED"
        table[phase] = frozenset({forward, "RECOVERING", "BLOCKED"})
    table["RECOVERING"] = frozenset(WORKING_PHASES) | {"BLOCKED"}
    table["DELIVERED"] = frozenset()
    table["BLOCKED"] = frozenset()
    return table


RUN_TRANSITIONS = _build_run_transitions()

TASK_STATES = ("PENDING", "READY", "ASSIGNED", "IN_PROGRESS", "COMPLETED", "FAILED", "BLOCKED")
TASK_TRANSITIONS = {
    "PENDING": frozenset({"READY"}),
    "READY": frozenset({"ASSIGNED"}),
    "ASSIGNED": frozenset({"IN_PROGRESS", "READY"}),  # READY: released on restart, never started
    "IN_PROGRESS": frozenset({"COMPLETED", "FAILED"}),
    "FAILED": frozenset({"READY", "BLOCKED"}),
    "BLOCKED": frozenset({"PENDING"}),  # only through recovery with a Decision Record
    "COMPLETED": frozenset({"PENDING"}),  # only when recovery requires a re-run of a later phase
}

ROLES = ("manager", "builder", "tester", "reviewer")

# Workflow gates (W§6.2) and the phase whose exit each one guards.
GATE_PHASE = {
    "G1": "RECEIVED",
    "G2": "ANALYSING",
    "G3": "ANALYSING",
    "G4": "PLANNING",
    "G5": "TEST_PLANNING",
    "G6": "REVIEWING",
    "G7": "READY_TO_DELIVER",
}

DEFAULT_LIMITS = {
    "max_task_attempts": 3,  # W§7.4 build attempts per approach
    "max_handoff_rejections": 2,  # W§7.4 resubmissions after rejection
    "max_gate_failures": 3,  # W§6.3: 3rd FAIL needs a DR, 4th blocks
    "max_task_recoveries": 2,  # W§7.4 redesigns per task
    "max_recoveries": 10,  # global backstop against recovery loops
}

HANDOFF_FIELDS = {
    "work_submitted": {"handoff_id", "type", "task_id", "assignment_id", "summary", "acceptance_criteria", "evidence"},
    "work_failed": {"handoff_id", "type", "task_id", "assignment_id", "reason", "evidence"},
    "verified": {"handoff_id", "type", "task_id", "verification_id", "summary", "acceptance_criteria", "evidence"},
    "defect": {"handoff_id", "type", "task_id", "verification_id", "reason", "evidence"},
}
# W§5.2 notes; validated by the role contracts (factory/roles) before submission.
OPTIONAL_HANDOFF_FIELDS = {
    "from",
    "exploration_notes",
    "facts",
    "assumptions",
    "unknowns",
    "risks",
    "human_impact_notes",
}

# Only evidence produced by execution may support a claim (C§9.3).
EXECUTION_EVENT_TYPES = frozenset({"tool_call", "test_run", "negative_control"})

TASK_ID = re.compile(r"^T-(\d+)$")
DECISION_ID = re.compile(r"^DR-\d+$")
TASK_FIELDS = {"id", "title", "owner", "phase", "depends_on", "acceptance_criteria"}
TASK_OPTIONAL_FIELDS = {"verifier", "required_gates", "write_paths"}

Check = Tuple[str, Callable[[], Union[bool, Tuple[bool, str]]]]


class OrchestratorError(Exception):
    """Invalid request to the orchestrator."""


class TransitionError(OrchestratorError):
    """A state transition or guard was violated."""


class DuplicateExecutionError(TransitionError):
    """A task was already assigned, started or completed."""


class OrchestratorIntegrityError(OrchestratorError):
    """Persisted state and ledger disagree."""


def state_digest(state: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_json(state)).hexdigest()


def _task_number(task_id: str) -> int:
    return int(TASK_ID.match(task_id).group(1))  # type: ignore[union-attr]


def _paths_overlap(a: str, b: str) -> bool:
    a, b = a.rstrip("/"), b.rstrip("/")
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def _write_durable(path: Path, data: bytes) -> None:
    with path.open("wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _replace_durable(source: Path, target: Path) -> None:
    os.replace(source, target)
    directory = os.open(target.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        return json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return None


class Orchestrator:
    """Use :meth:`create` for a new run and :meth:`open` to resume one."""

    def __init__(self, workspace: Path, writer: LedgerWriter, state: Optional[Dict[str, Any]]) -> None:
        self.workspace = workspace
        self._writer = writer
        self._state: Dict[str, Any] = state or {}
        self._changes: List[Dict[str, Any]] = []
        self._evidence_actor: Dict[str, str] = {}

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    @classmethod
    def create(
        cls,
        workspace: Union[str, Path],
        *,
        run_id: str,
        project_root: Union[str, Path],
        challenge_files: Iterable[Union[str, Path]] = (),
        limits: Optional[Mapping[str, int]] = None,
        rubrics: Optional[Mapping[str, Sequence[str]]] = None,
    ) -> "Orchestrator":
        """Start a new run. Refuses to touch a workspace that already holds one."""
        ws = Path(workspace)
        ledger_path = ws / LEDGER_FILE
        if (ws / STATE_FILE).exists() or (ledger_path.exists() and ledger_path.stat().st_size):
            raise OrchestratorError(f"workspace already holds a run; use Orchestrator.open(): {ws}")

        merged = dict(DEFAULT_LIMITS)
        for key, value in (limits or {}).items():
            if key not in DEFAULT_LIMITS:
                raise OrchestratorError(f"unknown limit {key!r}")
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise OrchestratorError(f"limit {key} must be a positive integer")
            merged[key] = value

        rubric_map: Dict[str, List[str]] = {}
        for gate, items in (rubrics or {}).items():
            if gate not in GATE_PHASE:
                raise OrchestratorError(f"unknown gate {gate!r}")
            items = list(items)
            if len(set(items)) != len(items) or not all(isinstance(i, str) and i for i in items):
                raise OrchestratorError(f"rubric for {gate} must be unique non-empty strings")
            rubric_map[gate] = items

        root = Path(project_root).resolve()
        if not root.is_dir():
            raise OrchestratorError(f"project_root is not a directory: {root}")
        files = []
        for item in challenge_files:
            path = Path(item)
            if not path.is_file():
                raise OrchestratorError(f"challenge file not found: {path}")
            data = path.read_bytes()
            files.append({"path": str(path), "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)})

        ws.mkdir(parents=True, exist_ok=True)
        if (ws / NEXT_FILE).exists():  # never recorded in the ledger: the action never happened
            (ws / NEXT_FILE).unlink()
        writer = LedgerWriter(
            ledger_path, run_id=run_id, evidence_root=ws / EVIDENCE_DIR, authority=issue_orchestrator_authority()
        )
        state = {
            "schema": 1,
            "run_id": run_id,
            "state": "RECEIVED",
            "project_root": str(root),
            "limits": merged,
            "rubrics": rubric_map,
            "tasks": {},
            "gates": {gate: {"status": "PENDING", "failures": 0} for gate in GATE_PHASE},
            "recovery": None,
            "recoveries_total": 0,
            "counters": {"assignment": 0, "verification": 0},
            "decisions": {},
            "seen_handoffs": [],
            "outcome": None,
            "ledger_seq": 0,
        }
        orchestrator = cls(ws, writer, None)
        try:
            orchestrator._commit(state, "reveal", "orchestrator", {"challenge_files": files})
        except Exception:
            writer.close()
            raise
        return orchestrator

    @classmethod
    def open(cls, workspace: Union[str, Path]) -> "Orchestrator":
        """Resume a run after a restart, reconciling state with the ledger."""
        ws = Path(workspace)
        state_path, next_path = ws / STATE_FILE, ws / NEXT_FILE
        state = _read_json(state_path) if state_path.exists() else None
        pending = _read_json(next_path) if next_path.exists() else None
        source = state or pending
        if source is None or not isinstance(source.get("run_id"), str):
            raise OrchestratorError(f"no run found in workspace: {ws}")

        writer = LedgerWriter(
            ws / LEDGER_FILE,
            run_id=source["run_id"],
            evidence_root=ws / EVIDENCE_DIR,
            authority=issue_orchestrator_authority(),
        )
        try:
            last = _last_state_event(ws / LEDGER_FILE)
            if last is None:
                raise OrchestratorIntegrityError("ledger holds no state events for this run")
            recorded = last["payload"]["state_digest"]
            if pending is not None and state_digest(pending) == recorded:
                _replace_durable(next_path, state_path)  # crashed after the ledger append
                state = pending
            elif state is not None and state_digest(state) == recorded:
                if next_path.exists():  # crashed before the ledger append: never happened
                    next_path.unlink()
            else:
                raise OrchestratorIntegrityError(
                    "persisted state does not match the ledger's last recorded state"
                )
            if state.get("ledger_seq") != last["seq"]:
                raise OrchestratorIntegrityError("state ledger_seq does not match the ledger")
        except Exception:
            writer.close()
            raise

        orchestrator = cls(ws, writer, state)
        orchestrator._index_evidence()
        orchestrator._release_interrupted_work()
        orchestrator._enforce_limits()
        return orchestrator

    def close(self) -> None:
        self._writer.close()

    def __enter__(self) -> "Orchestrator":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Read-only views
    # ------------------------------------------------------------------

    @property
    def run_id(self) -> str:
        return self._state["run_id"]

    @property
    def run_state(self) -> str:
        return self._state["state"]

    @property
    def ledger_path(self) -> Path:
        return self._writer.path

    @property
    def evidence_root(self) -> Path:
        return self._writer.evidence_root

    def snapshot(self) -> Dict[str, Any]:
        return copy.deepcopy(self._state)

    def task(self, task_id: str) -> Dict[str, Any]:
        if task_id not in self._state["tasks"]:
            raise OrchestratorError(f"unknown task {task_id}")
        return copy.deepcopy(self._state["tasks"][task_id])

    def checkpoint(self) -> Checkpoint:
        return self._writer.checkpoint()

    def model_gateway(self, config: Any, **kwargs: Any) -> Any:
        """A ModelGateway that records through this orchestrator's ledger writer (W§0.4)."""
        from factory.gateway import ModelGateway

        return ModelGateway(config, self._writer, **kwargs)

    # ------------------------------------------------------------------
    # Planning
    # ------------------------------------------------------------------

    def add_tasks(self, tasks: Sequence[Mapping[str, Any]], *, actor: str = "manager") -> List[str]:
        """Add planned tasks after validating them. Only the Manager plans."""
        if actor != "manager":
            raise OrchestratorError("only the manager's plan can add tasks")
        s = self._mutable()
        new: Dict[str, Dict[str, Any]] = {}
        for raw in tasks:
            task = self._validate_task(raw, s, new)
            new[task["id"]] = task
        graph = {tid: t["depends_on"] for tid, t in {**s["tasks"], **new}.items()}
        _reject_cycles(graph)
        s["tasks"].update(new)
        self._commit(s, "state_transition", actor, {"action": "tasks_added", "tasks": sorted(new, key=_task_number)})
        return sorted(new, key=_task_number)

    def _validate_task(
        self, raw: Mapping[str, Any], s: Mapping[str, Any], batch: Mapping[str, Any]
    ) -> Dict[str, Any]:
        if not isinstance(raw, Mapping):
            raise OrchestratorError("task must be a mapping")
        keys = set(raw)
        if not TASK_FIELDS <= keys or keys - TASK_FIELDS - TASK_OPTIONAL_FIELDS:
            raise OrchestratorError(
                f"task fields must be {sorted(TASK_FIELDS)} plus optional {sorted(TASK_OPTIONAL_FIELDS)}"
            )
        tid = raw["id"]
        if not isinstance(tid, str) or not TASK_ID.match(tid):
            raise OrchestratorError(f"task id must look like T-<n>: {tid!r}")
        if tid in s["tasks"] or tid in batch:
            raise OrchestratorError(f"duplicate task id {tid}")
        if not isinstance(raw["title"], str) or not raw["title"].strip():
            raise OrchestratorError(f"{tid}: title required")
        owner, verifier = raw["owner"], raw.get("verifier")
        if owner not in ROLES:
            raise OrchestratorError(f"{tid}: unknown owner {owner!r}")
        if verifier is not None and (verifier not in ROLES or verifier == owner):
            raise OrchestratorError(f"{tid}: verifier must be a different role from the owner")
        if owner == "builder" and verifier != "tester":
            raise OrchestratorError(f"{tid}: builder work must be verified independently by the tester")
        phase = raw["phase"]
        if phase not in WORKING_PHASES:
            raise OrchestratorError(f"{tid}: phase must be one of {WORKING_PHASES}")
        deps = list(raw["depends_on"])
        known = {**s["tasks"], **batch}
        for dep in deps:
            if dep == tid:
                raise OrchestratorError(f"{tid}: cannot depend on itself")
            if dep not in known:
                raise OrchestratorError(f"{tid}: unknown dependency {dep}")
            if PHASE_INDEX[known[dep]["phase"]] > PHASE_INDEX[phase]:
                raise OrchestratorError(f"{tid}: depends on {dep}, which belongs to a later phase")
        acs = raw["acceptance_criteria"]
        if not isinstance(acs, list) or not acs:
            raise OrchestratorError(f"{tid}: at least one acceptance criterion required")
        ac_ids = []
        for ac in acs:
            if not isinstance(ac, Mapping) or set(ac) != {"id", "text"} or not all(
                isinstance(ac[k], str) and ac[k].strip() for k in ("id", "text")
            ):
                raise OrchestratorError(f"{tid}: acceptance criteria need non-empty id and text")
            ac_ids.append(ac["id"])
        if len(set(ac_ids)) != len(ac_ids):
            raise OrchestratorError(f"{tid}: duplicate acceptance criterion ids")
        gates = list(raw.get("required_gates", []))
        for gate in gates:
            if gate not in GATE_PHASE:
                raise OrchestratorError(f"{tid}: unknown gate {gate}")
        paths = list(raw.get("write_paths", []))
        if not all(isinstance(p, str) and p and not p.startswith("/") and ".." not in p.split("/") for p in paths):
            raise OrchestratorError(f"{tid}: write_paths must be relative paths")
        if owner in ("builder", "tester") and not paths:
            raise OrchestratorError(f"{tid}: {owner} tasks must declare write_paths (W§7.5)")
        return {
            "id": tid,
            "title": raw["title"],
            "owner": owner,
            "verifier": verifier,
            "phase": phase,
            "depends_on": deps,
            "acceptance_criteria": [dict(ac) for ac in acs],
            "required_gates": gates,
            "write_paths": paths,
            "status": "PENDING",
            "attempts": 0,
            "recoveries": 0,
            "handoff_rejections": 0,
            "assignment": None,
            "verification": None,
            "last_failure": None,
        }

    def record_decision(self, decision_id: str, *, summary: str, actor: str = "manager") -> None:
        """Record that a Decision Record exists (required to complete some recoveries)."""
        if not isinstance(decision_id, str) or not DECISION_ID.match(decision_id):
            raise OrchestratorError("decision id must look like DR-<n>")
        if actor not in ROLES:
            raise OrchestratorError(f"unknown actor {actor!r}")
        if not isinstance(summary, str) or not summary.strip():
            raise OrchestratorError("decision summary required")
        s = self._mutable()
        if decision_id in s["decisions"]:
            raise OrchestratorError(f"{decision_id} already recorded")
        s["decisions"][decision_id] = self._writer.last_seq + 1
        self._commit(s, "decision", actor, {"decision_id": decision_id, "summary": summary})

    # ------------------------------------------------------------------
    # Assignment and execution
    # ------------------------------------------------------------------

    def assign_next(self) -> List[Dict[str, str]]:
        """Assign every eligible READY task of the current phase to its owner role.

        Tasks whose write paths overlap an active task are held back (W§7.5).
        """
        s = self._mutable()
        if s["state"] not in WORKING_PHASES:
            return []
        active = [t for t in s["tasks"].values() if t["status"] in ("ASSIGNED", "IN_PROGRESS")]
        assignments = []
        for tid in sorted(s["tasks"], key=_task_number):
            task = s["tasks"][tid]
            if task["status"] != "READY" or task["phase"] != s["state"]:
                continue
            if any(_paths_overlap(a, b) for other in active for a in task["write_paths"] for b in other["write_paths"]):
                continue
            s["counters"]["assignment"] += 1
            assignment_id = f"A-{s['counters']['assignment']:05d}"
            task["assignment"] = {"id": assignment_id, "role": task["owner"]}
            self._set_task(task, "ASSIGNED", "assigned to owner role")
            active.append(task)
            assignments.append({"task_id": tid, "role": task["owner"], "assignment_id": assignment_id})
        if assignments:
            self._commit(s, "state_transition", "orchestrator", {"action": "assigned", "assignments": assignments})
        return assignments

    def start_task(self, task_id: str, assignment_id: str) -> None:
        s = self._mutable()
        task = self._task_in(s, task_id)
        current = task["assignment"]
        if task["status"] != "ASSIGNED" or current is None or current["id"] != assignment_id:
            raise DuplicateExecutionError(
                f"{task_id} cannot start with assignment {assignment_id}: status {task['status']}"
            )
        task["attempts"] += 1
        self._set_task(task, "IN_PROGRESS", f"attempt {task['attempts']} started")
        self._commit(s, "state_transition", "orchestrator", {"action": "started", "task_id": task_id,
                                                              "assignment_id": assignment_id}, task_id=task_id)

    def abandon_attempt(self, task_id: str, reason: str) -> str:
        """End an attempt whose agent session stopped without a valid hand-off (turn limit,
        model unavailable). Counts as a failed attempt, so retry limits still apply."""
        s = self._mutable()
        task = self._task_in(s, task_id)
        if task["status"] != "IN_PROGRESS":
            raise TransitionError(f"{task_id} is not in progress")
        self._fail_task(s, task, f"attempt abandoned: {reason}")
        self._commit(s, "state_transition", "orchestrator", {"action": "attempt_abandoned", "task_id": task_id,
                                                              "reason": reason}, task_id=task_id)
        self._enforce_limits()
        return self._state["tasks"][task_id]["status"] if self._state["state"] != "BLOCKED" else "BLOCKED"

    def capture(
        self,
        role: str,
        argv: Sequence[str],
        *,
        task_id: Optional[str] = None,
        timeout: Optional[float] = None,
        env: Optional[Mapping[str, str]] = None,
        cwd: Optional[Union[str, Path]] = None,
    ) -> Dict[str, Any]:
        """Execute a command on a role's behalf and record the real result.

        ``env`` reaches the process only; it is never written to the ledger.
        """
        if role != "orchestrator":
            task = self._task_in(self._state, task_id or "")
            if task["status"] != "IN_PROGRESS":
                raise TransitionError(f"{task_id} is not in progress")
            expected = task["verifier"] if task["verification"] else task["owner"]
            if role != expected:
                raise TransitionError(f"{role} may not execute for {task_id} now; {expected} may")
        event = self._writer.capture_command(
            argv, actor=role, task_id=task_id, cwd=cwd or self._state["project_root"], timeout=timeout, env=env
        )
        self._index_event(event)
        return event

    # Events that change state only ever come from the orchestrator's own methods.
    _STATE_EVENTS = frozenset({"reveal", "state_transition", "handoff", "handoff_rejected", "gate",
                               "delivery", "decision"})

    def record(self, event_type: str, *, actor: str, payload: Mapping[str, Any],
               task_id: Optional[str] = None, evidence: Sequence[Path] = ()) -> Dict[str, Any]:
        """Record a non-state fact the orchestrator observed (commit, push, test run, human input)."""
        if event_type in self._STATE_EVENTS:
            raise OrchestratorError(f"{event_type} events are recorded only by orchestrator transitions")
        event = self._writer.append(event_type, actor=actor, payload=payload, task_id=task_id, evidence=evidence)
        self._index_event(event)
        return event

    # ------------------------------------------------------------------
    # Hand-offs
    # ------------------------------------------------------------------

    def submit_handoff(self, role: str, handoff: Mapping[str, Any]) -> Dict[str, Any]:
        """Validate and apply an agent hand-off. ``role`` is set by the orchestrator."""
        if role not in ROLES:
            raise OrchestratorError(f"unknown role {role!r}")
        s = self._mutable()
        errors, task, counted = self._validate_handoff(role, handoff, s)
        handoff_id = handoff.get("handoff_id") if isinstance(handoff, Mapping) else None
        if isinstance(handoff_id, str) and handoff_id and handoff_id not in s["seen_handoffs"]:
            s["seen_handoffs"].append(handoff_id)
        record = self._store_handoff(role, handoff)
        task_id = task["id"] if task else None

        if errors:
            if counted and task is not None:
                task["handoff_rejections"] += 1
                if task["handoff_rejections"] > s["limits"]["max_handoff_rejections"]:
                    self._fail_task(s, task, "hand-off rejected too many times")
            self._commit(s, "handoff_rejected", role, {"handoff_id": handoff_id, "errors": errors,
                                                        "counted": counted}, task_id=task_id, evidence=[record])
            self._enforce_limits()
            return {"accepted": False, "errors": errors, "task_status": task["status"] if task else None}

        kind = handoff["type"]
        result: Dict[str, Any] = {"accepted": True, "errors": []}
        if kind == "work_submitted":
            task["handoff_rejections"] = 0
            if task["verifier"]:
                s["counters"]["verification"] += 1
                verification_id = f"V-{s['counters']['verification']:05d}"
                task["verification"] = {"id": verification_id, "role": task["verifier"]}
                result["verification_id"] = verification_id
            else:
                self._complete(task)
        elif kind == "verified":
            self._complete(task)
        else:  # work_failed or defect
            self._fail_task(s, task, handoff["reason"])
        payload = {"handoff_id": handoff_id, "type": kind}
        if "verification_id" in result:
            payload["verification_id"] = result["verification_id"]
        self._commit(s, "handoff", role, payload, task_id=task_id, evidence=[record])
        self._enforce_limits()
        result["task_status"] = self._state["tasks"][task_id]["status"]
        return result

    def _validate_handoff(
        self, role: str, h: Any, s: Dict[str, Any]
    ) -> Tuple[List[str], Optional[Dict[str, Any]], bool]:
        if not isinstance(h, Mapping):
            return ["hand-off must be an object"], None, False
        try:
            canonical_json(dict(h))
        except (TypeError, ValueError):
            return ["hand-off is not valid JSON data"], None, False
        handoff_id = h.get("handoff_id")
        if not isinstance(handoff_id, str) or not handoff_id:
            return ["handoff_id required"], None, False
        if handoff_id in s["seen_handoffs"]:
            return [f"duplicate handoff_id {handoff_id}"], None, False
        kind = h.get("type")
        if kind not in HANDOFF_FIELDS:
            return [f"unknown hand-off type {kind!r}"], None, False
        task = s["tasks"].get(h.get("task_id"))
        if task is None:
            return [f"unknown task {h.get('task_id')!r}"], None, False

        if kind in ("work_submitted", "work_failed"):
            expected_role, ref_key, current = task["owner"], "assignment_id", task["assignment"]
            if task["verification"] is not None:
                return ["work already submitted; awaiting independent verification"], task, False
        else:
            expected_role, ref_key, current = task["verifier"], "verification_id", task["verification"]
        if task["status"] != "IN_PROGRESS" or current is None or h.get(ref_key) != current["id"]:
            return [f"stale or unknown {ref_key} for {task['id']} (status {task['status']})"], task, False
        if role != expected_role:
            return [f"{kind} must come from {expected_role}, not {role}"], task, False

        errors: List[str] = []
        keys = set(h)
        if keys - HANDOFF_FIELDS[kind] - OPTIONAL_HANDOFF_FIELDS or not HANDOFF_FIELDS[kind] <= keys:
            errors.append(f"{kind} fields must be exactly {sorted(HANDOFF_FIELDS[kind])}")
        if "from" in h and h["from"] != role:
            errors.append("'from' does not match the invoking role")
        text_key = "summary" if kind in ("work_submitted", "verified") else "reason"
        if not isinstance(h.get(text_key), str) or not h[text_key].strip():
            errors.append(f"{text_key} must be a non-empty string")
        errors += self._check_evidence(h.get("evidence"), role, "evidence", required=kind == "defect")
        if kind in ("work_submitted", "verified"):
            errors += self._check_criteria(task, h.get("acceptance_criteria"), role)
        return errors, task, True

    def _check_criteria(self, task: Mapping[str, Any], results: Any, role: str) -> List[str]:
        if not isinstance(results, list):
            return ["acceptance_criteria must be a list"]
        errors = []
        expected = {ac["id"] for ac in task["acceptance_criteria"]}
        seen = set()
        for item in results:
            if not isinstance(item, Mapping) or set(item) != {"id", "status", "evidence"}:
                errors.append("each criterion result needs exactly id, status and evidence")
                continue
            seen.add(item["id"])
            if item["id"] not in expected:
                errors.append(f"unknown acceptance criterion {item['id']!r}")
            if item["status"] != "met":
                errors.append(f"{item['id']} is not met; submit work_failed or defect instead")
            errors += self._check_evidence(item["evidence"], role, item["id"], required=True)
        missing = sorted(expected - seen)
        if missing:
            errors.append(f"acceptance criteria without results: {', '.join(missing)}")
        return errors

    def _check_evidence(self, paths: Any, role: str, label: str, *, required: bool) -> List[str]:
        if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
            return [f"{label}: evidence must be a list of paths"]
        if required and not paths:
            return [f"{label}: execution evidence required"]
        errors = []
        for path in paths:
            actor = self._evidence_actor.get(path)
            if actor is None:
                errors.append(f"{label}: {path} is not orchestrator-recorded execution evidence")
            elif actor != role:
                errors.append(f"{label}: {path} was produced by {actor}, not by {role}")
        return errors

    def _store_handoff(self, role: str, handoff: Any) -> Path:
        path = self.evidence_root / "handoffs" / f"H-{self._writer.last_seq + 1:06d}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            body = canonical_json({"role": role, "handoff": dict(handoff)})
        except (TypeError, ValueError):
            body = canonical_json({"role": role, "handoff": None, "note": "not representable as JSON"})
        with path.open("xb") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        return path

    # ------------------------------------------------------------------
    # Gates
    # ------------------------------------------------------------------

    def evaluate_gate(
        self,
        gate: str,
        *,
        checks: Sequence[Check] = (),
        rubric_answers: Sequence[Mapping[str, Any]] = (),
        route_phase: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run mechanical checks, score rubric answers, compute and record the verdict.

        PASS only if at least one item was evaluated, every check passed and
        every required rubric item is a 'yes' whose citations verify (W§6.1).
        """
        if gate not in GATE_PHASE:
            raise OrchestratorError(f"unknown gate {gate!r}")
        s = self._mutable()
        phase = GATE_PHASE[gate]
        if s["state"] != phase:
            raise TransitionError(f"{gate} can only be evaluated in {phase}; run is {s['state']}")
        unfinished = [tid for tid, t in s["tasks"].items() if t["phase"] == phase and t["status"] != "COMPLETED"]
        if unfinished:
            raise TransitionError(f"{gate}: stage tasks not completed: {', '.join(sorted(unfinished))}")
        route = route_phase or phase
        if route not in WORKING_PHASES or PHASE_INDEX[route] > PHASE_INDEX[phase]:
            raise OrchestratorError(f"route_phase must be {phase} or an earlier phase")

        check_results = []
        for name, check in checks:
            try:
                outcome = check()
                passed, detail = outcome if isinstance(outcome, tuple) else (outcome, "")
                passed = passed is True
            except Exception as exc:  # a crashing check is a failing check
                passed, detail = False, f"check raised {type(exc).__name__}: {exc}"
            check_results.append({"name": name, "passed": passed, "detail": str(detail)})
        rubric_results = self._score_rubric(gate, rubric_answers, s)

        reasons = [f"check failed: {c['name']}" for c in check_results if not c["passed"]]
        reasons += [f"rubric {r['id']}: {r['result']}" for r in rubric_results if r["result"] != "verified_yes"]
        if not check_results and not rubric_results:
            reasons.append("nothing was evaluated; a gate cannot pass without evidence")
        verdict = "FAIL" if reasons else "PASS"

        record = s["gates"][gate]
        record["status"] = verdict
        if verdict == "FAIL":
            record["failures"] += 1
            limit = s["limits"]["max_gate_failures"]
            if record["failures"] <= limit:
                self._enter_recovery(s, {"kind": "gate", "gate": gate, "route": route,
                                         "requires_decision": record["failures"] == limit})
        self._commit(s, "gate", "orchestrator", {"gate": gate, "verdict": verdict, "checks": check_results,
                                                  "rubric": rubric_results, "reasons": reasons,
                                                  "failures": record["failures"]})
        self._enforce_limits()
        return {"gate": gate, "verdict": verdict, "reasons": reasons, "run_state": self.run_state}

    def _score_rubric(self, gate: str, answers: Sequence[Mapping[str, Any]], s: Mapping[str, Any]) -> List[Dict[str, Any]]:
        required = s["rubrics"].get(gate, [])
        by_id: Dict[str, Mapping[str, Any]] = {}
        for answer in answers:
            if isinstance(answer, Mapping) and isinstance(answer.get("id"), str):
                by_id.setdefault(answer["id"], answer)
        results = []
        for item in required:
            answer = by_id.get(item)
            if answer is None:
                results.append({"id": item, "result": "missing"})
            elif answer.get("answer") != "yes":
                results.append({"id": item, "result": f"answered {answer.get('answer')!r}"})
            else:
                problems = self._verify_citations(answer.get("citations"), Path(s["project_root"]))
                results.append({"id": item, "result": "verified_yes" if not problems else
                                "unverified citation: " + "; ".join(problems)})
        for extra in sorted(set(by_id) - set(required)):
            results.append({"id": extra, "result": "not in the frozen rubric"})
        return results

    @staticmethod
    def _verify_citations(citations: Any, root: Path) -> List[str]:
        if not isinstance(citations, list) or not citations:
            return ["at least one citation required"]
        problems = []
        for citation in citations:
            if not isinstance(citation, Mapping) or set(citation) != {"path", "quote"}:
                problems.append("citation needs exactly path and quote")
                continue
            path, quote = citation["path"], citation["quote"]
            if not isinstance(quote, str) or not quote.strip() or not isinstance(path, str):
                problems.append("empty quote or path")
                continue
            target = (root / path).resolve()
            try:
                target.relative_to(root)
            except ValueError:
                problems.append(f"{path} is outside the project")
                continue
            if not target.is_file():
                problems.append(f"{path} does not exist")
            elif quote not in target.read_text("utf-8", errors="replace"):
                problems.append(f"quote not found in {path}")
        return problems

    # ------------------------------------------------------------------
    # Run progression, recovery, delivery
    # ------------------------------------------------------------------

    def advance(self) -> Dict[str, Any]:
        """Move to the next phase if, and only if, the current phase's exit guard holds."""
        current = self._state["state"]
        if current not in WORKING_PHASES or current == "READY_TO_DELIVER":
            hint = "use deliver()" if current == "READY_TO_DELIVER" else "use complete_recovery()" \
                if current == "RECOVERING" else "run is finished"
            return {"advanced": False, "from": current, "unmet": [hint]}
        unmet = self._exit_unmet(self._state, current)
        if unmet:
            return {"advanced": False, "from": current, "unmet": unmet}
        s = self._mutable()
        target = WORKING_PHASES[PHASE_INDEX[current] + 1]
        self._set_run(s, target)
        self._commit(s, "state_transition", "orchestrator", {"action": "advanced", "from": current, "to": target})
        return {"advanced": True, "from": current, "to": target}

    def complete_recovery(self, *, decision: Optional[str] = None) -> str:
        """Leave RECOVERING for the routed phase. Some recoveries require a recorded DR."""
        s = self._mutable()
        if s["state"] != "RECOVERING":
            raise TransitionError("run is not recovering")
        recovery = s["recovery"]
        if recovery["requires_decision"]:
            recorded_at = s["decisions"].get(decision or "")
            if recorded_at is None or recorded_at <= recovery["entered_seq"]:
                raise TransitionError("this recovery requires a Decision Record recorded after the failure")
        route = recovery["route"]
        for cause in recovery["causes"]:
            if cause["kind"] == "task":
                task = s["tasks"][cause["task_id"]]
                if task["status"] == "BLOCKED":
                    task["recoveries"] += 1
                    task["attempts"] = 0
                    self._set_task(task, "PENDING", "recovery: new approach")
        for gate, phase in GATE_PHASE.items():
            if PHASE_INDEX[phase] >= PHASE_INDEX[route] and s["gates"][gate]["status"] != "PENDING":
                s["gates"][gate]["status"] = "STALE"  # must be re-evaluated on current evidence
        for task in s["tasks"].values():
            if PHASE_INDEX[task["phase"]] > PHASE_INDEX[route] and task["status"] == "COMPLETED":
                task["attempts"] = 0
                self._set_task(task, "PENDING", "re-run required after recovery to an earlier phase")
        s["recovery"] = None
        self._set_run(s, route)
        self._commit(s, "state_transition", "orchestrator", {"action": "recovered", "to": route,
                                                              "decision": decision})
        return route

    def deliver(self) -> Dict[str, Any]:
        """Deliver only if every gate passed, every task completed and the ledger verifies."""
        s = self._mutable()
        if s["state"] != "READY_TO_DELIVER":
            raise TransitionError(f"delivery is only possible from READY_TO_DELIVER, not {s['state']}")
        unmet = [f"{g} is {r['status']}" for g, r in s["gates"].items() if r["status"] != "PASS"]
        unmet += [f"{tid} is {t['status']}" for tid, t in s["tasks"].items() if t["status"] != "COMPLETED"]
        check = verify_ledger(self.ledger_path, run_id=self.run_id, evidence_root=self.evidence_root)
        unmet += [f"ledger: {error}" for error in check.errors]
        if unmet:
            raise TransitionError("delivery refused: " + "; ".join(unmet))
        report = self._write_report(s, "DELIVERED", "all gates passed")
        self._set_run(s, "DELIVERED")
        s["outcome"] = {"status": "DELIVERED", "report": report.relative_to(self.evidence_root).as_posix()}
        self._commit(s, "delivery", "orchestrator", {"status": "DELIVERED"}, evidence=[report])
        return {"status": "DELIVERED", "report": report, "checkpoint": self.checkpoint()}

    def block(self, reason: str, *, requires_human: bool = False) -> Dict[str, Any]:
        """End the run honestly as BLOCKED (W§7.3: human only for genuine blockers)."""
        if not isinstance(reason, str) or not reason.strip():
            raise OrchestratorError("a reason is required")
        s = self._mutable()
        report = self._write_report(s, "BLOCKED", reason, requires_human=requires_human)
        self._set_run(s, "BLOCKED")
        s["outcome"] = {"status": "BLOCKED", "reason": reason, "requires_human": requires_human,
                        "report": report.relative_to(self.evidence_root).as_posix()}
        self._commit(s, "delivery", "orchestrator", {"status": "BLOCKED", "reason": reason,
                                                      "requires_human": requires_human}, evidence=[report])
        return {"status": "BLOCKED", "report": report, "checkpoint": self.checkpoint()}

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _mutable(self) -> Dict[str, Any]:
        if self._state.get("state") in TERMINAL_STATES:
            raise TransitionError(f"run is {self._state['state']}; no further changes are allowed")
        self._changes = []
        return copy.deepcopy(self._state)

    def _task_in(self, s: Mapping[str, Any], task_id: str) -> Dict[str, Any]:
        if task_id not in s["tasks"]:
            raise OrchestratorError(f"unknown task {task_id!r}")
        return s["tasks"][task_id]

    def _set_run(self, s: Dict[str, Any], target: str) -> None:
        if target not in RUN_TRANSITIONS[s["state"]]:
            raise TransitionError(f"run transition {s['state']} -> {target} is not allowed")
        self._changes.append({"run": {"from": s["state"], "to": target}})
        s["state"] = target

    def _set_task(self, task: Dict[str, Any], target: str, why: str) -> None:
        if target not in TASK_TRANSITIONS[task["status"]]:
            raise TransitionError(f"{task['id']}: transition {task['status']} -> {target} is not allowed")
        self._changes.append({"task": task["id"], "from": task["status"], "to": target, "why": why})
        task["status"] = target

    def _complete(self, task: Dict[str, Any]) -> None:
        task["assignment"] = None
        task["verification"] = None
        task["handoff_rejections"] = 0
        self._set_task(task, "COMPLETED", "accepted with execution evidence")

    def _fail_task(self, s: Dict[str, Any], task: Dict[str, Any], reason: str) -> None:
        task["assignment"] = None
        task["verification"] = None
        task["handoff_rejections"] = 0
        task["last_failure"] = reason
        self._set_task(task, "FAILED", reason)
        if task["attempts"] < s["limits"]["max_task_attempts"]:
            self._set_task(task, "READY", f"retry {task['attempts'] + 1} of {s['limits']['max_task_attempts']}")
        else:
            self._set_task(task, "BLOCKED", "attempt limit reached")
            self._enter_recovery(s, {"kind": "task", "task_id": task["id"], "route": task["phase"],
                                     "requires_decision": True})

    def _enter_recovery(self, s: Dict[str, Any], cause: Dict[str, Any]) -> None:
        if s["state"] == "RECOVERING":
            recovery = s["recovery"]
            recovery["causes"].append(cause)
            recovery["requires_decision"] = recovery["requires_decision"] or cause["requires_decision"]
            if PHASE_INDEX[cause["route"]] < PHASE_INDEX[recovery["route"]]:
                recovery["route"] = cause["route"]
            return
        s["recoveries_total"] += 1
        s["recovery"] = {"causes": [cause], "route": cause["route"], "requires_decision": cause["requires_decision"],
                         "entered_seq": self._writer.last_seq + 1}
        self._set_run(s, "RECOVERING")

    def _refresh(self, s: Dict[str, Any]) -> None:
        """Deterministically promote PENDING tasks whose guards now hold."""
        for tid in sorted(s["tasks"], key=_task_number):
            task = s["tasks"][tid]
            if task["status"] != "PENDING" or task["phase"] != s["state"]:
                continue
            if all(s["tasks"][d]["status"] == "COMPLETED" for d in task["depends_on"]) and all(
                s["gates"][g]["status"] == "PASS" for g in task["required_gates"]
            ):
                self._set_task(task, "READY", "dependencies and gates satisfied")

    def _exit_unmet(self, s: Mapping[str, Any], phase: str) -> List[str]:
        unmet = [f"{tid} is {t['status']}" for tid, t in sorted(s["tasks"].items(), key=lambda kv: _task_number(kv[0]))
                 if t["phase"] == phase and t["status"] != "COMPLETED"]
        unmet += [f"{g} is {s['gates'][g]['status']}" for g, p in GATE_PHASE.items()
                  if p == phase and s["gates"][g]["status"] != "PASS"]
        return unmet

    def _enforce_limits(self) -> None:
        s = self._state
        if s["state"] in TERMINAL_STATES:
            return
        reasons = [f"{g} failed {r['failures']} times (limit {s['limits']['max_gate_failures']})"
                   for g, r in s["gates"].items() if r["failures"] > s["limits"]["max_gate_failures"]]
        if s["recoveries_total"] > s["limits"]["max_recoveries"]:
            reasons.append(f"{s['recoveries_total']} recoveries exceed the limit of {s['limits']['max_recoveries']}")
        reasons += [f"{tid} still failing after {t['recoveries']} recoveries"
                    for tid, t in s["tasks"].items()
                    if t["status"] == "BLOCKED" and t["recoveries"] >= s["limits"]["max_task_recoveries"]]
        if reasons:
            self.block("limit exhausted: " + "; ".join(reasons))

    def _release_interrupted_work(self) -> None:
        """After a restart, no task may silently continue or run twice."""
        if self._state["state"] in TERMINAL_STATES:
            return
        s = self._mutable()
        for tid in sorted(s["tasks"], key=_task_number):
            task = s["tasks"][tid]
            if task["status"] == "ASSIGNED":
                task["assignment"] = None
                self._set_task(task, "READY", "released after restart; never started")
            elif task["status"] == "IN_PROGRESS" and task["verification"] is not None:
                s["counters"]["verification"] += 1
                task["verification"] = {"id": f"V-{s['counters']['verification']:05d}", "role": task["verifier"]}
                self._changes.append({"task": tid, "verification_reissued": task["verification"]["id"]})
            elif task["status"] == "IN_PROGRESS":
                self._fail_task(s, task, "interrupted: orchestrator restarted during execution")
        if self._changes:
            self._commit(s, "state_transition", "orchestrator", {"action": "resumed_after_restart"})

    def _write_report(self, s: Mapping[str, Any], status: str, reason: str, *, requires_human: bool = False) -> Path:
        head = self._writer.checkpoint()
        report = {
            "run_id": s["run_id"],
            "status": status,
            "reason": reason,
            "requires_human": requires_human,
            "state_before": s["state"],
            "tasks": {tid: {"status": t["status"], "attempts": t["attempts"], "recoveries": t["recoveries"],
                            "last_failure": t["last_failure"]} for tid, t in s["tasks"].items()},
            "gates": s["gates"],
            "decisions": sorted(s["decisions"]),
            "ledger_before_report": {"seq": head.seq, "head_hash": head.head_hash},
        }
        path = self.evidence_root / "reports" / f"{status.lower()}-{head.seq + 1:06d}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as handle:
            handle.write(json.dumps(report, indent=2, sort_keys=True).encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        return path

    def _commit(
        self,
        s: Dict[str, Any],
        event_type: str,
        actor: str,
        payload: Mapping[str, Any],
        *,
        task_id: Optional[str] = None,
        evidence: Sequence[Path] = (),
    ) -> Dict[str, Any]:
        """Persist one state change: pending state, ledger event, then atomic swap."""
        self._refresh(s)
        s["ledger_seq"] = self._writer.last_seq + 1
        digest = state_digest(s)
        next_path, state_path = self.workspace / NEXT_FILE, self.workspace / STATE_FILE
        _write_durable(next_path, canonical_json(s))
        body = dict(payload)
        if self._changes:
            body["changes"] = list(self._changes)
        body["state_digest"] = digest
        try:
            event = self._writer.append(event_type, actor=actor, payload=body, task_id=task_id, evidence=evidence)
        except Exception:
            next_path.unlink()
            raise
        _replace_durable(next_path, state_path)
        self._state = s
        self._changes = []
        return event

    def _index_evidence(self) -> None:
        for event in _read_events(self.ledger_path):
            self._index_event(event)

    def _index_event(self, event: Mapping[str, Any]) -> None:
        if event["type"] in EXECUTION_EVENT_TYPES:
            for ref in event["evidence"]:
                self._evidence_actor[ref["path"]] = event["actor"]


def _read_events(path: Path) -> List[Dict[str, Any]]:
    return [json.loads(line) for line in path.read_text("utf-8").splitlines() if line]


def _last_state_event(path: Path) -> Optional[Dict[str, Any]]:
    for event in reversed(_read_events(path)):
        if "state_digest" in event.get("payload", {}):
            return event
    return None


def _reject_cycles(graph: Mapping[str, Sequence[str]]) -> None:
    visiting, done = set(), set()

    def visit(node: str, trail: Tuple[str, ...]) -> None:
        if node in done:
            return
        if node in visiting:
            raise OrchestratorError("dependency cycle: " + " -> ".join(trail + (node,)))
        visiting.add(node)
        for dep in graph.get(node, ()):
            visit(dep, trail + (node,))
        visiting.discard(node)
        done.add(node)

    for node in sorted(graph):
        visit(node, ())
