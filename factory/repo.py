"""Git and GitHub operations for the challenge repository.

Official rules: clone a private repo, commit with the factory's own git name,
push to main (the last commit on main at the freeze is the submission), and
pick up new stories that arrive as GitHub issues.

- The token comes from the environment and is passed to git through
  GIT_CONFIG_* environment variables: never on the command line, never in
  .git/config, never in logs.
- Every commit is scanned for secrets first and refused if one is found.
- Commits, pushes and issue polls are recorded in the ledger by the orchestrator.
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlparse

from factory.gateway import SECRET_PATTERNS

FACTORY_GIT_NAME = "software-factory"
FACTORY_GIT_EMAIL = "factory@software-factory.invalid"  # reserved TLD: cannot belong to anyone
ISSUES_SEEN = "issues-seen.json"


class RepoError(Exception):
    """A git or GitHub operation failed."""


class SecretInCommitError(RepoError):
    """The staged change contains something that looks like a secret."""


def auth_env(token: Optional[str], base: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Environment for git with an HTTPS auth header, without touching argv or config files."""
    env = dict(os.environ if base is None else base)
    env["GIT_TERMINAL_PROMPT"] = "0"
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env.update({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader",
                    "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}"})
    return env


def clone(url: str, dest: Path, *, token: Optional[str] = None, branch: str = "main") -> str:
    """Clone (before the run workspace exists). Returns redacted git output for the record."""
    dest = Path(dest)
    if dest.exists() and any(dest.iterdir()):
        raise RepoError(f"clone destination is not empty: {dest}")
    completed = subprocess.run(["git", "clone", "--branch", branch, url, str(dest)], capture_output=True,
                               text=True, env=auth_env(token), check=False)
    output = redact(completed.stdout + completed.stderr, token)
    if completed.returncode != 0:
        raise RepoError(f"git clone failed ({completed.returncode}): {output.strip()[:500]}")
    return output


def redact(text: str, *secrets: Optional[str]) -> str:
    for secret in secrets:
        if secret and len(secret) >= 4:
            text = text.replace(secret, "[REDACTED]")
    for pattern in SECRET_PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    return text


def forbidden_names(env: Optional[Mapping[str, str]] = None) -> List[str]:
    """Names that must never appear in public output (organiser, client).

    Supplied at runtime via FACTORY_FORBIDDEN_NAMES (comma-separated) so the
    names themselves are never written into this repository.
    """
    env = os.environ if env is None else env
    return [n.strip() for n in env.get("FACTORY_FORBIDDEN_NAMES", "").split(",") if n.strip()]


def contains_forbidden_name(text: str, env: Optional[Mapping[str, str]] = None) -> bool:
    lowered = text.lower()
    return any(name.lower() in lowered for name in forbidden_names(env))


def parse_github_remote(url: str) -> Tuple[str, str]:
    """owner, repo from https://github.com/o/r(.git) or git@github.com:o/r(.git)."""
    match = re.search(r"github\.com[/:]([^/]+)/([^/]+?)(?:\.git)?/?$", url)
    if not match:
        raise RepoError(f"not a GitHub repository URL: {url}")
    return match.group(1), match.group(2)


class ChallengeRepo:
    """Git operations inside the cloned challenge repo, executed and recorded by the orchestrator."""

    def __init__(self, orchestrator: Any, *, token: Optional[str] = None, branch: str = "main",
                 git_name: str = FACTORY_GIT_NAME, git_email: str = FACTORY_GIT_EMAIL,
                 api_url: str = "https://api.github.com",
                 http: Optional[Callable[[str, Mapping[str, str]], Tuple[int, bytes]]] = None) -> None:
        for value in (git_name, git_email):
            if contains_forbidden_name(value):
                raise RepoError("the factory's git identity must not contain a forbidden name")
        self.o = orchestrator
        self.root = Path(orchestrator.snapshot()["project_root"])
        self._token = token
        self.branch = branch
        self.git_name, self.git_email = git_name, git_email
        self.api_url = api_url.rstrip("/")
        self._http = http or _http_get

    # -- git ------------------------------------------------------------------

    def git(self, *args: str, role: str = "orchestrator", task_id: Optional[str] = None,
            auth: bool = False) -> Dict[str, Any]:
        argv = ["git", "-c", f"user.name={self.git_name}", "-c", f"user.email={self.git_email}", *args]
        env = auth_env(self._token if auth else None)
        return self.o.capture(role, argv, task_id=task_id, env=env)

    def _out(self, event: Mapping[str, Any]) -> str:
        return (self.o.evidence_root / event["evidence"][0]["path"]).read_text("utf-8", "replace")

    def _check(self, event: Mapping[str, Any], what: str) -> str:
        if event["payload"]["exit_code"] != 0:
            err = (self.o.evidence_root / event["evidence"][1]["path"]).read_text("utf-8", "replace")
            raise RepoError(f"{what} failed: {redact(err, self._token).strip()[:500]}")
        return self._out(event)

    def commit_all(self, message: str, *, role: str = "orchestrator", task_id: Optional[str] = None) -> Optional[str]:
        """Stage everything, refuse secrets, commit as the factory on behalf of ``role``.

        The orchestrator runs git itself; the role is named in the message and the
        ledger. factory-logs/ changes with every command, so the trail is always
        committed together with the work. Returns the sha (None only if truly empty).
        """
        run = lambda *args: self.git(*args, task_id=task_id)  # noqa: E731 - executed by the orchestrator
        self._check(run("add", "-A"), "git add")
        diff = self._check(run("diff", "--cached", "--no-color"), "git diff")
        if not diff.strip():
            return None
        if (self._token and self._token in diff) or any(p.search(diff) for p in SECRET_PATTERNS):
            self._check(run("reset", "-q"), "git reset")
            raise SecretInCommitError("staged change contains a secret-like value; commit refused")
        full = f"[{role.upper()}] {task_id or 'factory'}: {message}"
        self._check(run("commit", "-q", "-m", full), "git commit")
        sha = self._check(run("rev-parse", "HEAD"), "git rev-parse").strip()
        names = self._check(run("show", "--name-only", "--format=", sha), "git show").split()
        self.o.record("commit", actor=role, task_id=task_id,
                      payload={"sha": sha, "message": full, "paths": names, "author": self.git_name})
        return sha

    def push(self, *, role: str = "orchestrator") -> str:
        event = self.git("push", "origin", f"HEAD:{self.branch}", role=role, auth=True)
        if event["payload"]["exit_code"] != 0:
            self.o.record("failure", actor=role, payload={"kind": "push_failed", "branch": self.branch})
            self._check(event, "git push")
        sha = self._check(self.git("rev-parse", "HEAD", role=role), "git rev-parse").strip()
        self.o.record("tool_call", actor=role, payload={"kind": "pushed", "branch": self.branch, "sha": sha,
                                                        "argv": ["git", "push"], "exit_code": 0})
        return sha

    def remote_url(self) -> str:
        return self._check(self.git("remote", "get-url", "origin"), "git remote").strip()

    # -- issues (new stories) ------------------------------------------------------

    def new_issues(self) -> List[Dict[str, Any]]:
        """Open issues not seen before (pull requests excluded). Recorded as evidence."""
        owner, name = parse_github_remote(self.remote_url())
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                   "User-Agent": "hems-software-factory/1.0 (+https://github.com/Hems93/software-factory)"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        url = f"{self.api_url}/repos/{owner}/{name}/issues?state=open&per_page=100&sort=created&direction=asc"
        status, body = self._http(url, headers)
        if status != 200:
            self.o.record("failure", actor="orchestrator", payload={"kind": "issues_poll_failed", "status": status})
            raise RepoError(f"GitHub issues request returned {status}")
        issues = [i for i in json.loads(body.decode("utf-8")) if "pull_request" not in i]
        seen_path = self.o.ledger_path.parent / ISSUES_SEEN
        seen = set(json.loads(seen_path.read_text())) if seen_path.exists() else set()
        fresh = [{"number": i["number"], "title": i.get("title", ""), "body": i.get("body") or "",
                  "url": i.get("html_url", ""), "created_at": i.get("created_at", "")}
                 for i in issues if i["number"] not in seen]
        if fresh:
            record = self.o.evidence_root / "issues" / f"poll-{self.o.checkpoint().seq + 1:06d}.json"
            record.parent.mkdir(parents=True, exist_ok=True)
            record.write_text(redact(json.dumps(fresh, indent=2), self._token))
            self.o.record("tool_call", actor="orchestrator", evidence=[record],
                          payload={"kind": "new_issues", "numbers": [i["number"] for i in fresh]})
            seen_path.write_text(json.dumps(sorted(seen | {i["number"] for i in fresh})))
        return fresh


def _http_get(url: str, headers: Mapping[str, str]) -> Tuple[int, bytes]:
    request = urllib.request.Request(url, headers=dict(headers), method="GET")
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read() if exc.fp else b""
    except (urllib.error.URLError, OSError):
        return 0, b""
