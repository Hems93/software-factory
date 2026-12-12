"""Tests for the Hems Factory app (factory/app.py) and the in-app question channel."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from factory.agent import HumanChannel
from factory.app import FactoryApp, make_server
from factory.orchestrator import Orchestrator


class AppTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        repo = self.root / "demo" / "repo"
        repo.mkdir(parents=True)
        Orchestrator.create(repo / "factory-logs", run_id="run-app", project_root=repo).close()
        self.app = FactoryApp(self.root)
        self.server = make_server(self.app, port=0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def request(self, path, body=None, key=None, host=None):
        headers = {"Content-Type": "application/json"}
        if key:
            headers["X-Factory-Key"] = key
        if host:
            headers["Host"] = host
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method="POST" if data else "GET")
        try:
            with urllib.request.urlopen(req) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def test_page_lists_jobs_and_job_view(self):
        status, page = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn(b"Hems Factory", page)
        self.assertIn(self.app.key.encode(), page)
        status, jobs = self.request("/api/jobs")
        self.assertEqual(json.loads(jobs)[0]["name"], "demo")
        self.assertEqual(json.loads(jobs)[0]["state"], "RECEIVED")
        status, live = self.request("/job/demo/api/status")
        self.assertEqual(json.loads(live)["run_id"], "run-app")

    def test_actions_need_the_page_key_and_a_local_host(self):
        body = {"name": "x", "repo": "r", "problem": "p"}
        self.assertEqual(self.request("/api/start", body)[0], 403)
        self.assertEqual(self.request("/api/start", body, key="guess")[0], 403)
        self.assertEqual(self.request("/api/jobs", host="evil.example:80")[0], 403)
        self.assertEqual(self.request("/api/start", body, key=self.app.key, host="evil.example:80")[0], 403)

    def test_start_validates_input_and_refuses_existing_jobs(self):
        _, out = self.request("/api/start", {"name": "Bad Name", "repo": "r", "problem": "p"}, key=self.app.key)
        self.assertFalse(json.loads(out)["ok"])
        _, out = self.request("/api/start", {"name": "demo", "repo": "r", "problem": "p"}, key=self.app.key)
        self.assertIn("already exists", json.loads(out)["error"])
        _, out = self.request("/api/start", {"name": "new", "repo": "", "problem": ""}, key=self.app.key)
        self.assertFalse(json.loads(out)["ok"])

    def test_question_goes_to_the_app_and_the_answer_comes_back(self):
        channel = HumanChannel(question_dir=self.root / "demo", wait_s=10)
        result = {}
        thread = threading.Thread(target=lambda: result.setdefault("answer", channel._via_app("Which date format?")))
        thread.start()
        for _ in range(50):
            job = json.loads(self.request("/api/job/demo")[1])
            if job["question"]:
                break
            time.sleep(0.1)
        self.assertEqual(job["question"]["question"], "Which date format?")
        _, out = self.request("/api/answer", {"name": "demo", "id": job["question"]["id"], "answer": "ISO 8601"},
                              key=self.app.key)
        self.assertTrue(json.loads(out)["ok"])
        thread.join(timeout=10)
        self.assertEqual(result["answer"], "ISO 8601")
        self.assertIsNone(json.loads(self.request("/api/job/demo")[1])["question"])  # cleaned up

    def test_unanswered_question_lets_the_factory_decide(self):
        channel = HumanChannel(question_dir=self.root / "demo", wait_s=0.5)
        self.assertIsNone(channel._via_app("Anything?"))
        self.assertFalse((self.root / "demo" / "question.json").exists())


if __name__ == "__main__":
    unittest.main()
