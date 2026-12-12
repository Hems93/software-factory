"""Tests for the local dashboard (factory/dashboard.py)."""

from __future__ import annotations

import hashlib
import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from factory.dashboard import make_server, status
from factory.orchestrator import Orchestrator


class DashboardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        project = Path(tmp.name) / "repo"
        project.mkdir()
        self.logs = project / "factory-logs"
        self.o = Orchestrator.create(self.logs, run_id="run-dash", project_root=project)
        self.addCleanup(self.o.close)
        o = self.o
        o.add_tasks([{"id": "T-1", "title": "Understand the problem", "owner": "manager", "phase": "ANALYSING",
                      "depends_on": [], "acceptance_criteria": [{"id": "AC-1", "text": "brief"}]},
                     {"id": "T-2", "title": "Save button", "owner": "builder", "verifier": "tester",
                      "phase": "BUILDING", "depends_on": [], "write_paths": ["src"],
                      "acceptance_criteria": [{"id": "AC-2", "text": "saves"}]}])
        o.evaluate_gate("G1", checks=[("ok", lambda: True)])
        o.advance()
        o.start_task("T-1", o.assign_next()[0]["assignment_id"])
        o._writer.record_model_call(actor="manager", provider="local", model="open-model-a", version=None,
                                    usage={"input_tokens": 120, "output_tokens": 30}, latency_ms=900)
        o.record("test_run", actor="orchestrator", payload={"step": "test", "exit_code": 0, "passed": 7, "failed": 1})
        (self.logs / "now.txt").write_text("manager working on T-1: Understand the problem\n")

    def test_status_reflects_the_real_run(self):
        data = status(self.logs)
        self.assertTrue(data["ok"])
        self.assertEqual((data["run_id"], data["state"], data["current_stage"]), ("run-dash", "ANALYSING", "analysing"))
        self.assertEqual(data["now"], "manager working on T-1: Understand the problem")
        self.assertEqual(data["gates"]["G1"], "PASS")
        manager = next(a for a in data["agents"] if a["role"] == "manager")
        self.assertEqual(manager["active"], ["T-1 Understand the problem"])
        self.assertEqual(manager["model_calls"], 1)
        self.assertIn("open-model-a", manager["last"])
        builder = next(a for a in data["agents"] if a["role"] == "builder")
        self.assertEqual(builder["active"], [])
        self.assertEqual({t["id"]: t["status"] for t in data["tasks"]}, {"T-1": "IN_PROGRESS", "T-2": "PENDING"})
        self.assertEqual(data["usage"], {"open-model-a": {"calls": 1, "input_tokens": 120, "output_tokens": 30}})
        self.assertEqual((data["tests"]["passed"], data["tests"]["failed"]), (7, 1))
        self.assertTrue(data["integrity"]["ok"])
        self.assertEqual(data["feed"][0]["type"], "test_run")  # newest first

    def test_half_written_ledger_line_does_not_break_it(self):
        with (self.logs / "ledger.jsonl").open("a") as handle:
            handle.write('{"seq": 99, "partial')
        data = status(self.logs)
        self.assertTrue(data["ok"])
        self.assertFalse(data["integrity"]["ok"])  # and it says so honestly

    def test_missing_run(self):
        self.assertFalse(status(Path(self.logs.parent) / "nothing")["ok"])

    def test_server_is_local_read_only_and_serves_page_and_api(self):
        before = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.logs.rglob("*") if p.is_file()}
        server = make_server(self.logs, port=0)
        self.assertEqual(server.server_address[0], "127.0.0.1")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        page = urllib.request.urlopen(base + "/").read().decode()
        self.assertIn("Factory dashboard", page)
        api = json.loads(urllib.request.urlopen(base + "/api/status").read())
        self.assertEqual(api["run_id"], "run-dash")
        again = json.loads(urllib.request.urlopen(base + "/api/status").read())  # cached integrity path
        self.assertTrue(again["integrity"]["ok"])
        after = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.logs.rglob("*") if p.is_file()}
        self.assertEqual(before, after)  # the dashboard never writes anything


if __name__ == "__main__":
    unittest.main()
