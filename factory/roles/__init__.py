"""Role contracts, briefs and permissions for the four factory roles.

Model-independent: roles exchange plain JSON with the orchestrator. Nothing
here calls a model, holds credentials, or can write the ledger — this module
only builds context packages and validates role output BEFORE the
orchestrator acts on it (W§0.1, W§11).

Frozen files (briefs/, spec/, schemas/) are hash-listed in manifest.json and
verified on every load, so a changed brief or contract is refused.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from factory.roles.schema import validate as validate_schema

ROLES = ("manager", "builder", "tester", "reviewer")
ROLE_DIR = Path(__file__).resolve().parent
MANIFEST_FILE = "manifest.json"
FROZEN_GLOBS = ("briefs/*.md", "spec/*.json", "schemas/*.json")
FACTORY_DIR = "factory-logs"  # the run's trail inside the challenge repo (official rules)
INPUT_CONTRACT = "role_input/1"
OUTPUT_CONTRACT = "role_output/1"

# Paths no role may write (C§8, C§1.3). Matched with fnmatch; '*' crosses '/'.
PROTECTED_WRITE = (
    ".git", ".git/*",
    "factory-logs/policy", "factory-logs/policy/*", "factory-logs/paths.yaml",
    "factory-logs/ledger.jsonl", "factory-logs/state.json", "factory-logs/state.next.json",
    "factory-logs/evidence", "factory-logs/evidence/*", "factory-logs/handoffs/*", "factory-logs/reviews/*",
    "factory-logs/agent-log.txt", "factory-logs/reporter-log.txt", "factory-logs/issues-seen.json",
    "factory-logs/now.txt",
)
# Substrings that may not appear in any command argument (guardrail; see docs/ROLES.md).
PROTECTED_TOKENS = ("ledger.jsonl", "state.json", "state.next.json", "factory-logs/policy",
                    "factory-logs/evidence", "factory-logs/handoffs", "factory-logs/reviews", ".git/")
SECRETS = (".env", ".env.*", "*/.env", "*/.env.*", "*.pem", "*.key", "*id_rsa*", "*id_ed25519*",
           "*credentials*", "secrets/*", "*/secrets/*", ".netrc", "*/.netrc")
FACTORY_RECORDS = ("factory-logs/ledger.jsonl", "factory-logs/evidence/*", "factory-logs/handoffs/*", "factory-logs/reviews/*")
MANAGER_DOCS = ("factory-logs/PROBLEM_BRIEF.md", "factory-logs/ASSUMPTIONS.md", "factory-logs/RISKS.md",
                "factory-logs/HUMAN_IMPACT.md", "factory-logs/PLAN.md", "factory-logs/intake/INTAKE_REPORT.md",
                "factory-logs/DELIVERY_REPORT.md", "factory-logs/BLOCKED_REPORT.md")
APPEND_ONLY = ("factory-logs/DECISIONS.md", "factory-logs/FAILURES.md")
TEST_PLAN = "factory-logs/TEST_PLAN.md"


class RoleContractError(Exception):
    """A role contract, brief or context package is invalid."""


class FrozenConfigError(RoleContractError):
    """A frozen role file is missing, unlisted or has been modified."""


# ---------------------------------------------------------------------------
# Frozen files
# ---------------------------------------------------------------------------


def _frozen_files(root: Path) -> List[str]:
    return sorted(p.relative_to(root).as_posix() for pattern in FROZEN_GLOBS for p in root.glob(pattern))


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def freeze(root: Path = ROLE_DIR, *, force: bool = False) -> Dict[str, str]:
    """Write manifest.json (a human, pre-reveal action). Refuses to overwrite unless forced."""
    manifest = root / MANIFEST_FILE
    if manifest.exists() and not force:
        raise FrozenConfigError(f"{manifest} exists; re-freezing requires force=True")
    files = {name: _sha256(root / name) for name in _frozen_files(root)}
    manifest.write_text(json.dumps({"contract": "role_manifest/1", "files": files}, indent=2, sort_keys=True) + "\n")
    return files


def verify_frozen(root: Path = ROLE_DIR) -> Dict[str, str]:
    """Raise FrozenConfigError unless every frozen file matches the manifest exactly."""
    manifest_path = root / MANIFEST_FILE
    try:
        listed: Dict[str, str] = json.loads(manifest_path.read_text("utf-8"))["files"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise FrozenConfigError(f"role manifest missing or unreadable: {manifest_path}") from exc
    actual = _frozen_files(root)
    problems = [f"unlisted file: {name}" for name in actual if name not in listed]
    problems += [f"missing file: {name}" for name in listed if name not in actual]
    problems += [f"modified file: {name}" for name in actual if name in listed and _sha256(root / name) != listed[name]]
    if problems:
        raise FrozenConfigError("frozen role files do not match the manifest: " + "; ".join(problems))
    return listed


# ---------------------------------------------------------------------------
# Contracts
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RoleContract:
    role: str
    spec: Mapping[str, Any]
    brief: str
    brief_sha256: str
    input_schema: Mapping[str, Any]
    output_schema: Mapping[str, Any]


def load_contract(role: str, root: Path = ROLE_DIR) -> RoleContract:
    if role not in ROLES:
        raise RoleContractError(f"unknown role {role!r}")
    verify_frozen(root)
    spec = json.loads((root / "spec" / f"{role}.json").read_text("utf-8"))
    brief_path = root / spec["brief"]
    return RoleContract(
        role=role,
        spec=spec,
        brief=brief_path.read_text("utf-8"),
        brief_sha256=_sha256(brief_path),
        input_schema=json.loads((root / "schemas" / "input.schema.json").read_text("utf-8")),
        output_schema=json.loads((root / "schemas" / "output.schema.json").read_text("utf-8")),
    )


# ---------------------------------------------------------------------------
# Permissions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PathPolicy:
    """Project path classes, declared at planning time (W§2-S4 paths.yaml)."""

    source: Tuple[str, ...]
    tests: Tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.source or not self.tests:
            raise RoleContractError("PathPolicy needs at least one source glob and one test glob")


def _normalise(path: Any) -> Optional[str]:
    if not isinstance(path, str) or not path or "\\" in path or "\x00" in path:
        return None
    candidate = PurePosixPath(path)
    if candidate.is_absolute() or ".." in candidate.parts:
        return None
    text = candidate.as_posix()
    return text[2:] if text.startswith("./") else text


def _matches(path: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns)


class Permissions:
    """What one role may read, write and run. Deny by default."""

    def __init__(self, role: str, paths: PathPolicy, *, allowed_executables: Sequence[str] = (),
                 root: Path = ROLE_DIR) -> None:
        self.role = role
        self.paths = paths
        self.allowed_executables = frozenset(allowed_executables)
        self.spec = load_contract(role, root).spec

    def _classes(self, path: str) -> set:
        classes = set()
        if path.startswith(FACTORY_DIR + "/"):
            pass  # factory documents and records are never source code or tests, whatever the globs say
        elif _matches(path, self.paths.tests):
            classes.add("tests")
        elif _matches(path, self.paths.source):
            classes.add("source")
        if path == TEST_PLAN:
            classes.add("test_plan")
        if path in MANAGER_DOCS:
            classes.add("manager_docs")
        if path in APPEND_ONLY:
            classes.add("records")
        if _matches(path, FACTORY_RECORDS):
            classes.add("factory_records")
        return classes

    def can_read(self, path: Any, ref: str = "head") -> Tuple[bool, str]:
        norm = _normalise(path)
        if norm is None:
            return False, f"invalid path {path!r}"
        if _matches(norm, SECRETS):
            return False, f"{norm} may contain secrets"
        classes = self._classes(norm)
        denied = set(self.spec["read"]["deny"])
        if "source_head" in denied and "source" in classes and ref != "baseline":
            return False, f"{self.role} may read {norm} only at the baseline"
        blocked = classes & denied
        if blocked:
            return False, f"{self.role} may not read {norm} ({', '.join(sorted(blocked))})"
        return True, ""

    def can_write(self, path: Any, mode: str) -> Tuple[bool, str]:
        norm = _normalise(path)
        if norm is None:
            return False, f"invalid path {path!r}"
        if _matches(norm, PROTECTED_WRITE) or _matches(norm, SECRETS):
            return False, f"{norm} is protected"
        classes = self._classes(norm)
        if "records" in classes:
            if "records" not in self.spec["append"]:
                return False, f"{self.role} may not write {norm}"
            if mode != "append":
                return False, f"{norm} is append-only"
            return True, ""
        if classes & set(self.spec["write"]):
            return True, ""
        return False, f"{self.role} may not write {norm}"

    def check_argv(self, argv: Sequence[str], recorded: Sequence[Mapping[str, Any]] = ()) -> List[str]:
        mode = self.spec["run"]
        if mode == "none":
            return [f"{self.role} may not run commands"]
        if mode == "recorded_only":
            if not any(list(cmd["argv"]) == list(argv) for cmd in recorded):
                return ["reviewer may only re-run a recorded command, unchanged"]
            return []
        errors = []
        executable = PurePosixPath(argv[0]).name
        if not self.allowed_executables:
            errors.append("no executables are permitted by the frozen policy")
        elif argv[0] not in self.allowed_executables and executable not in self.allowed_executables:
            errors.append(f"{argv[0]!r} is not a permitted executable")
        for index, arg in enumerate(argv):
            if any(token in arg for token in PROTECTED_TOKENS):
                errors.append(f"argument refers to a protected path: {arg!r}")
            if arg == ".." or "../" in arg or arg.endswith("/..") or (index > 0 and arg.startswith("/")):
                errors.append(f"argument escapes the worktree: {arg!r}")
        return errors


# ---------------------------------------------------------------------------
# Context packages (input contract)
# ---------------------------------------------------------------------------


def build_context(
    role: str,
    *,
    run_id: str,
    stage: str,
    permissions: Permissions,
    task: Optional[Mapping[str, Any]] = None,
    assignment: Optional[Mapping[str, str]] = None,
    gate: Optional[Mapping[str, Any]] = None,
    inputs: Sequence[Mapping[str, Any]] = (),
    max_turns: int,
    max_input_chars: Optional[int] = None,
    root: Path = ROLE_DIR,
) -> Dict[str, Any]:
    """Assemble and validate the package one role invocation receives (W§11.3)."""
    contract = load_contract(role, root)
    if permissions.role != role:
        raise RoleContractError("permissions belong to a different role")
    errors = []
    allowed_kinds = set(contract.spec["input_kinds"])
    for item in inputs:
        if item.get("kind") not in allowed_kinds:
            errors.append(f"{role} may not receive input kind {item.get('kind')!r}")
        if item.get("path") is not None:
            ok, why = permissions.can_read(item["path"], item.get("ref") or "head")
            if not ok:
                errors.append(f"input {item.get('id')}: {why}")
    if max_input_chars is not None and sum(len(i.get("content", "")) for i in inputs) > max_input_chars:
        errors.append(f"inputs exceed {max_input_chars} characters; excerpt by ID instead of truncating")
    if role == "reviewer" and gate is None:
        errors.append("a reviewer context needs a gate and its rubric")
    if role != "reviewer" and gate is not None:
        errors.append("only the reviewer receives a gate rubric")
    if errors:
        raise RoleContractError("; ".join(errors))

    context = {
        "contract": INPUT_CONTRACT,
        "role": role,
        "run_id": run_id,
        "stage": stage,
        "brief": contract.brief,
        "brief_sha256": contract.brief_sha256,
        "task": dict(task) if task is not None else None,
        "assignment": dict(assignment) if assignment is not None else None,
        "gate": dict(gate) if gate is not None else None,
        "inputs": [dict(item) for item in inputs],
        "allowed_actions": list(contract.spec["allowed_actions"]),
        "output_contract": OUTPUT_CONTRACT,
        "limits": {"max_turns": max_turns},
    }
    schema_errors = validate_schema(context, contract.input_schema)
    if schema_errors:
        raise RoleContractError("context package invalid: " + "; ".join(schema_errors))
    return context


# ---------------------------------------------------------------------------
# Output validation (output contract)
# ---------------------------------------------------------------------------


def parse_output(text: str) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """Strict: the whole reply must be exactly one JSON object, with no duplicate keys."""
    def no_duplicates(pairs):
        keys = [k for k, _ in pairs]
        if len(keys) != len(set(keys)):
            raise ValueError(f"duplicate keys: {sorted({k for k in keys if keys.count(k) > 1})}")
        return dict(pairs)

    try:
        value = json.loads(text, object_pairs_hook=no_duplicates)
    except (TypeError, ValueError) as exc:
        return None, [f"reply is not a single JSON object: {exc}"]
    if not isinstance(value, dict):
        return None, ["reply must be a JSON object"]
    return value, []


def validate_output(output: Any, *, context: Mapping[str, Any], permissions: Permissions,
                    root: Path = ROLE_DIR) -> List[str]:
    """Return errors; empty means the orchestrator may act on this output."""
    if isinstance(output, str):
        output, errors = parse_output(output)
        if errors:
            return errors
    role = context["role"]
    if permissions.role != role:
        return ["permissions belong to a different role"]
    contract = load_contract(role, root)
    if context.get("brief_sha256") != contract.brief_sha256:
        return ["context was built from a different brief than the frozen one"]
    errors = validate_schema(output, contract.output_schema)
    if errors:
        return errors
    action = output["action"]
    if action not in contract.spec["allowed_actions"]:
        return [f"{role} may not use the {action!r} action"]
    return _SEMANTIC[action](output, context, permissions, contract)


def _check_read(o, context, permissions, contract) -> List[str]:
    ok, why = permissions.can_read(o["path"], o.get("ref", "head"))
    return [] if ok else [why]


def _check_write(o, context, permissions, contract) -> List[str]:
    ok, why = permissions.can_write(o["path"], o["mode"])
    return [] if ok else [why]


def _check_run(o, context, permissions, contract) -> List[str]:
    recorded = (context.get("gate") or {}).get("recorded_commands", [])
    return permissions.check_argv(o["argv"], recorded)


def _check_handoff(o, context, permissions, contract) -> List[str]:
    assignment, task = context.get("assignment"), context.get("task")
    if assignment is None or task is None:
        return ["no active assignment to hand off"]
    kind = assignment["kind"]
    errors = []
    if o["type"] not in contract.spec["handoff_types"].get(kind, []):
        errors.append(f"{context['role']} may not send {o['type']} for a {kind}")
    id_key, other_key = ("assignment_id", "verification_id") if kind == "assignment" else ("verification_id", "assignment_id")
    if o.get(id_key) != assignment["id"]:
        errors.append(f"{id_key} must be {assignment['id']}")
    if other_key in o:
        errors.append(f"{other_key} does not belong in this hand-off")
    if o["type"] in ("work_submitted", "verified"):
        for key in ("summary", "acceptance_criteria"):
            if key not in o:
                errors.append(f"{o['type']} needs {key}")
        if "reason" in o:
            errors.append(f"{o['type']} has no reason field")
        expected = sorted(ac["id"] for ac in task["acceptance_criteria"])
        given = sorted(r["id"] for r in o.get("acceptance_criteria", []))
        if "acceptance_criteria" in o and given != expected:
            errors.append(f"results must cover exactly {expected}, got {given}")
    else:
        if "reason" not in o:
            errors.append(f"{o['type']} needs a reason")
        if "summary" in o or "acceptance_criteria" in o:
            errors.append(f"{o['type']} has no summary or acceptance results")
    if o["type"] == "defect" and not o["evidence"]:
        errors.append("a defect needs execution evidence")
    if context["role"] == "builder" and o["type"] == "work_submitted" and "exploration_notes" not in o:
        errors.append("builder hand-offs need exploration_notes (W§2-S6)")
    return errors


def _check_rubric(o, context, permissions, contract) -> List[str]:
    gate = context.get("gate")
    if gate is None:
        return ["no gate under review"]
    errors = []
    if o["gate"] != gate["id"]:
        errors.append(f"answers are for {o['gate']}, but the review is for {gate['id']}")
    expected = sorted(item["id"] for item in gate["rubric"])
    given = [answer["id"] for answer in o["answers"]]
    if sorted(given) != expected:
        errors.append(f"answer every rubric item exactly once: expected {expected}, got {sorted(given)}")
    for answer in o["answers"]:
        if answer["answer"] == "yes":
            if not answer["citations"]:
                errors.append(f"{answer['id']}: 'yes' needs at least one citation")
        elif not answer["reason"].strip():
            errors.append(f"{answer['id']}: a non-yes answer needs a reason")
        if len(answer["reason"].split()) > 50:
            errors.append(f"{answer['id']}: reason exceeds 50 words")
        for citation in answer["citations"]:
            ok, why = permissions.can_read(citation["path"])
            if not ok:
                errors.append(f"{answer['id']}: {why}")
    all_yes = all(answer["answer"] == "yes" for answer in o["answers"])
    if (o["verdict"] == "PASS") != all_yes:
        errors.append("verdict must be PASS exactly when every answer is yes")
    return errors


def _check_plan(o, context, permissions, contract) -> List[str]:
    errors = []
    ids = [task["id"] for task in o["tasks"]]
    if len(ids) != len(set(ids)):
        errors.append("task ids must be unique")
    for task in o["tasks"]:
        if task["owner"] == "builder" and task.get("verifier") != "tester":
            errors.append(f"{task['id']}: builder tasks are verified by the tester")
        if task.get("verifier") == task["owner"]:
            errors.append(f"{task['id']}: owner cannot verify its own work")
        if task["owner"] in ("builder", "tester") and not task.get("write_paths"):
            errors.append(f"{task['id']}: {task['owner']} tasks must declare write_paths")
        for path in task.get("write_paths", []):
            if _normalise(path) is None or _matches(_normalise(path), PROTECTED_WRITE):
                errors.append(f"{task['id']}: write path {path!r} is invalid or protected")
    return errors


def _no_checks(o, context, permissions, contract) -> List[str]:
    return []


_SEMANTIC = {
    "read": _check_read,
    "write": _check_write,
    "run": _check_run,
    "handoff": _check_handoff,
    "rubric_answers": _check_rubric,
    "plan": _check_plan,
    "decision": _no_checks,
    "escalate": _no_checks,
}


# ---------------------------------------------------------------------------
# Conversion for the orchestrator
# ---------------------------------------------------------------------------


def to_orchestrator_handoff(output: Mapping[str, Any], *, context: Mapping[str, Any], handoff_id: str) -> Dict[str, Any]:
    """Turn a VALIDATED handoff action into the orchestrator's hand-off format.

    The orchestrator fills handoff_id and task_id (W§5.2); the model never does.
    """
    if output.get("action") != "handoff":
        raise RoleContractError("only handoff actions convert to orchestrator hand-offs")
    handoff = {key: value for key, value in output.items() if key != "action"}
    handoff.update({"handoff_id": handoff_id, "task_id": context["task"]["id"]})
    return handoff


def to_rubric_answers(output: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """Turn a VALIDATED rubric_answers action into the orchestrator's evaluate_gate input."""
    if output.get("action") != "rubric_answers":
        raise RoleContractError("not a rubric_answers action")
    return [dict(answer) for answer in output["answers"]]
