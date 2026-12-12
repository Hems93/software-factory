"""Tests for the command line (factory/__main__.py) proof commands, against local fake servers."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


class Fake:
    def __init__(self, status=200, reply=None):
        self.received = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                outer.received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                body = json.dumps(reply or {}).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def cli(*args, env):
    base = {k: v for k, v in os.environ.items() if not k.startswith("FACTORY_")}
    base.update(env, PYTHONDONTWRITEBYTECODE="1", FACTORY_SETTINGS_FILE="/nonexistent/factory-env")
    return subprocess.run([sys.executable, "-m", "factory", *args], cwd=REPO, env=base, capture_output=True,
                          text=True, timeout=60)


class CliTests(unittest.TestCase):
    def test_ping_model_makes_one_real_call(self):
        model = Fake(reply={"model": "open-model-a", "usage": {"prompt_tokens": 9, "completion_tokens": 4},
                            "choices": [{"message": {"content": '{"action": "read", "path": "README.md"}'}}]})
        self.addCleanup(model.close)
        out = cli("ping-model", env={"FACTORY_LLM_BASE_URL": model.url + "/v1", "FACTORY_LLM_MODEL": "open-model-a",
                                     "FACTORY_LLM_API_KEY": "k-not-real-123"})
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("tokens in/out 9/4", out.stdout)
        self.assertEqual(len(model.received), 1)
        self.assertNotIn("k-not-real-123", out.stdout + out.stderr)

    def test_ping_model_refuses_forbidden_and_reports_missing_settings(self):
        self.assertEqual(cli("ping-model", env={}).returncode, 1)
        out = cli("ping-model", env={"FACTORY_LLM_BASE_URL": "http://127.0.0.1:9/v1", "FACTORY_LLM_MODEL": "opus-x"})
        self.assertEqual(out.returncode, 1)
        self.assertIn("forbidden", out.stdout)

    def test_report_test_sends_stages_and_heartbeat_but_not_done_by_default(self):
        floor = Fake(status=202)
        self.addCleanup(floor.close)
        out = cli("report-test", env={"FACTORY_FLOOR_URL": floor.url, "FACTORY_FLOOR_TOKEN": "ft_not_real_123456"})
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual([m["type"] for m in floor.received], ["pipeline", "heartbeat"])
        self.assertNotIn("ft_not_real_123456", out.stdout)
        out = cli("report-test", "--with-done", env={"FACTORY_FLOOR_URL": floor.url,
                                                     "FACTORY_FLOOR_TOKEN": "ft_not_real_123456"})
        self.assertEqual(floor.received[-1]["type"], "done")

    def test_status_shows_a_job(self):
        from factory.orchestrator import Orchestrator
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            Orchestrator.create(repo / "factory-logs", run_id="run-cli", project_root=repo).close()
            out = cli("status", "--workdir", tmp, env={})
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn("run run-cli: RECEIVED", out.stdout)
            self.assertIn("ledger: verified", out.stdout)


if __name__ == "__main__":
    unittest.main()
