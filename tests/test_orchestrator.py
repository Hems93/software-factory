"""Tests for the deterministic Orchestrator (factory/orchestrator.py)."""

from __future__ import annotations

import itertools
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import orchestrator as orch_module
from factory.ledger import LedgerIntegrityError, LedgerLockedError, verify_ledger
from factory.orchestrator import (
    GATE_PHASE,
    RUN_STATES,
    RUN_TRANSITIONS,
    TASK_STATES,
    TASK_TRANSITIONS,
    WORKING_PHASES,
    DuplicateExecutionError,
    Orchestrator,
    OrchestratorError,
    OrchestratorIntegrityError,
    TransitionError,
    state_digest,
)

OK = [("always passes", lambda: True)]
PRINT_OK = [sys.executable, "-c", "print('ok')"]


class Harness(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.ws = root / "run"
        self.project = root / "project"
        self.project.mkdir()
        (self.project / "brief.md").write_text("Primary users: clinic receptionists.\n")
        self._ids = itertools.count(1)

    # -- construction ------------------------------------------------------

    def new(self, **kwargs) -> Orchestrator:
        o = Orchestrator.create(self.ws, run_id="run-1", project_root=self.project, **kwargs)
        self.addCleanup(o.close)
        return o

    def reopen(self, o: Orchestrator) -> Orchestrator:
        o.close()
        again = Orchestrator.open(self.ws)
        self.addCleanup(again.close)
        return again

    # -- builders ----------------------------------------------------------

    @staticmethod
    def task(tid, owner, phase, deps=(), verifier=None, paths=None, gates=None):
        data = {
            "id": tid,
            "title": f"task {tid}",
            "owner": owner,
            "phase": phase,
            "depends_on": list(deps),
            "acceptance_criteria": [{"id": f"AC-{tid}", "text": "behaves as specified"}],
        }
        if verifier:
            data["verifier"] = verifier
        if owner in ("builder", "tester") or paths:
            data["write_paths"] = paths or [f"src/{tid}"]
        if gates:
            data["required_gates"] = list(gates)
        return data

    def hid(self) -> str:
        return f"H-{next(self._ids)}"

    def evidence_for(self, o, role, tid):
        return o.capture(role, PRINT_OK, task_id=tid)["evidence"][0]["path"]

    def submit(self, o, tid, evidence):
        t = o.task(tid)
        return o.submit_handoff(t["owner"], {
            "handoff_id": self.hid(), "type": "work_submitted", "task_id": tid,
            "assignment_id": t["assignment"]["id"], "summary": "done",
            "acceptance_criteria": [{"id": ac["id"], "status": "met", "evidence": [evidence]}
                                    for ac in t["acceptance_criteria"]],
            "evidence": [evidence],
        })

    def verify(self, o, tid, evidence):
        t = o.task(tid)
        return o.submit_handoff(t["verifier"], {
            "handoff_id": self.hid(), "type": "verified", "task_id": tid,
            "verification_id": t["verification"]["id"], "summary": "verified",
            "acceptance_criteria": [{"id": ac["id"], "status": "met", "evidence": [evidence]}
                                    for ac in t["acceptance_criteria"]],
            "evidence": [evidence],
        })

    def fail(self, o, tid, reason="tests fail"):
        t = o.task(tid)
        return o.submit_handoff(t["owner"], {
            "handoff_id": self.hid(), "type": "work_failed", "task_id": tid,
            "assignment_id": t["assignment"]["id"], "reason": reason, "evidence": [],
        })

    def start(self, o, tid):
        assignment = next(a for a in o.assign_next() if a["task_id"] == tid)
        o.start_task(tid, assignment["assignment_id"])
        return assignment

    def complete(self, o, tid):
        t = o.task(tid)
        if t["status"] == "ASSIGNED":
            o.start_task(tid, t["assignment"]["id"])
        elif t["status"] != "IN_PROGRESS":
            self.start(o, tid)
        self.assertTrue(self.submit(o, tid, self.evidence_for(o, t["owner"], tid))["accepted"])
        if t["verifier"]:
            self.assertTrue(self.verify(o, tid, self.evidence_for(o, t["verifier"], tid))["accepted"])
        self.assertEqual(o.task(tid)["status"], "COMPLETED")

    def pass_and_advance(self, o):
        for gate, phase in GATE_PHASE.items():
            if phase == o.run_state:
                self.assertEqual(o.evaluate_gate(gate, checks=OK)["verdict"], "PASS")
        result = o.advance()
        self.assertTrue(result["advanced"], result)

    def to_phase(self, o, target):
        while o.run_state != target:
            for tid, t in sorted(o.snapshot()["tasks"].items()):
                if t["phase"] == o.run_state and t["status"] != "COMPLETED":
                    self.complete(o, tid)
            self.pass_and_advance(o)

    def ledger_ok(self, o):
        result = verify_ledger(o.ledger_path, run_id=o.run_id, evidence_root=o.evidence_root)
        self.assertTrue(result.ok, result.errors)
        return result


# ---------------------------------------------------------------------------
# State machines: valid and invalid transitions
# ---------------------------------------------------------------------------


class TransitionTableTests(unittest.TestCase):
    def test_tables_cover_exactly_the_required_states(self):
        self.assertEqual(set(RUN_TRANSITIONS), set(RUN_STATES))
        self.assertEqual(set(TASK_TRANSITIONS), set(TASK_STATES))
        self.assertEqual(RUN_STATES, ("RECEIVED", "ANALYSING", "PLANNING", "TEST_PLANNING", "BUILDING",
                                      "VERIFYING", "REVIEWING", "READY_TO_DELIVER", "RECOVERING",
                                      "DELIVERED", "BLOCKED"))
        self.assertEqual(TASK_STATES, ("PENDING", "READY", "ASSIGNED", "IN_PROGRESS",
                                       "COMPLETED", "FAILED", "BLOCKED"))

    def test_terminal_states_have_no_exits_and_delivery_needs_ready_to_deliver(self):
        self.assertEqual(RUN_TRANSITIONS["DELIVERED"], frozenset())
        self.assertEqual(RUN_TRANSITIONS["BLOCKED"], frozenset())
        into_delivered = [s for s, targets in RUN_TRANSITIONS.items() if "DELIVERED" in targets]
        self.assertEqual(into_delivered, ["READY_TO_DELIVER"])

    def test_no_phase_can_be_skipped(self):
        for index, phase in enumerate(WORKING_PHASES[:-1]):
            forward = RUN_TRANSITIONS[phase] - {"RECOVERING", "BLOCKED"}
            self.assertEqual(forward, {WORKING_PHASES[index + 1]})


class RunTransitionTests(Harness):
    def test_full_valid_path_to_delivery(self):
        o = self.new()
        o.add_tasks([self.task("T-1", "manager", "ANALYSING"),
                     self.task("T-2", "builder", "BUILDING", verifier="tester"),
                     self.task("T-3", "tester", "VERIFYING", deps=["T-2"])])
        self.to_phase(o, "READY_TO_DELIVER")
        self.assertEqual(o.evaluate_gate("G7", checks=OK)["verdict"], "PASS")
        result = o.deliver()
        self.assertEqual(o.run_state, "DELIVERED")
        report = json.loads(result["report"].read_text())
        self.assertEqual(report["status"], "DELIVERED")
        self.assertTrue(all(t["status"] == "COMPLETED" for t in report["tasks"].values()))
        self.ledger_ok(o)

    def test_cannot_advance_without_gate_pass(self):
        o = self.new()
        result = o.advance()
        self.assertFalse(result["advanced"])
        self.assertIn("G1 is PENDING", result["unmet"])
        self.assertEqual(o.run_state, "RECEIVED")

    def test_cannot_advance_with_incomplete_phase_tasks(self):
        o = self.new()
        o.add_tasks([self.task("T-1", "manager", "ANALYSING")])
        self.pass_and_advance(o)
        for gate in ("G2", "G3"):
            with self.assertRaises(TransitionError):
                o.evaluate_gate(gate, checks=OK)  # stage exit conditions unmet
        self.assertIn("T-1 is READY", o.advance()["unmet"])

    def test_invalid_requests_are_rejected(self):
        o = self.new()
        with self.assertRaises(TransitionError):
            o.deliver()
        with self.assertRaises(TransitionError):
            o.evaluate_gate("G4", checks=OK)
        with self.assertRaises(TransitionError):
            o.complete_recovery()
        with self.assertRaises(TransitionError):
            o._set_run(o.snapshot(), "BUILDING")  # skipping phases is not in the table

    def test_terminal_run_rejects_every_change(self):
        o = self.new()
        o.block("operator stop")
        for call in (lambda: o.add_tasks([self.task("T-1", "manager", "ANALYSING")]),
                     lambda: o.evaluate_gate("G1", checks=OK),
                     lambda: o.advance() and o.assign_next(),
                     lambda: o.block("again")):
            with self.assertRaises(TransitionError):
                call()
        self.assertFalse(o.advance()["advanced"])

    def test_invalid_task_transition_is_rejected(self):
        o = self.new()
        o.add_tasks([self.task("T-1", "manager", "ANALYSING")])
        with self.assertRaises(DuplicateExecutionError):
            o.start_task("T-1", "A-00001")  # PENDING cannot start
        s = o.snapshot()
        with self.assertRaises(TransitionError):
            o._set_task(s["tasks"]["T-1"], "COMPLETED", "skip")


# ---------------------------------------------------------------------------
# Tasks and dependencies
# ---------------------------------------------------------------------------


class DependencyTests(Harness):
    def test_dependent_task_waits_for_dependency(self):
        o = self.new()
        o.add_tasks([self.task("T-1", "manager", "ANALYSING"),
                     self.task("T-2", "manager", "ANALYSING", deps=["T-1"])])
        self.pass_and_advance(o)
        self.assertEqual([a["task_id"] for a in o.assign_next()], ["T-1"])
        self.assertEqual(o.task("T-2")["status"], "PENDING")
        self.complete(o, "T-1")
        self.assertEqual(o.task("T-2")["status"], "READY")

    def test_tasks_wait_for_their_phase_and_required_gates(self):
        o = self.new()
        o.add_tasks([self.task("T-1", "manager", "ANALYSING", gates=["G2"]),
                     self.task("T-2", "builder", "BUILDING", verifier="tester")])
        self.pass_and_advance(o)
        self.assertEqual(o.task("T-1")["status"], "PENDING")  # in phase, but G2 not passed
        self.assertEqual(o.assign_next(), [])
        self.assertEqual(o.task("T-2")["status"], "PENDING")  # BUILDING not reached

    def test_owner_role_receives_the_assignment(self):
        o = self.new()
        o.add_tasks([self.task("T-1", "manager", "ANALYSING")])
        self.pass_and_advance(o)
        self.assertEqual(o.assign_next(), [{"task_id": "T-1", "role": "manager", "assignment_id": "A-00001"}])

    def test_invalid_plans_are_rejected(self):
        o = self.new()
        bad_plans = [
            [self.task("T-1", "manager", "ANALYSING", deps=["T-9"])],  # unknown dependency
            [self.task("T-1", "manager", "ANALYSING", deps=["T-2"]),
             self.task("T-2", "manager", "ANALYSING", deps=["T-1"])],  # cycle
            [self.task("T-1", "manager", "BUILDING"),
             self.task("T-2", "manager", "ANALYSING", deps=["T-1"])],  # depends on later phase
            [self.task("T-1", "builder", "BUILDING")],  # builder without independent verifier
            [self.task("T-1", "builder", "BUILDING", verifier="builder")],
            [dict(self.task("T-1", "manager", "ANALYSING"), acceptance_criteria=[])],
            [dict(self.task("T-1", "manager", "ANALYSING"), owner="intern")],
            [dict(self.task("T-1", "manager", "ANALYSING"), id="task-one")],
            [dict(self.task("T-1", "manager", "ANALYSING"), surprise=True)],
        ]
        for plan in bad_plans:
            with self.subTest(plan=plan), self.assertRaises(OrchestratorError):
                o.add_tasks(plan)
        with self.assertRaises(OrchestratorError):
            o.add_tasks([self.task("T-1", "manager", "ANALYSING")], actor="builder")
        self.assertEqual(o.snapshot()["tasks"], {})

    def test_overlapping_write_paths_are_not_assigned_together(self):
        o = self.new()
        o.add_tasks([self.task("T-1", "builder", "BUILDING", verifier="tester", paths=["src/app"]),
                     self.task("T-2", "builder", "BUILDING", verifier="tester", paths=["src/app/ui"]),
                     self.task("T-3", "builder", "BUILDING", verifier="tester", paths=["docs"])])
        self.to_phase(o, "BUILDING")
        self.assertEqual([a["task_id"] for a in o.assign_next()], ["T-1", "T-3"])
        self.complete(o, "T-1")
        self.assertEqual([a["task_id"] for a in o.assign_next()], ["T-2"])


# ---------------------------------------------------------------------------
# Quality gates
# ---------------------------------------------------------------------------


class GateTests(Harness):
    def test_failed_gate_enters_recovery_and_blocks_progress(self):
        o = self.new()
        result = o.evaluate_gate("G1", checks=[("baseline stored", lambda: (False, "no baseline"))])
        self.assertEqual(result["verdict"], "FAIL")
        self.assertEqual(o.run_state, "RECOVERING")
        self.assertFalse(o.advance()["advanced"])
        self.assertEqual(o.assign_next(), [])
        self.assertEqual(o.complete_recovery(), "RECEIVED")
        self.assertEqual(o.snapshot()["gates"]["G1"]["status"], "STALE")
        self.assertFalse(o.advance()["advanced"])  # must be re-evaluated

    def test_gate_cannot_pass_with_nothing_evaluated(self):
        o = self.new()
        self.assertEqual(o.evaluate_gate("G1")["verdict"], "FAIL")

    def test_crashing_check_fails_the_gate(self):
        o = self.new()
        result = o.evaluate_gate("G1", checks=[("boom", lambda: 1 / 0)])
        self.assertEqual(result["verdict"], "FAIL")

    def test_truthy_but_not_true_check_fails(self):
        o = self.new()
        self.assertEqual(o.evaluate_gate("G1", checks=[("sloppy", lambda: "yes")])["verdict"], "FAIL")

    def test_rubric_requires_verified_citations(self):
        o = self.new(rubrics={"G1": ["RB-G1-1"]}, limits={"max_gate_failures": 10})
        cases = [
            ([], "missing"),
            ([{"id": "RB-G1-1", "answer": "no", "citations": []}], "answered"),
            ([{"id": "RB-G1-1", "answer": "yes", "citations": []}], "unverified"),
            ([{"id": "RB-G1-1", "answer": "yes", "citations": [{"path": "brief.md", "quote": "invented"}]}],
             "quote not found"),
            ([{"id": "RB-G1-1", "answer": "yes", "citations": [{"path": "../etc", "quote": "x"}]}], "outside"),
        ]
        for answers, fragment in cases:
            with self.subTest(fragment=fragment):
                result = o.evaluate_gate("G1", rubric_answers=answers)
                self.assertEqual(result["verdict"], "FAIL")
                self.assertTrue(any(fragment in r for r in result["reasons"]), result["reasons"])
                self.assertEqual(o.complete_recovery(), "RECEIVED")

    def test_rubric_pass_with_verified_citation(self):
        o = self.new(rubrics={"G1": ["RB-G1-1"]})
        answer = {"id": "RB-G1-1", "answer": "yes",
                  "citations": [{"path": "brief.md", "quote": "clinic receptionists"}]}
        self.assertEqual(o.evaluate_gate("G1", rubric_answers=[answer])["verdict"], "PASS")

    def test_third_failure_requires_decision_and_fourth_blocks(self):
        o = self.new()
        bad = [("fails", lambda: False)]
        for attempt in (1, 2):
            o.evaluate_gate("G1", checks=bad)
            o.complete_recovery()
        o.evaluate_gate("G1", checks=bad)
        with self.assertRaises(TransitionError):
            o.complete_recovery()
        o.record_decision("DR-1", summary="reduce scope")
        o.complete_recovery(decision="DR-1")
        o.evaluate_gate("G1", checks=bad)
        self.assertEqual(o.run_state, "BLOCKED")
        self.assertEqual(o.snapshot()["outcome"]["status"], "BLOCKED")

    def test_decision_recorded_before_failure_does_not_count(self):
        o = self.new(limits={"max_gate_failures": 1})
        o.record_decision("DR-1", summary="earlier decision")
        o.evaluate_gate("G1", checks=[("fails", lambda: False)])
        with self.assertRaises(TransitionError):
            o.complete_recovery(decision="DR-1")

    def test_delivery_refused_when_final_gate_fails(self):
        o = self.new()
        self.to_phase(o, "READY_TO_DELIVER")
        with self.assertRaises(TransitionError):
            o.deliver()  # G7 not evaluated
        o.evaluate_gate("G7", checks=[("ledger complete", lambda: False)])
        self.assertEqual(o.run_state, "RECOVERING")
        with self.assertRaises(TransitionError):
            o.deliver()
        self.assertNotEqual(o.run_state, "DELIVERED")

    def test_recovery_to_earlier_phase_invalidates_later_gates_and_reruns_tasks(self):
        o = self.new()
        o.add_tasks([self.task("T-1", "builder", "BUILDING", verifier="tester"),
                     self.task("T-2", "tester", "VERIFYING", deps=["T-1"])])
        self.to_phase(o, "REVIEWING")
        o.evaluate_gate("G6", checks=[("SC met", lambda: False)], route_phase="BUILDING")
        self.assertEqual(o.complete_recovery(), "BUILDING")
        snap = o.snapshot()
        self.assertEqual(snap["gates"]["G6"]["status"], "STALE")
        self.assertEqual(snap["gates"]["G5"]["status"], "PASS")
        self.assertEqual(snap["tasks"]["T-1"]["status"], "COMPLETED")  # same phase: kept
        self.assertEqual(snap["tasks"]["T-2"]["status"], "PENDING")    # later phase: must re-run


# ---------------------------------------------------------------------------
# Failure detection, retries and loop prevention
# ---------------------------------------------------------------------------


class RetryTests(Harness):
    def building(self, **kwargs):
        o = self.new(**kwargs)
        o.add_tasks([self.task("T-1", "builder", "BUILDING", verifier="tester")])
        self.to_phase(o, "BUILDING")
        return o

    def test_failed_task_is_retried_until_limit_then_recovery(self):
        o = self.building()
        for attempt in (1, 2):
            self.start(o, "T-1")
            self.fail(o, "T-1")
            self.assertEqual(o.task("T-1")["status"], "READY")
            self.assertEqual(o.run_state, "BUILDING")
        self.start(o, "T-1")
        self.fail(o, "T-1")
        self.assertEqual(o.task("T-1")["status"], "BLOCKED")
        self.assertEqual(o.run_state, "RECOVERING")
        self.assertEqual(o.assign_next(), [])

    def test_defect_from_verifier_counts_as_failed_attempt(self):
        o = self.building()
        self.start(o, "T-1")
        self.submit(o, "T-1", self.evidence_for(o, "builder", "T-1"))
        evidence = self.evidence_for(o, "tester", "T-1")
        t = o.task("T-1")
        result = o.submit_handoff("tester", {"handoff_id": self.hid(), "type": "defect", "task_id": "T-1",
                                             "verification_id": t["verification"]["id"],
                                             "reason": "AC-T-1 fails", "evidence": [evidence]})
        self.assertTrue(result["accepted"])
        self.assertEqual(o.task("T-1")["status"], "READY")
        self.assertEqual(o.task("T-1")["last_failure"], "AC-T-1 fails")

    def test_task_recovery_requires_decision_then_resets_attempts(self):
        o = self.building(limits={"max_task_attempts": 1})
        self.start(o, "T-1")
        self.fail(o, "T-1")
        with self.assertRaises(TransitionError):
            o.complete_recovery()
        o.record_decision("DR-1", summary="new approach for T-1")
        self.assertEqual(o.complete_recovery(decision="DR-1"), "BUILDING")
        self.assertEqual(o.task("T-1")["status"], "READY")
        self.assertEqual(o.task("T-1")["attempts"], 0)
        self.complete(o, "T-1")

    def test_task_recovery_limit_blocks_the_run(self):
        o = self.building(limits={"max_task_attempts": 1, "max_task_recoveries": 1})
        self.start(o, "T-1")
        self.fail(o, "T-1")
        o.record_decision("DR-1", summary="new approach")
        o.complete_recovery(decision="DR-1")
        self.start(o, "T-1")
        self.fail(o, "T-1")
        self.assertEqual(o.run_state, "BLOCKED")
        self.assertIn("T-1 still failing", o.snapshot()["outcome"]["reason"])

    def test_repeated_invalid_handoffs_fail_the_attempt(self):
        o = self.building()
        self.start(o, "T-1")
        t = o.task("T-1")
        bad = {"type": "work_submitted", "task_id": "T-1", "assignment_id": t["assignment"]["id"],
               "summary": "done", "acceptance_criteria": [], "evidence": []}
        for count in (1, 2):
            self.assertFalse(o.submit_handoff("builder", dict(bad, handoff_id=self.hid()))["accepted"])
            self.assertEqual(o.task("T-1")["status"], "IN_PROGRESS")
        o.submit_handoff("builder", dict(bad, handoff_id=self.hid()))
        self.assertEqual(o.task("T-1")["status"], "READY")
        self.assertEqual(o.task("T-1")["last_failure"], "hand-off rejected too many times")

    def test_global_recovery_cap_prevents_loops(self):
        o = self.new(limits={"max_recoveries": 2, "max_gate_failures": 10})
        for _ in range(2):
            o.evaluate_gate("G1", checks=[("fails", lambda: False)])
            o.complete_recovery()
        o.evaluate_gate("G1", checks=[("fails", lambda: False)])
        self.assertEqual(o.run_state, "BLOCKED")


# ---------------------------------------------------------------------------
# Restart and state recovery
# ---------------------------------------------------------------------------


class RestartTests(Harness):
    def test_resume_restores_identical_state(self):
        o = self.new()
        o.add_tasks([self.task("T-1", "manager", "ANALYSING")])
        self.pass_and_advance(o)
        before = o.snapshot()
        again = self.reopen(o)
        self.assertEqual(again.snapshot(), before)
        self.complete(again, "T-1")
        self.ledger_ok(again)

    def test_restart_fails_interrupted_work_and_releases_unstarted_assignments(self):
        o = self.new()
        o.add_tasks([self.task("T-1", "manager", "ANALYSING"), self.task("T-2", "manager", "ANALYSING")])
        self.pass_and_advance(o)
        assignments = o.assign_next()
        o.start_task("T-1", assignments[0]["assignment_id"])
        again = self.reopen(o)
        self.assertEqual(again.task("T-1")["status"], "READY")  # interrupted -> failed -> retry
        self.assertEqual(again.task("T-1")["attempts"], 1)
        self.assertIn("interrupted", again.task("T-1")["last_failure"])
        self.assertEqual(again.task("T-2")["status"], "READY")  # never started -> released
        self.assertEqual(again.task("T-2")["attempts"], 0)

    def test_restart_reissues_pending_verification(self):
        o = self.new()
        o.add_tasks([self.task("T-1", "builder", "BUILDING", verifier="tester")])
        self.to_phase(o, "BUILDING")
        self.start(o, "T-1")
        self.submit(o, "T-1", self.evidence_for(o, "builder", "T-1"))
        old = o.task("T-1")["verification"]["id"]
        again = self.reopen(o)
        new = again.task("T-1")["verification"]["id"]
        self.assertNotEqual(old, new)
        self.assertEqual(again.task("T-1")["status"], "IN_PROGRESS")

    def test_crash_before_ledger_append_discards_pending_state(self):
        o = self.new()
        before = o.snapshot()
        with mock.patch.object(o._writer, "append", side_effect=OSError("disk gone")):
            with self.assertRaises(OSError):
                o.add_tasks([self.task("T-1", "manager", "ANALYSING")])
        (self.ws / orch_module.NEXT_FILE).write_text(json.dumps({**before, "tasks": {"T-9": {}}}))
        again = self.reopen(o)
        self.assertEqual(again.snapshot(), before)
        self.assertFalse((self.ws / orch_module.NEXT_FILE).exists())

    def test_crash_after_ledger_append_adopts_recorded_state(self):
        o = self.new()
        with mock.patch.object(orch_module, "_replace_durable", side_effect=OSError("power cut")):
            with self.assertRaises(OSError):
                o.add_tasks([self.task("T-1", "manager", "ANALYSING")])
        self.assertTrue((self.ws / orch_module.NEXT_FILE).exists())
        again = self.reopen(o)
        self.assertIn("T-1", again.snapshot()["tasks"])
        self.ledger_ok(again)

    def test_tampered_state_file_is_detected(self):
        o = self.new()
        o.close()
        state = json.loads((self.ws / orch_module.STATE_FILE).read_text())
        state["gates"]["G1"]["status"] = "PASS"
        (self.ws / orch_module.STATE_FILE).write_text(json.dumps(state))
        with self.assertRaises(OrchestratorIntegrityError):
            Orchestrator.open(self.ws)

    def test_tampered_ledger_refuses_to_resume(self):
        o = self.new()
        o.close()
        lines = (self.ws / orch_module.LEDGER_FILE).read_text().splitlines()
        event = json.loads(lines[0])
        event["payload"]["challenge_files"] = ["forged"]
        (self.ws / orch_module.LEDGER_FILE).write_text(json.dumps(event) + "\n")
        with self.assertRaises(LedgerIntegrityError):
            Orchestrator.open(self.ws)

    def test_create_never_overwrites_an_existing_run(self):
        o = self.new()
        ledger_before = o.ledger_path.read_bytes()
        o.close()
        with self.assertRaises(OrchestratorError):
            Orchestrator.create(self.ws, run_id="run-2", project_root=self.project)
        self.assertEqual((self.ws / orch_module.LEDGER_FILE).read_bytes(), ledger_before)

    def test_limits_are_enforced_again_on_resume(self):
        o = self.new(limits={"max_gate_failures": 1})
        snap = o.snapshot()
        o.close()
        # A state where the gate limit is exceeded but the run is not yet blocked
        # (e.g. crash between the gate event and the block event).
        snap["gates"]["G1"].update(status="FAIL", failures=2)
        with Orchestrator.open(self.ws) as reopened:
            reopened._commit(snap, "gate", "orchestrator", {"gate": "G1", "verdict": "FAIL", "simulated": True})
        again = Orchestrator.open(self.ws)
        self.addCleanup(again.close)
        self.assertEqual(again.run_state, "BLOCKED")


# ---------------------------------------------------------------------------
# Duplicate execution prevention and hand-off validation
# ---------------------------------------------------------------------------


class DuplicateAndHandoffTests(Harness):
    def setUp(self):
        super().setUp()
        self.o = self.new()
        self.o.add_tasks([self.task("T-1", "builder", "BUILDING", verifier="tester")])
        self.to_phase(self.o, "BUILDING")

    def test_task_is_assigned_and_started_only_once(self):
        a = self.o.assign_next()
        self.assertEqual(len(a), 1)
        self.assertEqual(self.o.assign_next(), [])
        self.o.start_task("T-1", a[0]["assignment_id"])
        with self.assertRaises(DuplicateExecutionError):
            self.o.start_task("T-1", a[0]["assignment_id"])
        self.assertEqual(self.o.task("T-1")["attempts"], 1)

    def test_duplicate_handoff_id_is_rejected(self):
        self.start(self.o, "T-1")
        evidence = self.evidence_for(self.o, "builder", "T-1")
        t = self.o.task("T-1")
        handoff = {"handoff_id": "H-dup", "type": "work_submitted", "task_id": "T-1",
                   "assignment_id": t["assignment"]["id"], "summary": "done",
                   "acceptance_criteria": [{"id": "AC-T-1", "status": "met", "evidence": [evidence]}],
                   "evidence": [evidence]}
        self.assertTrue(self.o.submit_handoff("builder", handoff)["accepted"])
        again = self.o.submit_handoff("builder", handoff)
        self.assertFalse(again["accepted"])
        self.assertIn("duplicate handoff_id H-dup", again["errors"])

    def test_stale_assignment_and_completed_task_handoffs_are_rejected(self):
        first = self.start(self.o, "T-1")
        self.fail(self.o, "T-1")
        self.start(self.o, "T-1")
        evidence = self.evidence_for(self.o, "builder", "T-1")
        stale = {"handoff_id": self.hid(), "type": "work_submitted", "task_id": "T-1",
                 "assignment_id": first["assignment_id"], "summary": "late result",
                 "acceptance_criteria": [{"id": "AC-T-1", "status": "met", "evidence": [evidence]}],
                 "evidence": [evidence]}
        result = self.o.submit_handoff("builder", stale)
        self.assertFalse(result["accepted"])
        self.assertEqual(self.o.task("T-1")["handoff_rejections"], 0)  # stale: not counted
        self.complete(self.o, "T-1")
        late = self.o.submit_handoff("builder", dict(stale, handoff_id=self.hid()))
        self.assertFalse(late["accepted"])
        self.assertEqual(self.o.task("T-1")["status"], "COMPLETED")

    def test_second_orchestrator_on_the_same_run_is_locked_out(self):
        with self.assertRaises(LedgerLockedError):
            Orchestrator.open(self.ws)

    def test_owner_cannot_verify_own_work(self):
        self.start(self.o, "T-1")
        evidence = self.evidence_for(self.o, "builder", "T-1")
        self.submit(self.o, "T-1", evidence)
        t = self.o.task("T-1")
        result = self.o.submit_handoff("builder", {
            "handoff_id": self.hid(), "type": "verified", "task_id": "T-1",
            "verification_id": t["verification"]["id"], "summary": "I checked it myself",
            "acceptance_criteria": [{"id": "AC-T-1", "status": "met", "evidence": [evidence]}],
            "evidence": [evidence]})
        self.assertFalse(result["accepted"])
        self.assertEqual(self.o.task("T-1")["status"], "IN_PROGRESS")

    def test_verifier_must_cite_its_own_execution_evidence(self):
        self.start(self.o, "T-1")
        builder_evidence = self.evidence_for(self.o, "builder", "T-1")
        self.submit(self.o, "T-1", builder_evidence)
        result = self.verify(self.o, "T-1", builder_evidence)  # tester reuses the builder's run
        self.assertFalse(result["accepted"])
        self.assertTrue(any("produced by builder" in e for e in result["errors"]))

    def test_claims_without_execution_evidence_are_rejected(self):
        self.start(self.o, "T-1")
        # 1. a path nobody executed
        result = self.submit(self.o, "T-1", "tool_calls/999999.stdout")
        self.assertFalse(result["accepted"])
        self.assertTrue(any("not orchestrator-recorded execution evidence" in e for e in result["errors"]))
        # 2. a stored hand-off (an agent's own claim) is not execution evidence either
        stored_claim = next((self.o.evidence_root / "handoffs").glob("*.json"))
        result = self.submit(self.o, "T-1", stored_claim.relative_to(self.o.evidence_root).as_posix())
        self.assertFalse(result["accepted"])
        self.assertTrue(any("not orchestrator-recorded execution evidence" in e for e in result["errors"]))

    def test_wrong_role_and_wrong_shape_are_rejected(self):
        self.start(self.o, "T-1")
        evidence = self.evidence_for(self.o, "builder", "T-1")
        t = self.o.task("T-1")
        base = {"handoff_id": self.hid(), "type": "work_submitted", "task_id": "T-1",
                "assignment_id": t["assignment"]["id"], "summary": "done",
                "acceptance_criteria": [{"id": "AC-T-1", "status": "met", "evidence": [evidence]}],
                "evidence": [evidence]}
        self.assertFalse(self.o.submit_handoff("manager", base)["accepted"])
        spoofed = dict(base, handoff_id=self.hid(), **{"from": "tester"})
        self.assertIn("'from' does not match the invoking role", self.o.submit_handoff("builder", spoofed)["errors"])
        not_met = dict(base, handoff_id=self.hid(),
                       acceptance_criteria=[{"id": "AC-T-1", "status": "not_met", "evidence": [evidence]}])
        self.assertFalse(self.o.submit_handoff("builder", not_met)["accepted"])
        with self.assertRaises(OrchestratorError):
            self.o.submit_handoff("intern", base)

    def test_roles_can_only_execute_for_their_own_active_task(self):
        with self.assertRaises(TransitionError):
            self.o.capture("builder", PRINT_OK, task_id="T-1")  # not started
        self.start(self.o, "T-1")
        with self.assertRaises(TransitionError):
            self.o.capture("tester", PRINT_OK, task_id="T-1")  # builder's turn
        with self.assertRaises(OrchestratorError):
            self.o.capture("builder", PRINT_OK)  # no task


# ---------------------------------------------------------------------------
# Ledger integration
# ---------------------------------------------------------------------------


class LedgerIntegrationTests(Harness):
    def test_every_state_change_is_ledgered_with_matching_digest(self):
        o = self.new()
        o.add_tasks([self.task("T-1", "builder", "BUILDING", verifier="tester")])
        self.to_phase(o, "BUILDING")
        self.complete(o, "T-1")
        result = self.ledger_ok(o)
        events = [json.loads(line) for line in o.ledger_path.read_text().splitlines()]
        self.assertEqual(events[0]["type"], "reveal")
        self.assertTrue(all(e["recorded_by"] == "orchestrator" for e in events))
        state_events = [e for e in events if "state_digest" in e["payload"]]
        self.assertEqual(state_events[-1]["payload"]["state_digest"], state_digest(o.snapshot()))
        self.assertEqual(o.snapshot()["ledger_seq"], state_events[-1]["seq"])
        self.assertEqual(result.last_seq, len(events))
        types = {e["type"] for e in events}
        self.assertTrue({"reveal", "state_transition", "gate", "handoff", "tool_call"} <= types)

    def test_rejected_handoffs_and_failures_are_ledgered(self):
        o = self.new()
        o.add_tasks([self.task("T-1", "manager", "ANALYSING")])
        self.pass_and_advance(o)
        self.start(o, "T-1")
        o.submit_handoff("manager", {"handoff_id": "H-x", "type": "nonsense", "task_id": "T-1"})
        self.fail(o, "T-1", reason="could not finish")
        events = [json.loads(line) for line in o.ledger_path.read_text().splitlines()]
        rejected = [e for e in events if e["type"] == "handoff_rejected"]
        self.assertEqual(rejected[0]["payload"]["errors"], ["unknown hand-off type 'nonsense'"])
        stored = o.evidence_root / rejected[0]["evidence"][0]["path"]
        self.assertEqual(json.loads(stored.read_text())["handoff"]["type"], "nonsense")
        changes = [c for e in events for c in e["payload"].get("changes", []) if c.get("task") == "T-1"]
        self.assertIn({"task": "T-1", "from": "IN_PROGRESS", "to": "FAILED", "why": "could not finish"}, changes)
        self.ledger_ok(o)

    def test_blocked_report_records_reason_and_checkpoint(self):
        o = self.new()
        result = o.block("model endpoints unavailable after retries", requires_human=True)
        report = json.loads(result["report"].read_text())
        self.assertEqual(report["status"], "BLOCKED")
        self.assertTrue(report["requires_human"])
        self.assertEqual(report["ledger_before_report"]["seq"], 1)
        self.assertEqual(result["checkpoint"].seq, 2)
        self.ledger_ok(o)
        verify = verify_ledger(o.ledger_path, checkpoint=result["checkpoint"])
        self.assertTrue(verify.ok, verify.errors)


if __name__ == "__main__":
    unittest.main()
