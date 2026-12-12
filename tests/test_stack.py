"""Tests for the stack runner (factory/stack.py) on a fake project — no Docker or network needed.

The real-browser test runs only with FACTORY_RUN_BROWSER_TESTS=1.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from factory.orchestrator import Orchestrator
from factory.stack import StackCommands, StackRunner, discover, parse_test_counts, tool_env, wait_for_url

PY = sys.executable
VITEST_OUTPUT = """
 ✓ src/a.test.ts (3)
 \x1b[32mTest Files\x1b[0m  2 passed (2)
      Tests  41 passed | 3 failed (44)
   Duration  1.2s
 ✓ web/b.test.tsx (2)
      Tests  5 passed (5)
"""


def events(o):
    return [json.loads(line) for line in o.ledger_path.read_text().splitlines()]


class DiscoverTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write_package(self, scripts):
        (self.root / "package.json").write_text(json.dumps({"name": "app", "scripts": scripts}))

    def test_commands_come_from_the_repos_own_scripts(self):
        self.write_package({"test": "vitest run", "typecheck": "tsc -b", "build": "vite build",
                            "db:reset": "tsx reset.ts", "test:e2e": "playwright test", "dev": "vite"})
        (self.root / "pnpm-lock.yaml").write_text("")
        (self.root / "docker-compose.yml").write_text("services: {}\n")
        commands = discover(self.root, env={})
        self.assertEqual(commands.describe(), {
            "install": "pnpm install --frozen-lockfile",
            "db_up": "docker compose -f docker-compose.yml up -d --wait",
            "db_reset": "pnpm run db:reset", "test": "pnpm run test", "typecheck": "pnpm run typecheck",
            "build": "pnpm run build", "e2e": "pnpm run test:e2e", "dev": "pnpm run dev"})

    def test_missing_scripts_are_none_and_overrides_win(self):
        self.write_package({"test": "vitest run"})
        commands = discover(self.root, env={"FACTORY_CMD_DB_RESET": "pnpm --filter api db:push",
                                            "FACTORY_CMD_TEST": ""})
        self.assertEqual(commands.get("install"), ["pnpm", "install"])
        self.assertIsNone(commands.get("build"))
        self.assertIsNone(commands.get("db_up"))
        self.assertIsNone(commands.get("test"))  # explicitly disabled
        self.assertEqual(commands.get("db_reset"), ["pnpm", "--filter", "api", "db:push"])

    def test_no_package_json(self):
        self.assertIsNone(discover(self.root, env={}).get("install"))

    def test_tool_env_finds_user_installed_tools(self):
        env = tool_env({"PATH": "/usr/bin"})
        self.assertIn(str(Path.home() / ".local" / "bin"), env["PATH"].split(os.pathsep))
        self.assertEqual(env["CI"], "1")


class ParseTests(unittest.TestCase):
    def test_vitest_workspace_output_is_summed(self):
        self.assertEqual(parse_test_counts(VITEST_OUTPUT), {"passed": 46, "failed": 3, "skipped": 0})

    def test_playwright_output(self):
        out = "Running 7 tests using 2 workers\n  5 passed (3.1s)\n  1 failed\n  1 flaky\n  2 skipped\n"
        self.assertEqual(parse_test_counts(out), {"passed": 5, "failed": 2, "skipped": 2})

    def test_unknown_output_is_not_guessed(self):
        self.assertIsNone(parse_test_counts("all good!\nexit 0\n"))


class RunnerTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.o = Orchestrator.create(self.project / "factory-logs", run_id="run-stack", project_root=self.project)
        self.addCleanup(self.o.close)

    def runner(self, **steps):
        commands = StackCommands({step: None for step in ("install", "db_up", "db_reset", "test", "typecheck",
                                                          "build", "e2e", "dev")})
        commands.commands.update(steps)
        runner = StackRunner(self.o, commands)
        self.addCleanup(runner.stop_services)
        return runner


class VerifyTests(RunnerTestCase):
    def test_steps_run_in_order_and_tests_are_recorded_from_real_output(self):
        runner = self.runner(install=[PY, "-c", "print('installed')"],
                             test=[PY, "-c", f"print({VITEST_OUTPUT!r})"],
                             build=[PY, "-c", "print('built')"])
        results = runner.verify()
        self.assertEqual([(r.step, r.ok, r.skipped) for r in results], [
            ("install", True, False), ("db_up", True, True), ("db_reset", True, True),
            ("test", True, False), ("typecheck", True, True), ("build", True, False)])
        test_run = [e for e in events(self.o) if e["type"] == "test_run"][-1]
        self.assertEqual((test_run["payload"]["passed"], test_run["payload"]["failed"]), (46, 3))
        self.assertTrue(test_run["evidence"])

    def test_stops_at_the_first_failure(self):
        runner = self.runner(install=[PY, "-c", "import sys; sys.exit(1)"], build=[PY, "-c", "print('x')"])
        results = runner.verify()
        self.assertEqual([(r.step, r.ok) for r in results], [("install", False)])

    def test_unparseable_counts_are_recorded_as_unavailable(self):
        runner = self.runner(test=[PY, "-c", "print('done')"])
        self.assertIsNone(runner.run_step("test").counts)
        payload = [e for e in events(self.o) if e["type"] == "test_run"][-1]["payload"]
        self.assertEqual(payload["counts"], "unavailable")
        self.assertNotIn("passed", payload)

    def test_failing_tests_are_not_ok(self):
        runner = self.runner(test=[PY, "-c", "import sys; print('Tests  2 passed | 1 failed (3)'); sys.exit(1)"])
        result = runner.run_step("test")
        self.assertFalse(result.ok)
        self.assertEqual(result.counts["failed"], 1)


class ServiceTests(RunnerTestCase):
    def test_dev_server_starts_answers_and_stops(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        runner = self.runner(dev=[PY, "-m", "http.server", str(port), "--bind", "127.0.0.1"])
        self.assertTrue(runner.start_service("web", url=f"http://127.0.0.1:{port}/", wait_s=20))
        runner.stop_services()
        kinds = [e["payload"].get("kind") for e in events(self.o)]
        self.assertIn("service_started", kinds)
        self.assertIn("service_stopped", kinds)
        self.assertFalse(wait_for_url(f"http://127.0.0.1:{port}/", 1))

    def test_service_that_dies_is_reported_not_ready(self):
        runner = self.runner(dev=[PY, "-c", "import sys; sys.exit(3)"])
        self.assertFalse(runner.start_service("web", url="http://127.0.0.1:9/", wait_s=5))


class FreshCloneTests(RunnerTestCase):
    def test_fresh_clone_runs_the_steps_in_a_clean_copy(self):
        remote = self.root / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
        seed = self.root / "seed"
        subprocess.run(["git", "clone", "-q", str(remote), str(seed)], check=True, capture_output=True)
        (seed / "marker.txt").write_text("from main\n")
        for args in (["add", "-A"], ["commit", "-qm", "init"], ["push", "-q", "origin", "main"]):
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args], cwd=seed,
                           check=True)
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.project, check=True)
        subprocess.run(["git", "remote", "add", "origin", str(remote)], cwd=self.project, check=True)
        runner = self.runner(test=[PY, "-c", "import pathlib; print(pathlib.Path('marker.txt').read_text());"
                                             "print('Tests  1 passed (1)')"])
        results = runner.fresh_clone_check(steps=("test",))
        self.assertTrue(all(r.ok for r in results))
        last = [e for e in events(self.o) if e["payload"].get("kind") == "fresh_clone_check"][-1]
        self.assertTrue(last["payload"]["ok"])


@unittest.skipUnless(os.environ.get("FACTORY_RUN_BROWSER_TESTS") == "1", "set FACTORY_RUN_BROWSER_TESTS=1")
class BrowserTests(RunnerTestCase):
    def test_real_browser_screenshot(self):
        (self.project / "index.html").write_text("<h1>Hello from the factory</h1>")
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        runner = self.runner(dev=[PY, "-m", "http.server", str(port), "--bind", "127.0.0.1"])
        self.assertTrue(runner.start_service("web", url=f"http://127.0.0.1:{port}/", wait_s=20))
        shot = runner.screenshot(f"http://127.0.0.1:{port}/", "home", role="orchestrator")
        self.assertIsNotNone(shot)
        self.assertGreater(shot.stat().st_size, 1000)


if __name__ == "__main__":
    unittest.main()
