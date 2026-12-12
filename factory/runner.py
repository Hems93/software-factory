"""Factory run driver: from the reveal to `done`, hands off.

Deterministic code decides *what happens next* (stages, tasks, gates, retries,
commits, pushes, reporting); models only produce the content of each step
through the four roles. Everything is recorded in factory-logs/ inside the
challenge repo, which is committed and pushed with the work.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from factory.agent import AgentSession, HumanChannel
from factory.gateway import GatewayConfig, InvalidModelOutput, ModelCallFailed, ModelGateway, ModelRefused
from factory.orchestrator import GATE_PHASE, Orchestrator, OrchestratorError, TransitionError
from factory.repo import ChallengeRepo, RepoError, clone
from factory.reporter import FactoryFloorReporter, run_snapshot
from factory.roles import PathPolicy, Permissions, build_context
from factory.stack import StackRunner, tool_env

LOGS = "factory-logs"
RUBRICS = {
    "G2": [{"id": "RB-G2-1",
            "question": "Does factory-logs/PROBLEM_BRIEF.md restate the problem, name the users and their "
                        "underlying need, and list testable success criteria labelled SC-1, SC-2, ...?",
            "pass_when": "yes, quoting the users, the need and at least one SC line"}],
    "G6": [{"id": "RB-G6-1",
            "question": "Judging the source code and recorded test results (not claims), is every success "
                        "criterion in factory-logs/PROBLEM_BRIEF.md met?",
            "pass_when": "yes, quoting each criterion and the code or test output that meets it"},
           {"id": "RB-G6-2",
            "question": "Do new or changed screens use the project's existing UI component library and "
                        "conventions, without restyling its components?",
            "pass_when": "yes, quoting the imports or components used"}],
}


@dataclass
class RunSettings:
    max_turns: int = 40
    source_globs: Tuple[str, ...] = ("*",)
    test_globs: Tuple[str, ...] = ("*.test.*", "*.spec.*", "tests/*", "*/tests/*", "*/__tests__/*",
                                   "e2e/*", "*/e2e/*")
    allowed_executables: Tuple[str, ...] = ("pnpm", "npx", "node")
    issue_poll_s: float = 120.0
    max_input_chars: int = 60_000
    links: Dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_env(cls) -> "RunSettings":
        settings = cls()
        env = os.environ
        if env.get("FACTORY_MAX_TURNS"):
            settings.max_turns = int(env["FACTORY_MAX_TURNS"])
        for key, attr in (("FACTORY_SOURCE_GLOBS", "source_globs"), ("FACTORY_TEST_GLOBS", "test_globs"),
                          ("FACTORY_ALLOWED_EXECUTABLES", "allowed_executables")):
            if env.get(key):
                setattr(settings, attr, tuple(x.strip() for x in env[key].split(",") if x.strip()))
        return settings


def github_token() -> Optional[str]:
    """GITHUB_TOKEN, or the token of the logged-in GitHub CLI. Never printed or stored."""
    if os.environ.get("GITHUB_TOKEN"):
        return os.environ["GITHUB_TOKEN"]
    from factory.stack import find_executable

    gh = find_executable("gh")
    if not gh:
        return None
    env = dict(os.environ)
    local_config = Path.home() / ".local" / "gh-config"  # used when ~/.config is not writable
    if "GH_CONFIG_DIR" not in env and local_config.is_dir():
        env["GH_CONFIG_DIR"] = str(local_config)
    try:
        out = subprocess.run([gh, "auth", "token"], capture_output=True, text=True, check=False, timeout=10, env=env)
        return out.stdout.strip() or None
    except (OSError, subprocess.TimeoutExpired):
        return None


class FactoryRun:
    def __init__(self, orchestrator: Orchestrator, *, config: GatewayConfig, token: Optional[str],
                 settings: RunSettings, human: Optional[HumanChannel] = None,
                 reporter: Optional[FactoryFloorReporter] = None, gateway_kwargs: Optional[dict] = None,
                 repo_http: Optional[Callable] = None) -> None:
        self.o = orchestrator
        self.settings = settings
        self.token = token
        self.root = Path(orchestrator.snapshot()["project_root"])
        self.gateway = orchestrator.model_gateway(config, **(gateway_kwargs or {}))
        self.repo = ChallengeRepo(orchestrator, token=token, http=repo_http)
        self.stack = StackRunner(orchestrator)
        self.human = human or HumanChannel(question_dir=self.root.parent)  # app shows questions from here
        self.paths = PathPolicy(source=settings.source_globs, tests=settings.test_globs)
        self.now = "starting"
        self.reporter = reporter or FactoryFloorReporter.from_env(self._snapshot, self.root / LOGS)
        self.baseline_ref = self._git("rev-parse", "HEAD") or None
        self._last_poll = 0.0
        self.last_verify: List[Any] = []

    # -- creation -------------------------------------------------------------------

    @classmethod
    def start(cls, *, repo_url: str, problem: str, workdir: Path, config: GatewayConfig,
              token: Optional[str] = None, settings: Optional[RunSettings] = None, run_id: Optional[str] = None,
              **kwargs: Any) -> "FactoryRun":
        workdir = Path(workdir)
        workdir.mkdir(parents=True, exist_ok=True)
        problem_file = workdir / "problem-statement.md"
        if problem_file.exists():
            raise OrchestratorError(f"{workdir} already holds a run; use resume")
        problem_file.write_text(problem, encoding="utf-8")
        project = workdir / "repo"
        clone_output = clone(repo_url, project, token=token)
        orchestrator = Orchestrator.create(project / LOGS, run_id=run_id or time.strftime("run-%Y%m%d-%H%M%S"),
                                           project_root=project, challenge_files=[problem_file],
                                           rubrics={g: [i["id"] for i in items] for g, items in RUBRICS.items()})
        (project / LOGS / "PROBLEM_STATEMENT.md").write_text(problem, encoding="utf-8")
        orchestrator.record("tool_call", actor="orchestrator", payload={
            "kind": "clone", "argv": ["git", "clone", "<repo>", "repo"], "exit_code": 0,
            "output": clone_output[-2000:]})
        return cls(orchestrator, config=config, token=token, settings=settings or RunSettings(), **kwargs)

    @classmethod
    def resume(cls, workdir: Path, *, config: GatewayConfig, token: Optional[str] = None,
               settings: Optional[RunSettings] = None, **kwargs: Any) -> "FactoryRun":
        orchestrator = Orchestrator.open(Path(workdir) / "repo" / LOGS)
        return cls(orchestrator, config=config, token=token, settings=settings or RunSettings(), **kwargs)

    # -- main loop ----------------------------------------------------------------------

    def run(self, *, max_steps: int = 500) -> str:
        self.reporter.start()
        try:
            for _ in range(max_steps):
                state = self.o.run_state
                if state in ("DELIVERED", "BLOCKED"):
                    break
                self._say(f"stage {state.lower()}")
                getattr(self, f"_{state.lower()}")()
                self.reporter.notify()
            else:
                self.o.block("step limit reached without finishing")
        except (OrchestratorError, RepoError) as exc:
            if self.o.run_state not in ("DELIVERED", "BLOCKED"):
                self.o.block(f"unexpected stop: {type(exc).__name__}: {exc}")
        finally:
            self.stack.stop_services()
            self._commit_and_push("final trail")
            if self.o.run_state in ("DELIVERED", "BLOCKED"):
                self.reporter.done(self._done_message())  # compulsory, honest about the outcome
            else:
                self.reporter.heartbeat()  # interrupted: a restart resumes; never claim to be done
            self.reporter.stop()
        return self.o.run_state

    # -- stages -----------------------------------------------------------------------------

    def _received(self) -> None:
        self._say("baseline: install, database, existing tests, types, build")
        results = self.stack.verify(steps=("install", "db_up", "db_reset", "test", "typecheck", "build"))
        summary = ", ".join(f"{r.step}={'skipped' if r.skipped else 'ok' if r.ok else f'FAILED({r.exit_code})'}"
                            for r in results)
        (self.root / LOGS / "BASELINE.md").write_text(
            "# Baseline (before any change)\n\n" + summary + "\n\nCommands: "
            + json.dumps(self.stack.commands.describe(), indent=2) + "\n", encoding="utf-8")
        self._gate("G1", checks=[("problem statement recorded",
                                  lambda: (self.root / LOGS / "PROBLEM_STATEMENT.md").is_file()),
                                 ("baseline executed and recorded", lambda: bool(results))])
        self._advance()

    def _analysing(self) -> None:
        self._ensure_task("T-1", "manager", "ANALYSING", "Understand the problem from first principles", [
            ("AC-1.1", "factory-logs/PROBLEM_BRIEF.md is written: plain restatement, quoted facts, primary "
                       "and affected users with their needs, the underlying need, testable success criteria "
                       "SC-1..SC-n with how each is checked, assumptions (AR-n), unknowns, non-goals"),
            ("AC-1.2", "At least three approaches compared (including a minimal one); the chosen one is "
                       "recorded with a decision action DR-1 and summarised in the brief"),
        ])
        self._run_phase_tasks("ANALYSING")
        brief = self.root / LOGS / "PROBLEM_BRIEF.md"
        self._gate("G2", checks=[("brief exists with success criteria",
                                  lambda: brief.is_file() and "SC-" in brief.read_text("utf-8"))],
                   reviewer=True)
        self._gate("G3", checks=[("approach decision recorded", lambda: bool(self.o.snapshot()["decisions"]))])
        self._advance()

    def _planning(self) -> None:
        self._ensure_task("T-2", "manager", "PLANNING", "Plan small, verifiable tasks", [
            ("AC-2.1", "factory-logs/PLAN.md lists user journeys, API and UI changes, and interface contracts"),
            ("AC-2.2", "Builder tasks for phase BUILDING are added with the plan action: each has acceptance "
                       "criteria, write_paths, dependencies, and verifier tester"),
            ("AC-2.3", "A tester task for phase VERIFYING is added that writes real-browser end-to-end tests "
                       "for every user journey"),
        ])
        self._run_phase_tasks("PLANNING")
        self._gate("G4", checks=[("builder tasks planned with independent verification", lambda: any(
            t["phase"] == "BUILDING" and t["owner"] == "builder" and t["verifier"] == "tester"
            for t in self.o.snapshot()["tasks"].values()))])
        self._advance()

    def _test_planning(self) -> None:
        self._ensure_task("T-3", "tester", "TEST_PLANNING", "Write the test plan from the challenge", [
            ("AC-3.1", "factory-logs/TEST_PLAN.md has scenarios for every acceptance criterion and journey: "
                       "normal, edge, error and empty states, browser journeys, accessibility and responsive "
                       "checks; written from the brief and plan, not from code"),
        ], write_paths=["factory-logs/TEST_PLAN.md"])
        self._run_phase_tasks("TEST_PLANNING")
        plan = self.root / LOGS / "TEST_PLAN.md"
        self._gate("G5", checks=[("test plan written", lambda: plan.is_file() and plan.stat().st_size > 200)])
        self._advance()

    def _building(self) -> None:
        self._poll_issues(force=True)
        self._run_phase_tasks("BUILDING", after_each=lambda tid: self._commit_and_push(f"{tid} verified"))
        if self.o.run_state != "BUILDING":
            return
        if self._poll_issues(force=True):
            return  # new stories became tasks: loop again in BUILDING
        self._advance()

    def _verifying(self) -> None:
        # Official hand-in: "the README, updated". Done after building, so it describes the final feature.
        if not any(t["title"].startswith("Update README.md") for t in self.o.snapshot()["tasks"].values()):
            tid = self._next_task_id()
            self._ensure_task(tid, "builder", "VERIFYING", "Update README.md for what was built", [
                (f"AC-{tid[2:]}.1", "README.md explains the new feature(s) and any new stories: what they do, "
                                    "how to use them, and any new setup, scripts or environment variables; "
                                    "existing content is kept"),
            ], write_paths=["README.md"], verifier="tester")
        self._run_phase_tasks("VERIFYING", after_each=lambda tid: self._commit_and_push(f"{tid} verified"))
        if self.o.run_state != "VERIFYING":
            return
        self.last_verify = self.stack.verify(steps=("install", "db_up", "db_reset", "test", "typecheck", "build", "e2e"))
        self._commit_and_push("verification evidence")
        self._advance()

    def _reviewing(self) -> None:
        def suite_green() -> Tuple[bool, str]:
            failed = [r.step for r in self.last_verify if not r.ok]
            counts = [r.counts for r in self.last_verify if r.counts]
            if failed:
                return False, f"failing steps: {failed}"
            if any(c["failed"] for c in counts):
                return False, f"failing tests: {counts}"
            return bool(self.last_verify), "all verification steps passed"
        self._gate("G6", checks=[("tests, types and build pass on the final code", suite_green)],
                   reviewer=True, route="BUILDING")
        self._advance()

    def _ready_to_deliver(self) -> None:
        self._write_factory_md()
        self._commit_and_push("FACTORY.md and trail")
        fresh = self.stack.fresh_clone_check(token=self.token)
        self._gate("G7", checks=[
            ("FACTORY.md written", lambda: (self.root / "FACTORY.md").is_file()),
            ("main works from a fresh clone", lambda: bool(fresh) and all(r.ok for r in fresh)),
        ])
        if self.o.run_state == "READY_TO_DELIVER":
            self.o.deliver()

    def _recovering(self) -> None:
        recovery = self.o.snapshot()["recovery"]
        reasons = json.dumps(recovery["causes"])[:4000]
        decision = None
        if recovery["requires_decision"]:
            decision = self._ask_manager_for_decision(reasons)
            if decision is None:
                self.o.block("recovery needed a decision and none could be made")
                return
        route = self.o.complete_recovery(decision=decision)
        tid = self._next_task_id()
        self._ensure_task(tid, "manager", route, "Fix what the failed check reported", [
            (f"AC-{tid[2:]}.1", "Read the failure reasons below. Fix them: rewrite the factory documents you own, "
                                "and/or add builder tasks (verifier tester) with the plan action. Record why. "
                                "Reasons: " + reasons[:1500]),
        ])

    def _next_task_id(self) -> str:
        return f"T-{1 + max((int(t.split('-')[1]) for t in self.o.snapshot()['tasks']), default=0)}"

    # -- tasks --------------------------------------------------------------------------------

    def _ensure_task(self, tid: str, owner: str, phase: str, title: str, criteria: Sequence[Tuple[str, str]],
                     write_paths: Optional[List[str]] = None, verifier: Optional[str] = None) -> None:
        if tid in self.o.snapshot()["tasks"]:
            return
        task = {"id": tid, "title": title, "owner": owner, "phase": phase, "depends_on": [],
                "acceptance_criteria": [{"id": i, "text": t} for i, t in criteria]}
        if write_paths:
            task["write_paths"] = write_paths
        if verifier:
            task["verifier"] = verifier
        self.o.add_tasks([task], actor="manager")

    def _run_phase_tasks(self, phase: str, after_each: Optional[Callable[[str], None]] = None) -> None:
        while self.o.run_state == phase:
            tasks = self.o.snapshot()["tasks"]
            if all(t["status"] == "COMPLETED" for t in tasks.values() if t["phase"] == phase):
                return
            assignments = self.o.assign_next()
            if not assignments:
                return  # nothing eligible (blocked or waiting): the gate or recovery decides
            for assignment in assignments:
                if self.o.run_state != phase:
                    return
                self._work_on(assignment)
                if after_each and self.o.task(assignment["task_id"])["status"] == "COMPLETED":
                    after_each(assignment["task_id"])
                self._poll_issues()

    def _work_on(self, assignment: Dict[str, str]) -> None:
        tid, role = assignment["task_id"], assignment["role"]
        self.o.start_task(tid, assignment["assignment_id"])
        self._say(f"{role} working on {tid}: {self.o.task(tid)['title']}")
        outcome = self._session(role, tid, {"kind": "assignment", "id": assignment["assignment_id"]})
        task = self.o.task(tid)
        if task["status"] == "IN_PROGRESS" and task["verification"] is None:
            self.o.abandon_attempt(tid, outcome.get("error") or outcome["status"])
            return
        if task["status"] == "IN_PROGRESS" and task["verification"]:
            verifier = task["verifier"]
            self._say(f"{verifier} independently verifying {tid}")
            outcome = self._session(verifier, tid, {"kind": "verification", "id": task["verification"]["id"]})
            if self.o.task(tid)["status"] == "IN_PROGRESS":
                self.o.abandon_attempt(tid, "verification ended without a result: " +
                                       (outcome.get("error") or outcome["status"]))

    def _session(self, role: str, tid: Optional[str], assignment: Optional[Dict[str, str]],
                 gate: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        permissions = Permissions(role, self.paths, allowed_executables=self.settings.allowed_executables)
        task = self.o.task(tid) if tid else None
        task_view = {k: task[k] for k in ("id", "title", "phase", "acceptance_criteria", "depends_on",
                                          "write_paths")} if task else None
        context = build_context(role, run_id=self.o.run_id, stage=self.o.run_state if self.o.run_state != "RECOVERING"
                                else "BUILDING", permissions=permissions, task=task_view, assignment=assignment,
                                gate=gate, inputs=self._inputs(role, task), max_turns=self.settings.max_turns,
                                max_input_chars=self.settings.max_input_chars)
        session = AgentSession(self.o, self.gateway, permissions, context, task_id=tid, human=self.human,
                               baseline_ref=self.baseline_ref, on_human=self.reporter.human_intervention)
        return session.run()

    def _inputs(self, role: str, task: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
        logs = self.root / LOGS
        candidates = {
            "manager": [("challenge", "PROBLEM_STATEMENT.md"), ("intake_report", "BASELINE.md"),
                        ("problem_brief", "PROBLEM_BRIEF.md"), ("plan", "PLAN.md")],
            "builder": [("problem_brief", "PROBLEM_BRIEF.md"), ("plan_section", "PLAN.md"),
                        ("intake_report", "BASELINE.md")],
            "tester": [("challenge", "PROBLEM_STATEMENT.md"), ("problem_brief", "PROBLEM_BRIEF.md"),
                       ("plan_section", "PLAN.md"), ("test_plan", "TEST_PLAN.md")],
            "reviewer": [("challenge", "PROBLEM_STATEMENT.md"), ("problem_brief", "PROBLEM_BRIEF.md"),
                         ("plan", "PLAN.md"), ("test_plan", "TEST_PLAN.md")],
        }[role]
        inputs, budget = [], self.settings.max_input_chars - 4000
        for kind, name in candidates:
            path = logs / name
            if path.is_file():
                content = path.read_text("utf-8", errors="replace")[: budget // len(candidates)]
                inputs.append({"id": f"IN-{len(inputs) + 1}", "kind": kind, "path": f"{LOGS}/{name}",
                               "ref": "head", "content": content})
        if role == "builder":
            rules = self._ui_library_rules()
            if rules:
                inputs.append({"id": f"IN-{len(inputs) + 1}", "kind": "standards", "path": None, "ref": None,
                               "content": "UI library rules for agents (read them before writing any screen): "
                                          + ", ".join(rules)})
            if task and task.get("last_failure"):
                inputs.append({"id": f"IN-{len(inputs) + 1}", "kind": "defect_report", "path": None, "ref": None,
                               "content": task["last_failure"][:4000]})
        if role == "manager":
            listing = [{"id": tid, "title": t["title"], "owner": t["owner"], "phase": t["phase"],
                        "status": t["status"]} for tid, t in self.o.snapshot()["tasks"].items()]
            inputs.append({"id": f"IN-{len(inputs) + 1}", "kind": "handoff_summary", "path": None, "ref": None,
                           "content": "Existing tasks (new task ids must not reuse these): "
                                      + json.dumps(listing)[:6000]})
        if role == "manager" and self.o.snapshot()["recovery"]:
            inputs.append({"id": f"IN-{len(inputs) + 1}", "kind": "gate_verdict", "path": None, "ref": None,
                           "content": json.dumps(self.o.snapshot()["recovery"])[:4000]})
        if role == "reviewer":
            results = [{"step": r.step, "ok": r.ok, "exit_code": r.exit_code, "counts": r.counts}
                       for r in self.last_verify]
            inputs.append({"id": f"IN-{len(inputs) + 1}", "kind": "mechanical_results", "path": None, "ref": None,
                           "content": json.dumps(results)})
        return inputs

    def _ui_library_rules(self) -> List[str]:
        """Agent rule files shipped inside dependencies (e.g. a UI kit's agents/llms.txt).

        Bounded search: only the direct dependencies of the root and of each workspace
        package (node_modules/<pkg> and node_modules/@scope/<pkg>), never the whole tree.
        """
        found: List[str] = []
        module_dirs = [self.root / "node_modules"]
        for pattern in ("*/node_modules", "*/*/node_modules"):
            module_dirs += [d for d in self.root.glob(pattern) if "node_modules" not in d.parent.parts]
        for modules in module_dirs:
            if not modules.is_dir():
                continue
            for pattern in ("*/agents/llms*.txt", "@*/*/agents/llms*.txt"):
                for path in sorted(modules.glob(pattern)):
                    rel = path.relative_to(self.root).as_posix()
                    if rel not in found:
                        found.append(rel)
        return found[:10]

    # -- gates -----------------------------------------------------------------------------------

    def _gate(self, gate: str, *, checks: Sequence, reviewer: bool = False, route: Optional[str] = None) -> None:
        if self.o.run_state != GATE_PHASE[gate]:
            return
        if self.o.snapshot()["gates"][gate]["status"] == "PASS":
            return
        answers: List[Dict[str, Any]] = []
        if reviewer and gate in RUBRICS:
            self._say(f"reviewer checking {gate} with a fresh context")
            outcome = self._session("reviewer", None, None, gate={"id": gate, "rubric": RUBRICS[gate],
                                                                 "recorded_commands": []})
            if outcome["status"] == "rubric_answers":
                answers = outcome["action"]["answers"]
        try:
            result = self.o.evaluate_gate(gate, checks=checks, rubric_answers=answers, route_phase=route)
            self._say(f"{gate} {result['verdict']}")
        except TransitionError as exc:  # stage tasks unfinished: recovery path decides
            self.o.record("failure", actor="orchestrator", payload={"kind": "gate_not_ready", "gate": gate,
                                                                    "reason": str(exc)})
            self.o.block(f"{gate} could not be evaluated: {exc}")

    def _advance(self) -> None:
        if self.o.run_state in ("DELIVERED", "BLOCKED", "RECOVERING"):
            return
        result = self.o.advance()
        if not result["advanced"]:
            self.o.block(f"cannot leave {result['from']}: {'; '.join(result['unmet'])}")

    def _ask_manager_for_decision(self, reasons: str) -> Optional[str]:
        decisions = self.o.snapshot()["decisions"]
        decision_id = f"DR-{len(decisions) + 1}"
        permissions = Permissions("manager", self.paths)
        context = build_context("manager", run_id=self.o.run_id, stage="BUILDING", permissions=permissions,
                                inputs=[{"id": "IN-1", "kind": "gate_verdict", "path": None, "ref": None,
                                         "content": f"A check failed. Record decision {decision_id} with the "
                                                    f"decision action: how the factory will recover, or which "
                                                    f"scope to reduce. Failure: {reasons}"}],
                                max_turns=3)
        for _ in range(3):
            try:
                action = self.gateway.request_action(context, permissions)
            except (InvalidModelOutput, ModelCallFailed, ModelRefused):
                return None
            if action["action"] == "decision":
                try:
                    self.o.record_decision(action["decision_id"], summary=action["summary"])
                    return action["decision_id"]
                except OrchestratorError:
                    continue
        return None

    # -- issues, git, reporting --------------------------------------------------------------------

    def _poll_issues(self, force: bool = False) -> bool:
        # Only while building/verifying: polling marks issues as seen, so an earlier poll would drop
        # them. Issues opened before then are still unseen and are picked up when building starts.
        if self.o.run_state not in ("BUILDING", "VERIFYING"):
            return False
        if not force and time.monotonic() - self._last_poll < self.settings.issue_poll_s:
            return False
        self._last_poll = time.monotonic()
        try:
            fresh = self.repo.new_issues()
        except RepoError:
            return False
        if not fresh or self.o.run_state not in ("BUILDING", "VERIFYING"):
            return False
        for issue in fresh:
            tid = self._next_task_id()
            self._ensure_task(tid, "manager", "BUILDING", f"Plan new story #{issue['number']}", [
                (f"AC-{tid[2:]}.1", f"Builder tasks (verifier tester) that implement GitHub issue "
                                   f"#{issue['number']} '{issue['title']}' are added with the plan action; any "
                                   f"unclear point is decided on purpose and recorded. Story: "
                                   f"{issue['body'][:1500]}"),
            ])
        return True

    def _commit_and_push(self, message: str) -> None:
        try:
            if self.repo.commit_all(message):
                self.repo.push()
        except RepoError as exc:
            self.o.record("failure", actor="orchestrator", payload={"kind": "commit_or_push_failed",
                                                                    "error": str(exc)[:500]})

    def _write_factory_md(self) -> None:
        s = self.o.snapshot()
        events = [json.loads(line) for line in self.o.ledger_path.read_text("utf-8").splitlines()]
        usage = self.gateway.usage_totals()
        failures = [e["payload"] for e in events if e["type"] == "failure"][-15:]
        humans = [e["payload"] for e in events if e["type"] == "human_input"]
        tests = [e["payload"] for e in events if e["type"] == "test_run"][-3:]
        decisions = (self.root / LOGS / "DECISIONS.md")
        lines = [
            "# FACTORY.md", "",
            "## How the factory works",
            "An autonomous software factory with four roles — Manager, Builder, Tester, Reviewer — driven by a "
            "deterministic orchestrator. The orchestrator owns all state transitions, quality gates, retries, "
            "commits and pushes; models only produce each role's content through validated JSON actions. "
            "Every action, model call (with prompt and response) and test run is recorded in the hash-chained "
            "ledger in `factory-logs/ledger.jsonl`; a readable log is in `factory-logs/agent-log.txt`.", "",
            "Stages: received → analysing → planning → test_planning → building → verifying → reviewing → "
            "ready_to_deliver. Gates G1–G7 must pass; a failed gate sends the run to recovery.", "",
            "## How it tested its own work",
            "- The Tester wrote the test plan before building and verified every Builder task independently, "
            "citing only its own executed runs; the Builder could not read or change tests.",
            "- A Reviewer with a fresh, read-only context answered evidence-backed rubric questions; quotes "
            "were checked against the files.",
            "- Before delivery the factory re-ran tests, types and build, and checked that `main` works from a "
            "fresh clone.", "",
            "Latest recorded test runs:", "",
        ]
        lines += [f"- `{t.get('step')}`: exit {t.get('exit_code')}, passed {t.get('passed', '?')}, "
                  f"failed {t.get('failed', '?')}" for t in tests] or ["- none recorded"]
        lines += ["", "## Decisions it made, and why"]
        lines += [decisions.read_text("utf-8")[:6000]] if decisions.is_file() else []
        lines += [f"- {d}: see ledger" for d in sorted(s["decisions"])] or ["- none recorded"]
        lines += ["", "## Where it got stuck, and what people did"]
        lines += [f"- {f.get('kind')}: {str(f.get('reason') or f.get('error') or f.get('errors') or '')[:200]}"
                  for f in failures] or ["- no failures recorded"]
        lines += [f"- Human answered: {h.get('answer', '')[:200]}" for h in humans] or [
            "- No human interventions."]
        lines += ["", "## Cost", ""]
        lines += [f"- {model}: {u['calls']} calls, {u['input_tokens']} input / {u['output_tokens']} output tokens"
                  + (f" ({u['calls_without_usage']} calls without reported usage)" if u["calls_without_usage"] else "")
                  for model, u in usage.items()] or ["- no model calls recorded"]
        (self.root / "FACTORY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _done_message(self) -> str:
        s = self.o.snapshot()
        total = len(s["tasks"])
        done = sum(t["status"] == "COMPLETED" for t in s["tasks"].values())
        if s["state"] == "DELIVERED":
            return f"Delivered: {done}/{total} tasks verified, all gates passed"
        reason = (s.get("outcome") or {}).get("reason", "stopped")
        return f"Stopped ({s['state'].lower()}): {reason}"[:200]

    def _snapshot(self) -> Dict[str, Any]:
        return run_snapshot(self.o, now=self.now, links=self.settings.links)

    def _say(self, text: str) -> None:
        self.now = text[:200]
        print(f"[factory] {text}", flush=True)
        try:  # shown by the local dashboard (python3 -m factory dashboard)
            (self.root / LOGS / "now.txt").write_text(self.now + "\n", encoding="utf-8")
        except OSError:
            pass
        self.reporter.notify()

    def _git(self, *args: str) -> str:
        out = subprocess.run(["git", *args], cwd=self.root, capture_output=True, text=True, check=False)
        return out.stdout.strip()
