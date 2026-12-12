"""Command line for the factory.

  python3 -m factory check                      # prove the machine is ready (before the reveal)
  python3 -m factory run --repo URL --problem FILE --workdir DIR
  python3 -m factory resume --workdir DIR       # after a restart: continues where it stopped
  python3 -m factory status --workdir DIR       # follow the job: stage, tasks, gates, usage
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from factory.gateway import GatewayConfig, GatewayError, usage_from_ledger
from factory.ledger import verify_ledger
from factory.orchestrator import STATE_FILE
from factory.runner import LOGS, FactoryRun, RunSettings, github_token
from factory.stack import find_executable, tool_env


def cmd_check(_: argparse.Namespace) -> int:
    """The organisers' 'prove before the reveal' list, as far as a machine check can tell."""
    ok = True

    def line(passed: bool, label: str, detail: str = "") -> None:
        nonlocal ok
        ok = ok and passed
        print(f"  [{'ok' if passed else '!!'}] {label}{(' — ' + detail) if detail else ''}")

    env = tool_env()
    def version(cmd):
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=30, check=False)
            return out.returncode == 0, (out.stdout or out.stderr).strip().splitlines()[0] if (out.stdout or out.stderr) else ""
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, type(exc).__name__
    print("Tools")
    for name, cmd in (("node", ["node", "-v"]), ("pnpm", ["pnpm", "-v"]), ("git", ["git", "--version"]),
                      ("docker", ["docker", "info", "--format", "{{.ServerVersion}}"])):
        passed, detail = version(cmd) if find_executable(name) else (False, "not installed")
        line(passed, name, detail)
    browsers = Path.home() / "Library" / "Caches" / "ms-playwright"
    line(browsers.is_dir() and any(browsers.glob("chromium*")), "Playwright Chromium", str(browsers))
    npmrc = Path.home() / ".npmrc"
    line(npmrc.is_file() and "_authToken" in npmrc.read_text(errors="ignore"), "private registry token in ~/.npmrc")
    print("Credentials (values never shown)")
    line(bool(github_token()), "GitHub token (GITHUB_TOKEN or `gh auth login`)")
    try:
        config = GatewayConfig.from_env()
        line(True, "model endpoint", f"{config.provider}, model {config.models['builder'][0]}")
    except GatewayError as exc:
        line(False, "model endpoint", str(exc))
    line(bool(os.environ.get("FACTORY_FLOOR_URL") and os.environ.get("FACTORY_FLOOR_TOKEN")),
         "Factory Floor reporting", "set FACTORY_FLOOR_URL and FACTORY_FLOOR_TOKEN on the day")
    line(bool(os.environ.get("FACTORY_FORBIDDEN_NAMES")), "forbidden names configured (organiser, client)")
    print("\nREADY" if ok else "\nNOT READY: fix the [!!] lines")
    return 0 if ok else 1


def _settings(args: argparse.Namespace) -> RunSettings:
    settings = RunSettings.from_env()
    if getattr(args, "repo_link", None):
        settings.links["repo"] = args.repo_link
    return settings


def cmd_run(args: argparse.Namespace) -> int:
    problem = Path(args.problem).read_text("utf-8")
    run = FactoryRun.start(repo_url=args.repo, problem=problem, workdir=Path(args.workdir),
                           config=GatewayConfig.from_env(), token=github_token(), settings=_settings(args))
    state = run.run()
    print(f"\nFinished: {state}. Trail: {Path(args.workdir) / 'repo' / LOGS}")
    return 0 if state == "DELIVERED" else 1


def cmd_resume(args: argparse.Namespace) -> int:
    run = FactoryRun.resume(Path(args.workdir), config=GatewayConfig.from_env(), token=github_token(),
                            settings=_settings(args))
    state = run.run()
    print(f"\nFinished: {state}")
    return 0 if state == "DELIVERED" else 1


def cmd_status(args: argparse.Namespace) -> int:
    logs = Path(args.workdir) / "repo" / LOGS
    state = json.loads((logs / STATE_FILE).read_text())
    print(f"run {state['run_id']}: {state['state']}")
    print("gates: " + ", ".join(f"{g}={r['status']}" for g, r in state["gates"].items()))
    print("tasks:")
    for tid, task in sorted(state["tasks"].items(), key=lambda kv: int(kv[0].split('-')[1])):
        print(f"  {tid:<5} {task['status']:<11} {task['owner']:<8} {task['phase']:<14} {task['title'][:60]}")
    print("model usage:")
    for model, usage in usage_from_ledger(logs / "ledger.jsonl").items():
        print(f"  {model}: {usage['calls']} calls, {usage['input_tokens']} in / {usage['output_tokens']} out")
    check = verify_ledger(logs / "ledger.jsonl", evidence_root=logs / "evidence")
    print(f"ledger: {'verified' if check.ok else 'INTEGRITY PROBLEM'} ({check.events_checked} events)")
    log = logs / "agent-log.txt"
    if log.is_file():
        print("last agent actions:")
        for row in log.read_text().splitlines()[-8:]:
            print("  " + row)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="python3 -m factory", description="Autonomous software factory")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="check this machine and settings before the reveal")
    run = sub.add_parser("run", help="start a job on a challenge repository")
    run.add_argument("--repo", required=True, help="challenge repository URL to clone")
    run.add_argument("--problem", required=True, help="file with the problem statement")
    run.add_argument("--workdir", required=True, help="empty folder for this job")
    run.add_argument("--repo-link", help="repository web link to show on the big screen")
    resume = sub.add_parser("resume", help="continue a job after a restart")
    resume.add_argument("--workdir", required=True)
    resume.add_argument("--repo-link")
    status = sub.add_parser("status", help="show where a job is")
    status.add_argument("--workdir", required=True)
    args = parser.parse_args()
    return {"check": cmd_check, "run": cmd_run, "resume": cmd_resume, "status": cmd_status}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
