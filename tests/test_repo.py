"""Tests for git/GitHub operations (factory/repo.py) using a local bare 'remote' and a fake API."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory.ledger import verify_ledger
from factory.orchestrator import Orchestrator
from factory.repo import (
    FACTORY_GIT_EMAIL,
    FACTORY_GIT_NAME,
    ChallengeRepo,
    RepoError,
    SecretInCommitError,
    auth_env,
    clone,
    contains_forbidden_name,
    parse_github_remote,
)

TOKEN = "ghp_" + "T" * 36


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


class RepoTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        # A "remote" that behaves like the organisers' private repo, with one pre-existing commit.
        self.remote = self.root / "remote.git"
        git("init", "--bare", "-b", "main", str(self.remote), cwd=self.root)
        seed = self.root / "seed"
        git("clone", str(self.remote), str(seed), cwd=self.root)
        (seed / "README.md").write_text("# App\n")
        git("-c", "user.name=Organiser", "-c", "user.email=org@example.test", "add", "-A", cwd=seed)
        git("-c", "user.name=Organiser", "-c", "user.email=org@example.test", "commit", "-qm", "initial", cwd=seed)
        git("push", "-q", "origin", "main", cwd=seed)
        self.work = self.root / "work"
        clone(str(self.remote), self.work, token=TOKEN)
        self.o = Orchestrator.create(self.work / "factory-logs", run_id="run-repo", project_root=self.work)
        self.addCleanup(self.o.close)
        self.http_calls = []
        self.issues = []

    def fake_http(self, url, headers):
        self.http_calls.append((url, dict(headers)))
        return 200, json.dumps(self.issues).encode()

    def repo(self, **kwargs):
        return ChallengeRepo(self.o, token=TOKEN, http=self.fake_http, **kwargs)


class GitTests(RepoTestCase):
    def test_clone_does_not_store_the_token(self):
        config = (self.work / ".git" / "config").read_text()
        self.assertNotIn(TOKEN, config)
        self.assertNotIn("extraHeader", config)
        self.assertEqual(git("log", "--format=%s", cwd=self.work).strip(), "initial")

    def test_clone_refuses_a_non_empty_destination(self):
        with self.assertRaises(RepoError):
            clone(str(self.remote), self.work)

    def test_commit_uses_the_factory_identity_and_is_recorded(self):
        (self.work / "api.ts").write_text("export const x = 1;\n")
        sha = self.repo().commit_all("add api", role="builder", task_id="T-1")
        log = git("log", "-1", "--format=%an <%ae>|%cn <%ce>|%s", cwd=self.work).strip()
        self.assertEqual(log, f"{FACTORY_GIT_NAME} <{FACTORY_GIT_EMAIL}>|{FACTORY_GIT_NAME} <{FACTORY_GIT_EMAIL}>|"
                              "[BUILDER] T-1: add api")
        commits = [json.loads(l) for l in self.o.ledger_path.read_text().splitlines()]
        commit = [e for e in commits if e["type"] == "commit"][-1]
        self.assertEqual(commit["payload"]["sha"], sha)
        self.assertIn("api.ts", commit["payload"]["paths"])
        self.assertIn("factory-logs/ledger.jsonl", commit["payload"]["paths"])  # the trail goes with the work

    def test_trail_is_committed_with_every_commit(self):
        repo = self.repo()
        repo.commit_all("first")
        second = repo.commit_all("trail only")
        changed = git("show", "--name-only", "--format=", second, cwd=self.work).split()
        self.assertTrue(changed and all(path.startswith("factory-logs/") for path in changed), changed)

    def test_secrets_are_never_committed(self):
        for content in (f"TOKEN={TOKEN}\n", "Authorization: Bearer abcdefghijklmnop\n",
                        "//registry/:_authToken=npm_" + "x" * 30 + "\n"):
            with self.subTest(content=content[:20]):
                (self.work / "config.ts").write_text(content)
                with self.assertRaises(SecretInCommitError):
                    self.repo().commit_all("oops")
                self.assertEqual(git("log", "-1", "--format=%s", cwd=self.work).strip(), "initial")
                self.assertEqual(git("diff", "--cached", "--name-only", cwd=self.work).strip(), "")

    def test_push_to_main_reaches_the_remote(self):
        (self.work / "web.tsx").write_text("export {};\n")
        repo = self.repo()
        sha = repo.commit_all("add web")
        self.assertEqual(repo.push(), sha)
        self.assertEqual(git("rev-parse", "main", cwd=self.remote).strip(), sha)
        self.assertTrue(verify_ledger(self.o.ledger_path, evidence_root=self.o.evidence_root).ok)

    def test_token_never_reaches_ledger_or_evidence(self):
        (self.work / "a.ts").write_text("1\n")
        repo = self.repo()
        repo.commit_all("a")
        repo.push()
        written = b"".join(p.read_bytes() for p in (self.work / "factory-logs").rglob("*") if p.is_file())
        self.assertNotIn(TOKEN.encode(), written)

    def test_identity_with_a_forbidden_name_is_refused(self):
        # The real names are supplied at runtime; a made-up one stands in here.
        with mock.patch.dict(os.environ, {"FACTORY_FORBIDDEN_NAMES": "acmecorp, examplestore"}):
            with self.assertRaises(RepoError):
                self.repo(git_name="AcmeCorp bot")
            with self.assertRaises(RepoError):
                self.repo(git_email="bot@EXAMPLESTORE.test")
            self.repo()  # the default factory identity is fine
        self.assertFalse(contains_forbidden_name("anything", env={}))

    def test_auth_env_puts_token_only_in_environment(self):
        env = auth_env(TOKEN, base={})
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "http.extraHeader")
        self.assertNotIn(TOKEN, env["GIT_CONFIG_VALUE_0"])  # base64-encoded, and never in argv
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertNotIn("GIT_CONFIG_COUNT", auth_env(None, base={}))


class IssueTests(RepoTestCase):
    def setUp(self):
        super().setUp()
        git("remote", "set-url", "origin", "https://github.com/team/challenge-app.git", cwd=self.work)

    def test_new_issues_are_returned_once_and_recorded(self):
        self.issues = [{"number": 7, "title": "Export as CSV", "body": "As a user...", "html_url": "u7"},
                       {"number": 8, "title": "PR", "pull_request": {}, "html_url": "u8"}]
        repo = self.repo()
        fresh = repo.new_issues()
        self.assertEqual([i["number"] for i in fresh], [7])
        url, headers = self.http_calls[0]
        self.assertIn("/repos/team/challenge-app/issues?state=open", url)
        self.assertEqual(headers["Authorization"], f"Bearer {TOKEN}")
        self.assertEqual(repo.new_issues(), [])  # already seen
        self.issues.append({"number": 9, "title": "Filter by date", "body": None, "html_url": "u9"})
        self.assertEqual([i["number"] for i in repo.new_issues()], [9])
        events = [json.loads(l) for l in self.o.ledger_path.read_text().splitlines()]
        self.assertEqual([e["payload"]["numbers"] for e in events if e["payload"].get("kind") == "new_issues"],
                         [[7], [9]])

    def test_failed_poll_is_recorded_and_raised(self):
        repo = ChallengeRepo(self.o, token=TOKEN, http=lambda url, headers: (401, b"{}"))
        with self.assertRaises(RepoError):
            repo.new_issues()
        last = json.loads(self.o.ledger_path.read_text().splitlines()[-1])
        self.assertEqual(last["payload"]["kind"], "issues_poll_failed")

    def test_parse_remote(self):
        self.assertEqual(parse_github_remote("git@github.com:o/r.git"), ("o", "r"))
        self.assertEqual(parse_github_remote("https://github.com/o/r"), ("o", "r"))
        with self.assertRaises(RepoError):
            parse_github_remote("/local/path")


if __name__ == "__main__":
    unittest.main()
