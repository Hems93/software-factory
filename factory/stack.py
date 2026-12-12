"""Run the challenge app's stack: install, database, tests, types, build, browser.

Official rules: install and run the app (pnpm workspace, PostgreSQL in Docker),
run tests, types and build, test in a real browser, and make sure main works
from a fresh clone (install, reset the database, test, build).

Commands are discovered from the repo's own package.json scripts and compose
file — nothing about the challenge app is assumed — and each can be overridden
with FACTORY_CMD_<STEP> (e.g. FACTORY_CMD_DB_RESET="pnpm db:reset").
Every command is executed and recorded by the orchestrator; test counts are
parsed from the real output and recorded as ``test_run`` events.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

STEPS = ("install", "db_up", "db_reset", "test", "typecheck", "build", "e2e", "dev")
TEST_STEPS = ("test", "e2e")
SCRIPT_CANDIDATES = {
    "db_reset": ("db:reset", "db:setup", "reset:db", "reset-db", "db:fresh", "db:migrate"),
    "test": ("test",),
    "typecheck": ("typecheck", "type-check", "check-types", "types", "tsc"),
    "build": ("build",),
    "e2e": ("test:e2e", "e2e", "test:browser", "playwright"),
    "dev": ("dev", "start"),
}
COMPOSE_FILES = ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def find_executable(name: str) -> Optional[str]:
    """Find a tool, also in ~/.local/bin (where pnpm was installed without admin rights)."""
    return shutil.which(name) or shutil.which(name, path=str(Path.home() / ".local" / "bin"))


def tool_env(base: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """PATH with ~/.local/bin, and a user-owned npm cache if ~/.npm is not writable."""
    env = dict(os.environ if base is None else base)
    local_bin = str(Path.home() / ".local" / "bin")
    if local_bin not in env.get("PATH", "").split(os.pathsep):
        env["PATH"] = local_bin + os.pathsep + env.get("PATH", "")
    npm_dir = Path.home() / ".npm"
    if npm_dir.exists() and not os.access(npm_dir, os.W_OK):
        env.setdefault("npm_config_cache", str(Path.home() / ".npm-user-cache"))
    env.setdefault("CI", "1")  # non-interactive tools, no watch mode
    return env


@dataclass
class StackCommands:
    commands: Dict[str, Optional[List[str]]] = field(default_factory=dict)

    def get(self, step: str) -> Optional[List[str]]:
        return self.commands.get(step)

    def describe(self) -> Dict[str, Optional[str]]:
        return {step: shlex.join(cmd) if cmd else None for step, cmd in self.commands.items()}


def discover(root: Path, env: Optional[Mapping[str, str]] = None) -> StackCommands:
    """Read the repo's package.json scripts and compose file; apply FACTORY_CMD_* overrides."""
    env = os.environ if env is None else env
    root = Path(root)
    pm = shlex.split(env.get("FACTORY_PACKAGE_MANAGER", "pnpm"))
    scripts: Dict[str, str] = {}
    package = root / "package.json"
    if package.is_file():
        try:
            scripts = json.loads(package.read_text("utf-8")).get("scripts", {}) or {}
        except ValueError:
            scripts = {}
    commands: Dict[str, Optional[List[str]]] = {}
    if package.is_file():
        lockfile = (root / "pnpm-lock.yaml").is_file()
        commands["install"] = pm + (["install", "--frozen-lockfile"] if lockfile else ["install"])
    else:
        commands["install"] = None
    compose = next((name for name in COMPOSE_FILES if (root / name).is_file()), None)
    commands["db_up"] = ["docker", "compose", "-f", compose, "up", "-d", "--wait"] if compose else None
    for step, names in SCRIPT_CANDIDATES.items():
        found = next((name for name in names if name in scripts), None)
        commands[step] = pm + ["run", found] if found else None
    for step in STEPS:
        override = env.get(f"FACTORY_CMD_{step.upper()}")
        if override is not None:
            commands[step] = shlex.split(override) or None
    return StackCommands(commands)


def parse_test_counts(output: str) -> Optional[Dict[str, int]]:
    """Counts from Vitest/Jest-style 'Tests  41 passed | 3 failed (44)' or Playwright '5 passed' lines.

    Returns None when the output contains no recognisable summary: unknown is
    recorded as unknown, never guessed.
    """
    text = ANSI.sub("", output)
    totals = {"passed": 0, "failed": 0, "skipped": 0}
    found = False
    for line in text.splitlines():
        match = re.match(r"^\s*Tests:?\s+(.*)$", line)
        if match:
            for count, kind in re.findall(r"(\d+)\s+(passed|failed|skipped|todo)", match.group(1)):
                totals["skipped" if kind == "todo" else kind] += int(count)
                found = True
            continue
        match = re.match(r"^\s*(\d+)\s+(passed|failed|flaky|skipped)\b", line)
        if match:
            kind = {"flaky": "failed"}.get(match.group(2), match.group(2))
            totals[kind] += int(match.group(1))
            found = True
    return totals if found else None


@dataclass
class StepResult:
    step: str
    ok: bool
    exit_code: Optional[int]
    skipped: bool = False
    counts: Optional[Dict[str, int]] = None
    evidence: List[str] = field(default_factory=list)


class StackRunner:
    """Executes stack steps through the orchestrator, recording every result."""

    def __init__(self, orchestrator: Any, commands: Optional[StackCommands] = None, *,
                 env: Optional[Mapping[str, str]] = None, timeouts: Optional[Mapping[str, float]] = None) -> None:
        self.o = orchestrator
        self.root = Path(orchestrator.snapshot()["project_root"])
        self.commands = commands or discover(self.root)
        self.env = tool_env(env)
        self.timeouts = {"install": 900, "db_up": 300, "db_reset": 300, "test": 900, "typecheck": 600,
                         "build": 900, "e2e": 1200, **(timeouts or {})}
        self._services: Dict[str, subprocess.Popen] = {}

    def run_step(self, step: str, *, role: str = "orchestrator", task_id: Optional[str] = None,
                 cwd: Optional[Path] = None) -> StepResult:
        argv = self.commands.get(step)
        if not argv:
            return StepResult(step, ok=True, exit_code=None, skipped=True)
        event = self.o.capture(role, argv, task_id=task_id, timeout=self.timeouts.get(step, 900),
                               env=self.env, cwd=cwd or self.root)
        refs = [ref["path"] for ref in event["evidence"]]
        exit_code = event["payload"]["exit_code"]
        result = StepResult(step, ok=exit_code == 0, exit_code=exit_code, evidence=refs)
        if step in TEST_STEPS:
            output = "\n".join((self.o.evidence_root / ref).read_text("utf-8", "replace") for ref in refs)
            result.counts = parse_test_counts(output)
            payload: Dict[str, Any] = {"step": step, "command": argv, "exit_code": exit_code,
                                       "cwd": str(cwd or self.root)}
            if result.counts is not None:
                payload.update(result.counts)
            else:
                payload["counts"] = "unavailable"
            self.o.record("test_run", actor=role, task_id=task_id, payload=payload,
                          evidence=[self.o.evidence_root / ref for ref in refs])
        return result

    def verify(self, *, role: str = "orchestrator", task_id: Optional[str] = None,
               steps: Sequence[str] = ("install", "db_up", "db_reset", "test", "typecheck", "build"),
               cwd: Optional[Path] = None) -> List[StepResult]:
        """Run the steps in order; stop at the first failure (later steps would be meaningless)."""
        results = []
        for step in steps:
            result = self.run_step(step, role=role, task_id=task_id, cwd=cwd)
            results.append(result)
            if not result.ok:
                break
        return results

    # -- long-running services (dev server) ---------------------------------------

    def start_service(self, name: str, argv: Optional[Sequence[str]] = None, *, url: Optional[str] = None,
                      wait_s: float = 120.0) -> bool:
        """Start a background process (default: the 'dev' script), wait until url answers."""
        argv = list(argv or self.commands.get("dev") or [])
        if not argv:
            return False
        if name in self._services:
            raise RuntimeError(f"service {name} already running")
        log = self.o.evidence_root / "services" / f"{name}-{self.o.checkpoint().seq + 1:06d}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        handle = log.open("ab")
        process = subprocess.Popen(argv, cwd=self.root, env=self.env, stdout=handle, stderr=subprocess.STDOUT,
                                   start_new_session=True)
        handle.close()
        self._services[name] = process
        ready = wait_for_url(url, wait_s, process) if url else process.poll() is None
        self.o.record("tool_call", actor="orchestrator", payload={
            "kind": "service_started", "name": name, "argv": argv, "pid": process.pid, "url": url,
            "ready": ready, "exit_code": process.poll()}, evidence=[log])
        return ready

    def stop_services(self) -> None:
        for name, process in list(self._services.items()):
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                    process.wait(timeout=15)
                except (ProcessLookupError, subprocess.TimeoutExpired):
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            self.o.record("tool_call", actor="orchestrator",
                          payload={"kind": "service_stopped", "name": name, "exit_code": process.poll()})
            del self._services[name]

    # -- browser ---------------------------------------------------------------------

    def screenshot(self, url: str, name: str = "page", *, role: str = "tester",
                   task_id: Optional[str] = None) -> Optional[Path]:
        """Open the page in real Chromium (Playwright) and keep a screenshot as evidence."""
        out = self.o.evidence_root / "screenshots" / f"{name}-{self.o.checkpoint().seq + 1:06d}.png"
        out.parent.mkdir(parents=True, exist_ok=True)
        playwright = shlex.split(os.environ.get("FACTORY_PLAYWRIGHT_CMD", "npx -y playwright"))
        event = self.o.capture(role, playwright + ["screenshot", "--full-page", "--wait-for-timeout", "1500",
                                                    url, str(out)], task_id=task_id, timeout=180, env=self.env)
        if event["payload"]["exit_code"] != 0 or not out.is_file():
            return None
        self.o.record("tool_call", actor=role, task_id=task_id,
                      payload={"kind": "screenshot", "url": url, "exit_code": 0}, evidence=[out])
        return out

    # -- fresh clone (rule: main must work from a fresh clone) ---------------------------

    def fresh_clone_check(self, *, token: Optional[str] = None,
                          steps: Sequence[str] = ("install", "db_reset", "test", "build")) -> List[StepResult]:
        """Clone the pushed main into a temporary folder and run install/reset/test/build there."""
        from factory.repo import clone  # local import: repo depends on gateway, not on stack

        remote = subprocess.run(["git", "remote", "get-url", "origin"], cwd=self.root, capture_output=True,
                                text=True, check=False).stdout.strip()
        with tempfile.TemporaryDirectory(prefix="fresh-clone-") as tmp:
            target = Path(tmp) / "repo"
            clone(remote, target, token=token)
            results = self.verify(steps=steps, cwd=target)
        self.o.record("tool_call", actor="orchestrator", payload={
            "kind": "fresh_clone_check", "steps": [r.step for r in results],
            "ok": all(r.ok for r in results), "exit_codes": [r.exit_code for r in results]})
        return results


def wait_for_url(url: str, timeout_s: float, process: Optional[subprocess.Popen] = None) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(url, timeout=3) as response:
                if response.status < 500:
                    return True
        except urllib.error.HTTPError as exc:
            if exc.code < 500:
                return True
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(0.5)
    return False
