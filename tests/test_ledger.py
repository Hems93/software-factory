"""Tests for the Trust and Evidence Ledger (factory/ledger.py)."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from factory.ledger import (
    GENESIS_HASH,
    REQUIRED_FIELDS,
    UNAVAILABLE,
    Checkpoint,
    LedgerError,
    LedgerIntegrityError,
    LedgerLockedError,
    LedgerWriter,
    OrchestratorAuthority,
    UnauthorizedLedgerAccess,
    compute_event_hash,
    canonical_json,
    issue_orchestrator_authority,
    verify_ledger,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
RUN = "run-test"


class LedgerTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ledger = self.root / "ledger.jsonl"
        self.evidence = self.root / "evidence"

    def writer(self, run_id: str = RUN) -> LedgerWriter:
        w = LedgerWriter(
            self.ledger,
            run_id=run_id,
            evidence_root=self.evidence,
            authority=issue_orchestrator_authority(),
        )
        self.addCleanup(w.close)
        return w

    def populate(self, count: int = 4) -> list:
        with self.writer() as w:
            return [
                w.append("state_transition", actor="manager", task_id=f"T-{i}", payload={"to": f"S{i}"})
                for i in range(1, count + 1)
            ]

    def read_events(self) -> list:
        return [json.loads(line) for line in self.ledger.read_text("utf-8").splitlines()]

    def write_events(self, events: list) -> None:
        self.ledger.write_bytes(b"".join(canonical_json(e) + b"\n" for e in events))

    def verify(self, **kwargs):
        kwargs.setdefault("evidence_root", self.evidence)
        return verify_ledger(self.ledger, **kwargs)

    def assertDetected(self, result, fragment: str) -> None:
        self.assertFalse(result.ok, "verification unexpectedly passed")
        self.assertTrue(
            any(fragment in error for error in result.errors),
            f"expected an error containing {fragment!r}, got {result.errors}",
        )


def rechain(events: list) -> list:
    """Recompute prev_hash/hash for every event, as an attacker rewriting the file would."""
    prev = GENESIS_HASH
    out = []
    for event in events:
        event = dict(event, prev_hash=prev)
        event["hash"] = compute_event_hash(event)
        prev = event["hash"]
        out.append(event)
    return out


# ---------------------------------------------------------------------------
# Valid events
# ---------------------------------------------------------------------------


class ValidLedgerTests(LedgerTestCase):
    def test_events_have_required_fields_and_are_chained(self):
        events = self.populate(3)
        prev = GENESIS_HASH
        for expected_seq, event in enumerate(events, start=1):
            self.assertEqual(set(event), set(REQUIRED_FIELDS))
            self.assertEqual(event["seq"], expected_seq)
            self.assertEqual(event["prev_hash"], prev)
            self.assertEqual(event["hash"], compute_event_hash(event))
            self.assertEqual(event["hash"], hashlib.sha256(canonical_json(
                {k: v for k, v in event.items() if k != "hash"})).hexdigest())
            self.assertEqual(event["recorded_by"], "orchestrator")
            self.assertEqual(event["run_id"], RUN)
            self.assertTrue(event["ts"].endswith("Z"))
            prev = event["hash"]
        self.assertEqual(self.read_events(), events)

    def test_valid_ledger_verifies(self):
        events = self.populate(5)
        result = self.verify(run_id=RUN)
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(result.events_checked, 5)
        self.assertEqual(result.last_seq, 5)
        self.assertEqual(result.head_hash, events[-1]["hash"])

    def test_empty_ledger_verifies(self):
        self.ledger.touch()
        self.assertTrue(self.verify().ok)

    def test_reopen_resumes_chain_and_preserves_existing_bytes(self):
        self.populate(3)
        before = self.ledger.read_bytes()
        with self.writer() as w:
            self.assertEqual(w.last_seq, 3)
            event = w.append("decision", actor="manager", payload={"dr": "DR-1"})
        self.assertEqual(event["seq"], 4)
        self.assertTrue(self.ledger.read_bytes().startswith(before), "existing evidence changed")
        self.assertTrue(self.verify(run_id=RUN).ok)

    def test_checkpoint_matches_after_growth(self):
        self.populate(2)
        with self.writer() as w:
            cp = w.checkpoint()
            w.append("budget", actor="orchestrator", payload={"used": 1})
        result = self.verify(checkpoint=cp)
        self.assertTrue(result.ok, result.errors)


# ---------------------------------------------------------------------------
# Tampering
# ---------------------------------------------------------------------------


class TamperingTests(LedgerTestCase):
    def test_altered_payload_is_detected(self):
        self.populate(4)
        events = self.read_events()
        events[1]["payload"]["to"] = "FORGED"
        self.write_events(events)
        self.assertDetected(self.verify(), "line 2: hash mismatch")

    def test_altered_event_with_recomputed_hash_breaks_next_link(self):
        self.populate(4)
        events = self.read_events()
        events[1]["actor"] = "reviewer"
        events[1]["hash"] = compute_event_hash(events[1])
        self.write_events(events)
        self.assertDetected(self.verify(), "line 3: broken hash link")

    def test_altered_evidence_file_is_detected(self):
        with self.writer() as w:
            w.capture_command([sys.executable, "-c", "print('42 passed')"], actor="tester")
        stdout = next(self.evidence.glob("tool_calls/*.stdout"))
        stdout.write_text("99 passed\n")
        self.assertDetected(self.verify(), "evidence file altered")

    def test_deleted_evidence_file_is_detected(self):
        with self.writer() as w:
            w.capture_command([sys.executable, "-c", "print('x')"], actor="tester")
        next(self.evidence.glob("tool_calls/*.stderr")).unlink()
        self.assertDetected(self.verify(), "evidence file missing")

    def test_reordered_events_are_detected(self):
        self.populate(4)
        events = self.read_events()
        events[1], events[2] = events[2], events[1]
        self.write_events(events)
        result = self.verify()
        self.assertDetected(result, "invalid sequence number")
        self.assertDetected(result, "broken hash link")

    def test_inserted_forged_event_is_detected(self):
        self.populate(3)
        events = self.read_events()
        forged = dict(events[1], event_id="forged", payload={"to": "FAKE"})
        forged["hash"] = compute_event_hash(forged)
        events.insert(2, forged)
        self.write_events(events)
        self.assertFalse(self.verify().ok)


# ---------------------------------------------------------------------------
# Missing events
# ---------------------------------------------------------------------------


class MissingEventTests(LedgerTestCase):
    def test_deleted_middle_event_is_detected(self):
        self.populate(5)
        events = self.read_events()
        del events[2]
        self.write_events(events)
        result = self.verify()
        self.assertDetected(result, "line 3: invalid sequence number 4, expected 3")
        self.assertDetected(result, "line 3: broken hash link")

    def test_deleted_first_event_is_detected(self):
        self.populate(3)
        self.write_events(self.read_events()[1:])
        self.assertDetected(self.verify(), "line 1: invalid sequence number 2, expected 1")

    def test_truncated_tail_is_only_detectable_with_checkpoint(self):
        self.populate(3)
        with self.writer() as w:
            cp = w.checkpoint()
        self.write_events(self.read_events()[:2])
        # Documented limitation: without an external checkpoint, a clean tail
        # truncation is indistinguishable from a shorter ledger.
        self.assertTrue(self.verify().ok)
        self.assertDetected(self.verify(checkpoint=cp), "events missing (truncated)")

    def test_incomplete_final_line_is_detected(self):
        self.populate(2)
        data = self.ledger.read_bytes()
        self.ledger.write_bytes(data + b'{"schema":1,"seq":3')
        self.assertDetected(self.verify(), "line 3: incomplete final line")

    def test_missing_field_is_detected(self):
        self.populate(2)
        events = self.read_events()
        del events[0]["task_id"]
        self.write_events(rechain(events))
        self.assertDetected(self.verify(), "line 1: missing field(s): task_id")


# ---------------------------------------------------------------------------
# Invalid hash chains and sequence numbers
# ---------------------------------------------------------------------------


class InvalidChainTests(LedgerTestCase):
    def test_wrong_genesis_prev_hash_is_detected(self):
        self.populate(2)
        events = self.read_events()
        events[0]["prev_hash"] = "f" * 64
        events[0]["hash"] = compute_event_hash(events[0])
        self.write_events(events)
        result = self.verify()
        self.assertDetected(result, "line 1: broken hash link")
        self.assertDetected(result, "line 2: broken hash link")

    def test_invalid_sequence_with_otherwise_consistent_chain(self):
        self.populate(3)
        events = self.read_events()
        events[2]["seq"] = 7
        self.write_events(rechain(events))
        self.assertDetected(self.verify(), "line 3: invalid sequence number 7, expected 3")

    def test_duplicate_sequence_is_detected(self):
        self.populate(3)
        events = self.read_events()
        events[2]["seq"] = 2
        self.write_events(rechain(events))
        self.assertDetected(self.verify(), "line 3: invalid sequence number 2, expected 3")

    def test_full_rewrite_passes_structure_but_fails_checkpoint(self):
        self.populate(3)
        with self.writer() as w:
            cp = w.checkpoint()
        events = self.read_events()
        events[1]["payload"]["to"] = "REWRITTEN"
        self.write_events(rechain(events))
        # Documented limitation: a consistent rewrite passes structural checks...
        self.assertTrue(self.verify().ok)
        # ...and is caught only by comparison with an external checkpoint.
        self.assertDetected(self.verify(checkpoint=cp), "history was rewritten")

    def test_run_id_mismatch_is_detected(self):
        self.populate(2)
        events = self.read_events()
        events[1]["run_id"] = "run-other"
        self.write_events(rechain(events))
        self.assertDetected(self.verify(), "does not match ledger run")
        self.assertDetected(self.verify(run_id="run-x"), "line 1: run_id 'run-test' does not match")

    def test_not_recorded_by_orchestrator_is_detected(self):
        self.populate(1)
        events = self.read_events()
        events[0]["recorded_by"] = "builder"
        self.write_events(rechain(events))
        self.assertDetected(self.verify(), "recorded_by must be 'orchestrator'")

    def test_garbage_line_is_detected(self):
        self.populate(2)
        self.ledger.write_bytes(self.ledger.read_bytes() + b"not json\n")
        self.assertDetected(self.verify(), "line 3: not valid JSON")


# ---------------------------------------------------------------------------
# Writer safety: authority, append-only, locking, input validation
# ---------------------------------------------------------------------------


class WriterSafetyTests(LedgerTestCase):
    def test_writer_requires_orchestrator_authority(self):
        with self.assertRaises(UnauthorizedLedgerAccess):
            LedgerWriter(self.ledger, run_id=RUN, evidence_root=self.evidence, authority=None)  # type: ignore[arg-type]
        with self.assertRaises(UnauthorizedLedgerAccess):
            OrchestratorAuthority(object())

    def test_refuses_corrupted_ledger_and_leaves_it_untouched(self):
        self.populate(3)
        events = self.read_events()
        events[0]["payload"]["to"] = "FORGED"
        self.write_events(events)
        before = self.ledger.read_bytes()
        with self.assertRaises(LedgerIntegrityError):
            self.writer()
        self.assertEqual(self.ledger.read_bytes(), before, "writer modified a corrupted ledger")

    def test_refuses_ledger_of_another_run(self):
        self.populate(1)
        with self.assertRaises(LedgerIntegrityError):
            self.writer(run_id="run-other")

    def test_second_writer_is_locked_out(self):
        first = self.writer()
        with self.assertRaises(LedgerLockedError):
            self.writer()
        first.close()
        self.writer().append("budget", actor="orchestrator")

    def test_closed_writer_cannot_append(self):
        w = self.writer()
        w.close()
        with self.assertRaises(LedgerError):
            w.append("budget", actor="orchestrator")

    def test_rejects_unknown_type_actor_and_bad_payload(self):
        w = self.writer()
        with self.assertRaises(LedgerError):
            w.append("made_up", actor="manager")
        with self.assertRaises(LedgerError):
            w.append("decision", actor="intern")
        with self.assertRaises(LedgerError):
            w.append("decision", actor="manager", payload={"x": float("nan")})
        self.assertEqual(w.last_seq, 0)
        self.assertEqual(self.ledger.read_bytes(), b"")

    def test_evidence_must_exist_inside_evidence_root(self):
        w = self.writer()
        outside = self.root / "outside.txt"
        outside.write_text("claim")
        with self.assertRaises(LedgerError):
            w.append("test_run", actor="tester", evidence=[outside])
        with self.assertRaises(LedgerError):
            w.append("test_run", actor="tester", evidence=["../outside.txt"])
        with self.assertRaises(LedgerError):
            w.append("test_run", actor="tester", evidence=["missing.txt"])

    def test_writer_hashes_evidence_itself(self):
        report = self.evidence / "report.xml"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_bytes(b"<testsuite tests='1'/>")
        event = self.writer().append("test_run", actor="tester", evidence=[report])
        self.assertEqual(
            event["evidence"],
            [{"path": "report.xml", "sha256": hashlib.sha256(b"<testsuite tests='1'/>").hexdigest(), "bytes": 22}],
        )


# ---------------------------------------------------------------------------
# Execution evidence
# ---------------------------------------------------------------------------


class ExecutionEvidenceTests(LedgerTestCase):
    def test_capture_records_actual_output_and_exit_code(self):
        code = "import sys; print('hello'); print('oops', file=sys.stderr); sys.exit(3)"
        event = self.writer().capture_command([sys.executable, "-c", code], actor="builder", task_id="T-1")
        self.assertEqual(event["type"], "tool_call")
        self.assertEqual(event["payload"]["exit_code"], 3)
        self.assertIsNone(event["payload"]["error"])
        self.assertEqual(event["task_id"], "T-1")
        stdout = self.evidence / event["evidence"][0]["path"]
        stderr = self.evidence / event["evidence"][1]["path"]
        self.assertEqual(stdout.read_bytes().strip(), b"hello")
        self.assertEqual(stderr.read_bytes().strip(), b"oops")
        self.assertTrue(self.verify().ok)

    def test_missing_executable_is_recorded_not_invented(self):
        event = self.writer().capture_command(["definitely-not-a-real-command-xyz"], actor="builder")
        self.assertIsNone(event["payload"]["exit_code"])
        self.assertEqual(event["payload"]["error"], "command_not_found")

    def test_timeout_is_recorded(self):
        event = self.writer().capture_command(
            [sys.executable, "-c", "import time; time.sleep(5)"], actor="tester", timeout=0.2
        )
        self.assertIsNone(event["payload"]["exit_code"])
        self.assertEqual(event["payload"]["error"], "timeout")

    def test_evidence_files_are_never_overwritten(self):
        w = self.writer()
        first = w.capture_command([sys.executable, "-c", "print(1)"], actor="tester")
        second = w.capture_command([sys.executable, "-c", "print(2)"], actor="tester")
        self.assertNotEqual(first["evidence"][0]["path"], second["evidence"][0]["path"])
        self.assertEqual((self.evidence / first["evidence"][0]["path"]).read_bytes().strip(), b"1")
        self.assertTrue(self.verify().ok)


# ---------------------------------------------------------------------------
# Honest usage and cost recording
# ---------------------------------------------------------------------------


class UsageHonestyTests(LedgerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.w = self.writer()  # one writer per test, so a lock error can't masquerade as a usage error

    def call(self, usage, price=None):
        return self.w.record_model_call(
            actor="builder", provider="example-provider", model="example-model",
            version=None, usage=usage, latency_ms=120.5, price=price,
        )["payload"]

    def test_missing_usage_is_recorded_as_unavailable(self):
        payload = self.call(None)
        self.assertEqual(payload["tokens_in"], UNAVAILABLE)
        self.assertEqual(payload["tokens_out"], UNAVAILABLE)
        self.assertEqual(payload["usage_source"], UNAVAILABLE)
        self.assertEqual(payload["cost"], UNAVAILABLE)
        self.assertEqual(payload["version"], UNAVAILABLE)

    def test_partial_usage_keeps_missing_parts_unavailable(self):
        payload = self.call({"input_tokens": 50, "output_tokens": None})
        self.assertEqual(payload["tokens_in"], 50)
        self.assertEqual(payload["tokens_out"], UNAVAILABLE)
        self.assertEqual(payload["cost"], UNAVAILABLE)

    def test_invalid_token_values_are_rejected_not_coerced(self):
        for bad in (12.5, -1, "100", True):
            with self.subTest(bad=bad), self.assertRaises(LedgerError):
                self.call({"input_tokens": bad, "output_tokens": 1})
        self.assertEqual(self.ledger.read_bytes(), b"")

    def test_cost_is_unavailable_without_price_table(self):
        self.assertEqual(self.call({"input_tokens": 10, "output_tokens": 5})["cost"], UNAVAILABLE)

    def test_cost_is_computed_only_from_price_table(self):
        price = {"currency": "USD", "input_per_token": "0", "output_per_token": "0", "source": "test fixture"}
        cost = self.call({"input_tokens": 10, "output_tokens": 5}, price)["cost"]
        self.assertEqual(cost["amount"], "0")
        self.assertEqual(cost["price_source"], "test fixture")
        price = {"currency": "USD", "input_per_token": "0.002", "output_per_token": "0.004", "source": "test fixture"}
        self.assertEqual(self.call({"input_tokens": 10, "output_tokens": 5}, price)["cost"]["amount"], "0.040")

    def test_price_must_be_exact_and_cited(self):
        with self.assertRaises(LedgerError):
            self.call({"input_tokens": 1, "output_tokens": 1},
                      {"currency": "USD", "input_per_token": 0.1, "output_per_token": "0", "source": "x"})
        with self.assertRaises(LedgerError):
            self.call({"input_tokens": 1, "output_tokens": 1},
                      {"currency": "USD", "input_per_token": "0", "output_per_token": "0"})


# ---------------------------------------------------------------------------
# Command-line verifier
# ---------------------------------------------------------------------------


class CliTests(LedgerTestCase):
    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "factory.ledger", "verify", str(self.ledger), *args],
            cwd=REPO_ROOT, capture_output=True, text=True, check=False,
        )

    def test_cli_exit_codes(self):
        events = self.populate(2)
        ok = self.run_cli("--evidence-root", str(self.evidence),
                          "--checkpoint-seq", "2", "--checkpoint-hash", events[-1]["hash"])
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertTrue(json.loads(ok.stdout)["ok"])
        tampered = self.read_events()
        tampered[0]["payload"]["to"] = "FORGED"
        self.write_events(tampered)
        bad = self.run_cli()
        self.assertEqual(bad.returncode, 1)
        self.assertFalse(json.loads(bad.stdout)["ok"])


if __name__ == "__main__":
    unittest.main()
