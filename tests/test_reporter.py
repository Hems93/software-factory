"""Tests for the Factory Floor reporter (factory/reporter.py) against a local fake server."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from factory.orchestrator import Orchestrator
from factory.reporter import (
    MAX_BYTES,
    REPORT_LOG,
    STAGES,
    FactoryFloorReporter,
    events_url,
    run_snapshot,
)

TOKEN = "ft_test_token_not_real_0123456789"


class FakeFloor:
    def __init__(self):
        self.received = []
        self.status_script = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                outer.received.append({"path": self.path, "auth": self.headers.get("Authorization"),
                                       "size": len(body), "event": json.loads(body)})
                status = outer.status_script.pop(0) if outer.status_script else 202
                reply = json.dumps({"ok": status == 202}).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def types(self):
        return [r["event"]["type"] for r in self.received]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class ReporterTestCase(unittest.TestCase):
    def setUp(self):
        self.floor = FakeFloor()
        self.addCleanup(self.floor.close)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.snap = {"stage": "building", "status": "working", "now": "Writing the API route"}

    def reporter(self, **kwargs):
        options = dict(url=self.floor.url, token=TOKEN, snapshot=lambda: dict(self.snap),
                       log_dir=self.root, interval_s=60.0)
        options.update(kwargs)
        reporter = FactoryFloorReporter(**options)
        self.addCleanup(reporter.stop)
        return reporter

    def log(self):
        path = self.root / REPORT_LOG
        return path.read_text() if path.exists() else ""


class MessageTests(ReporterTestCase):
    def test_start_sends_pipeline_with_valid_stages(self):
        self.reporter().start()
        first = self.floor.received[0]
        self.assertEqual(first["path"], "/v1/events")
        self.assertEqual(first["auth"], f"Bearer {TOKEN}")
        self.assertEqual(first["event"]["type"], "pipeline")
        self.assertEqual(first["event"]["stages"], STAGES)
        self.assertTrue(1 <= len(STAGES) <= 20 and len(set(STAGES)) == len(STAGES))
        self.assertTrue(all(len(name) <= 30 for name in STAGES))
        self.assertIn(first["event"]["stage"], STAGES)

    def test_heartbeat_runs_on_its_own_timer(self):
        reporter = self.reporter(interval_s=0.1)
        reporter.start()
        time.sleep(0.45)  # the main thread is "busy"; heartbeats keep coming
        reporter.stop()
        self.assertGreaterEqual(self.floor.types().count("heartbeat"), 3)

    def test_stage_or_status_change_is_sent_immediately_once(self):
        reporter = self.reporter()
        reporter.start()
        self.assertFalse(reporter.notify())  # nothing changed since the pipeline message
        self.snap.update(stage="verifying")
        self.assertTrue(reporter.notify())
        self.assertFalse(reporter.notify())
        self.snap.update(status="blocked")
        self.assertTrue(reporter.notify())
        self.assertEqual(self.floor.types(), ["pipeline", "stage_change", "stage_change"])

    def test_done_is_retried_until_received(self):
        self.floor.status_script = [500, 429]
        reporter = self.reporter()
        self.assertTrue(reporter.done("Feature shipped, 44/44 tests passing", wait_s=0.01))
        self.assertTrue(reporter.done_sent)
        done = [r["event"] for r in self.floor.received if r["event"]["type"] == "done"]
        self.assertEqual(len(done), 3)
        self.assertEqual(done[-1]["status"], "done")
        self.assertEqual(done[-1]["message"], "Feature shipped, 44/44 tests passing")

    def test_human_intervention_message(self):
        self.reporter().human_intervention("Answered: dates are in local time")
        event = self.floor.received[0]["event"]
        self.assertEqual((event["type"], event["message"]), ("human_intervention", "Answered: dates are in local time"))

    def test_limits_are_respected(self):
        self.snap.update(now="x" * 500, links={f"l{i}": f"https://example.test/{i}" for i in range(8)},
                         usage={"by_model": [{"model": f"m{i}", "input_tokens": i} for i in range(3000)]})
        self.reporter().heartbeat()
        record = self.floor.received[0]
        self.assertLessEqual(record["size"], MAX_BYTES)
        self.assertEqual(len(record["event"]["now"]), 200)
        self.assertEqual(len(record["event"]["links"]), 5)

    def test_local_rate_limit_keeps_room_for_done(self):
        reporter = self.reporter()
        sent = sum(reporter.heartbeat() for _ in range(40))
        self.assertEqual(sent, 28)  # 30 per minute, 2 kept back for essential messages
        self.assertTrue(reporter.done("finished", attempts=1))
        self.assertIn("local rate limit", self.log())


class NeverCrashTests(ReporterTestCase):
    def test_unreachable_server_never_raises(self):
        reporter = self.reporter(url="http://127.0.0.1:9", timeout_s=0.5)
        reporter.start()
        self.assertFalse(reporter.heartbeat())
        self.assertFalse(reporter.done("x", attempts=2, wait_s=0.01))
        self.assertIn("error", self.log())

    def test_broken_snapshot_never_raises(self):
        def broken():
            raise RuntimeError("state unavailable")
        reporter = self.reporter(snapshot=broken)
        self.assertTrue(reporter.heartbeat())  # still sends {"type": "heartbeat"}
        self.assertEqual(self.floor.received[0]["event"], {"type": "heartbeat"})
        self.assertIn("snapshot failed", self.log())

    def test_rejections_are_logged_not_raised(self):
        self.floor.status_script = [401, 400]
        reporter = self.reporter()
        self.assertFalse(reporter.heartbeat())
        self.assertFalse(reporter.heartbeat())
        self.assertIn("-> 401", self.log())
        self.assertIn("-> 400", self.log())

    def test_disabled_without_url_or_token(self):
        reporter = self.reporter(url=None, token=None)
        reporter.start()
        self.assertFalse(reporter.heartbeat())
        self.assertEqual(self.floor.received, [])
        self.assertIn("disabled", self.log())

    def test_token_never_written_to_the_log(self):
        self.floor.status_script = [401]
        reporter = self.reporter()
        reporter.send({"type": "heartbeat", "now": f"oops {TOKEN}"})
        self.assertNotIn(TOKEN, self.log())

    def test_events_url_accepts_server_or_endpoint(self):
        self.assertEqual(events_url("10.0.0.5"), "http://10.0.0.5:8787/v1/events")
        self.assertEqual(events_url("http://10.0.0.5:8787"), "http://10.0.0.5:8787/v1/events")
        self.assertEqual(events_url("http://floor:9000/v1/events"), "http://floor:9000/v1/events")


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        project = Path(tmp.name) / "project"
        project.mkdir()
        self.o = Orchestrator.create(Path(tmp.name) / "factory-logs", run_id="run-rep", project_root=project)
        self.addCleanup(self.o.close)

    def test_snapshot_reflects_real_state_and_ledger(self):
        o = self.o
        o.add_tasks([{"id": "T-1", "title": "brief", "owner": "manager", "phase": "ANALYSING", "depends_on": [],
                      "acceptance_criteria": [{"id": "AC-1", "text": "x"}]}])
        o.evaluate_gate("G1", checks=[("ok", lambda: True)])
        o.advance()
        o.start_task("T-1", o.assign_next()[0]["assignment_id"])
        o._writer.record_model_call(actor="manager", provider="local", model="open-model-a", version=None,
                                    usage={"input_tokens": 100, "output_tokens": 20}, latency_ms=5)
        o._writer.record_model_call(actor="manager", provider="local", model="open-model-a", version=None,
                                    usage=None, latency_ms=5)
        snap = run_snapshot(o, links={"repo": "https://example.test/repo"})
        self.assertEqual((snap["stage"], snap["status"]), ("analysing", "working"))
        self.assertEqual(snap["progress"], {"done": 0, "total": 1})
        self.assertEqual(snap["agents_active"], 1)
        self.assertEqual(snap["human_interventions"], 0)
        self.assertEqual(snap["usage"], {"llm_calls": 2, "by_model": [
            {"model": "open-model-a", "input_tokens": 100, "output_tokens": 20}]})
        self.assertNotIn("cost_usd", json.dumps(snap))  # unknown cost is never invented
        self.assertNotIn("tests", snap)  # no test run recorded yet: nothing claimed

    def test_blocked_runs_report_where_they_stopped(self):
        self.o.evaluate_gate("G1", checks=[("ok", lambda: True)])
        self.o.advance()
        self.o.block("permitted model endpoints all down", requires_human=True)
        snap = run_snapshot(self.o)
        self.assertEqual((snap["stage"], snap["status"]), ("analysing", "waiting_on_human"))

    def test_recovering_and_delivered_map_to_valid_stages(self):
        self.o.evaluate_gate("G1", checks=[("no", lambda: False)])
        self.assertEqual(run_snapshot(self.o)["stage"], "recovering")
        self.assertTrue(all(run_snapshot(self.o)["stage"] in STAGES for _ in range(1)))


if __name__ == "__main__":
    unittest.main()
