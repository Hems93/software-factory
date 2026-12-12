"""End-to-end: a scripted fake model drives the whole factory through every stage.

Real orchestrator, ledger, gateway (over HTTP to a local fake server), role
contracts, git (local bare remote) and stack runner. No real model, network
or credentials.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from factory.gateway import GatewayConfig
from factory.ledger import verify_ledger
from factory.runner import FactoryRun, RunSettings

ROLES = ("manager", "builder", "tester", "reviewer")
PY = sys.executable


def _evidence(results, pattern=r"(?:Evidence path: |evidence paths: )(\S+)"):
    for text in reversed(results):
        match = re.search(pattern, text)
        if match:
            return match.group(1)
    return None


def scripted_policy(body):
    """Acts like a disciplined team, one JSON action per turn, using only what the factory told it."""
    messages = body["messages"]
    ctx = json.loads(messages[1]["content"])
    role, task, gate, assignment = ctx["role"], ctx["task"], ctx["gate"], ctx["assignment"]
    history = messages[2:]
    turn = sum(m["role"] == "assistant" for m in history if not m["content"].startswith("Your previous"))
    results = [m["content"] for m in history if m["role"] == "user"]
    ev = _evidence(results)

    def handoff(kind, **extra):
        data = {"action": "handoff", "type": kind, "evidence": [ev]}
        data["assignment_id" if assignment["kind"] == "assignment" else "verification_id"] = assignment["id"]
        if kind in ("work_submitted", "verified"):
            data["summary"] = "done as specified"
            data["acceptance_criteria"] = [{"id": ac["id"], "status": "met", "evidence": [ev]}
                                           for ac in task["acceptance_criteria"]]
        data.update(extra)
        return data

    if role == "reviewer":
        cites = {"G2": ("factory-logs/PROBLEM_BRIEF.md", "SC-1: a person can save an appointment"),
                 "G6": ("src/feature.txt", "appointment saving")}
        path, quote = cites[gate["id"]]
        return {"action": "rubric_answers", "gate": gate["id"], "verdict": "PASS",
                "answers": [{"id": item["id"], "answer": "yes", "reason": "",
                             "citations": [{"path": path, "quote": quote}]} for item in gate["rubric"]]}
    if role == "manager" and task is None:
        wanted = re.search(r"Record decision (DR-\d+)", messages[1]["content"]).group(1)
        return {"action": "decision", "decision_id": wanted, "summary": "Retry with a smaller change"}

    title = task["title"]
    if role == "manager" and title.startswith("Understand"):
        return [{"action": "write", "path": "factory-logs/PROBLEM_BRIEF.md", "mode": "overwrite",
                 "content": "# Brief\nUsers: receptionists.\nNeed: book quickly.\n"
                            "SC-1: a person can save an appointment\n"},
                {"action": "decision", "decision_id": "DR-1",
                 "summary": "Chose the minimal approach: one endpoint and one screen (3 options compared)"},
                ][turn] if turn < 2 else handoff("work_submitted")
    if role == "manager" and title.startswith("Plan small"):
        return [{"action": "write", "path": "factory-logs/PLAN.md", "mode": "overwrite",
                 "content": "# Plan\nJourney: open form, save, see confirmation.\n"},
                {"action": "plan", "tasks": [
                    {"id": "T-10", "title": "Save appointment API and screen", "owner": "builder",
                     "verifier": "tester", "phase": "BUILDING", "depends_on": [], "write_paths": ["src"],
                     "acceptance_criteria": [{"id": "AC-10.1", "text": "appointment saving works"}]},
                    {"id": "T-11", "title": "Browser journey tests", "owner": "tester", "phase": "VERIFYING",
                     "depends_on": [], "write_paths": ["e2e"],
                     "acceptance_criteria": [{"id": "AC-11.1", "text": "journey covered in a real browser"}]}]},
                ][turn] if turn < 2 else handoff("work_submitted")
    if role == "manager" and title.startswith("Plan new story"):
        return [{"action": "write", "path": "factory-logs/PLAN.md", "mode": "append",
                 "content": "\nStory: export appointments.\n"},
                {"action": "plan", "tasks": [
                    {"id": "T-20", "title": "Export appointments", "owner": "builder", "verifier": "tester",
                     "phase": "BUILDING", "depends_on": [], "write_paths": ["src"],
                     "acceptance_criteria": [{"id": "AC-20.1", "text": "export works"}]}]},
                ][turn] if turn < 2 else handoff("work_submitted")
    if role == "tester" and title.startswith("Write the test plan"):
        return {"action": "write", "path": "factory-logs/TEST_PLAN.md", "mode": "overwrite",
                "content": "# Test plan\n" + "TS-1: save appointment, normal, edge, error, empty.\n" * 10} \
            if turn == 0 else handoff("work_submitted")
    if role == "tester" and assignment["kind"] == "assignment":
        return {"action": "write", "path": "e2e/journey.spec.ts", "mode": "overwrite",
                "content": "test('saves', async () => {});\n"} if turn == 0 else handoff("work_submitted")
    if role == "tester":  # verifying a builder task with its own run
        return {"action": "run", "argv": [PY, "-c", "print('Tests  1 passed (1)')"]} if turn == 0 \
            else handoff("verified")
    if role == "builder" and title.startswith("Update README.md"):
        return {"action": "write", "path": "README.md", "mode": "append",
                "content": "\n## Appointments\nSave and export appointments.\n"} if turn == 0 \
            else handoff("work_submitted", exploration_notes="read README.md")
    if role == "builder":
        name = "feature.txt" if task["id"] == "T-10" else "export.txt"
        return [{"action": "read", "path": "."},
                {"action": "write", "path": f"src/{name}", "mode": "overwrite",
                 "content": "appointment saving\n" if name == "feature.txt" else "export\n"},
                {"action": "run", "argv": [PY, "-c", "print('build ok')"]},
                ][turn] if turn < 3 else handoff("work_submitted", exploration_notes="read the project root")
    raise AssertionError(f"no script for {role} {title}")


class ScriptedModel:
    def __init__(self):
        self.calls = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.calls += 1
                content = json.dumps(scripted_policy(body))
                reply = json.dumps({"model": "open-model-a", "usage": {"prompt_tokens": 50, "completion_tokens": 10},
                                    "choices": [{"message": {"role": "assistant", "content": content}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class EndToEndTests(unittest.TestCase):
    def setUp(self):
        self.model = ScriptedModel()
        self.addCleanup(self.model.close)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.remote = self.root / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.remote)], check=True)
        seed = self.root / "seed"
        subprocess.run(["git", "clone", "-q", str(self.remote), str(seed)], check=True, capture_output=True)
        (seed / "src").mkdir()
        (seed / "src" / "app.txt").write_text("existing app\n")
        for args in (["add", "-A"], ["commit", "-qm", "organisers' initial commit"], ["push", "-q", "origin", "main"]):
            subprocess.run(["git", "-c", "user.name=org", "-c", "user.email=org@example.test", *args], cwd=seed,
                           check=True, capture_output=True)
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith(("FACTORY_FLOOR", "FACTORY_CMD"))}
        clean_env["FACTORY_CMD_TEST"] = f"{PY} -c \"print('Tests  3 passed (3)')\""
        patcher = mock.patch.dict(os.environ, clean_env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_full_run_reaches_delivered_with_a_story_mid_run(self):
        config = GatewayConfig(base_url=self.model.url, models={r: ("open-model-a",) for r in ROLES},
                               allowed=frozenset({"open-model-a"}))
        settings = RunSettings(max_turns=8, allowed_executables=(Path(PY).name,), issue_poll_s=0)
        run = FactoryRun.start(repo_url=str(self.remote), problem="Let receptionists save appointments.",
                               workdir=self.root / "job", config=config, settings=settings,
                               human=None)
        stories = iter([[], [{"number": 5, "title": "Export appointments", "body": "As a manager I export."}]])
        run.repo.new_issues = lambda: next(stories, [])  # a new story arrives during BUILDING
        with mock.patch("builtins.print"):
            final = run.run()

        self.assertEqual(final, "DELIVERED")
        state = run.o.snapshot()
        self.assertTrue(all(g["status"] == "PASS" for g in state["gates"].values()), state["gates"])
        self.assertEqual({tid for tid, t in state["tasks"].items() if t["status"] == "COMPLETED"},
                         {"T-1", "T-2", "T-3", "T-10", "T-11", "T-12", "T-20", "T-21"})
        self.assertTrue(state["tasks"]["T-21"]["title"].startswith("Update README.md"))
        self.assertEqual(state["tasks"]["T-21"]["verifier"], "tester")
        project = self.root / "job" / "repo"
        self.assertTrue((project / "src" / "feature.txt").is_file())
        self.assertTrue((project / "src" / "export.txt").is_file())  # the mid-run story was built
        factory_md = (project / "FACTORY.md").read_text()
        for heading in ("How the factory works", "How it tested its own work", "Decisions it made",
                        "Where it got stuck", "Cost"):
            self.assertIn(heading, factory_md)

        # The trail: ledger verifies, every model call recorded, prompts saved, pushed to main.
        logs = project / "factory-logs"
        self.assertTrue(verify_ledger(logs / "ledger.jsonl", evidence_root=logs / "evidence").ok)
        events = [json.loads(line) for line in (logs / "ledger.jsonl").read_text().splitlines()]
        self.assertEqual(sum(e["type"] == "model_call" for e in events), self.model.calls)
        self.assertTrue(list((logs / "evidence" / "model_calls").glob("*.json")))
        self.assertTrue((logs / "agent-log.txt").read_text().strip())
        authors = subprocess.run(["git", "log", "--format=%an", "main"], cwd=self.remote, capture_output=True,
                                 text=True, check=True).stdout.split()
        self.assertIn("software-factory", authors)
        self.assertEqual(set(authors) - {"software-factory"}, {"org"})  # only the factory committed
        remote_files = subprocess.run(["git", "ls-tree", "-r", "--name-only", "main"], cwd=self.remote,
                                      capture_output=True, text=True, check=True).stdout.split()
        self.assertIn("FACTORY.md", remote_files)
        readme = subprocess.run(["git", "show", "main:README.md"], cwd=self.remote, capture_output=True,
                                text=True, check=True).stdout
        self.assertIn("Save and export appointments.", readme)  # the README update reached main
        self.assertIn("factory-logs/ledger.jsonl", remote_files)
        test_runs = [e["payload"] for e in events if e["type"] == "test_run"]
        self.assertTrue(any(t.get("passed") == 3 for t in test_runs))

    def test_interrupted_run_resumes_and_does_not_claim_done(self):
        config = GatewayConfig(base_url=self.model.url, models={r: ("open-model-a",) for r in ROLES},
                               allowed=frozenset({"open-model-a"}))
        settings = RunSettings(max_turns=8, allowed_executables=(Path(PY).name,))
        run = FactoryRun.start(repo_url=str(self.remote), problem="Save appointments.", workdir=self.root / "job",
                               config=config, settings=settings)
        run.repo.new_issues = lambda: []
        sent = []
        run.reporter.done = lambda message: sent.append(message) or True
        original = run._planning

        def interrupted():
            raise KeyboardInterrupt  # someone stops the factory (Ctrl+C) during planning
        run._planning = interrupted
        with mock.patch("builtins.print"), self.assertRaises(KeyboardInterrupt):
            run.run()
        self.assertEqual(run.o.run_state, "PLANNING")
        self.assertEqual(sent, [])  # never claims to be done when it is not
        run.o.close()
        del original
        resumed = FactoryRun.resume(self.root / "job", config=config, settings=settings)
        resumed.repo.new_issues = lambda: []
        with mock.patch("builtins.print"):
            self.assertEqual(resumed.run(), "DELIVERED")
        resumed.o.close()


if __name__ == "__main__":
    unittest.main()
