"""Command line for the factory.

  python3 -m factory check                      # prove the machine is ready (before the reveal)
  python3 -m factory run --repo URL --problem FILE --workdir DIR
  python3 -m factory resume --workdir DIR       # after a restart: continues where it stopped
  python3 -m factory status --workdir DIR       # follow the job: stage, tasks, gates, usage
  python3 -m factory app                        # Hems Factory app: http://127.0.0.1:8770
  python3 -m factory dashboard --workdir DIR    # live dashboard: http://127.0.0.1:8765
  python3 -m factory ping-model                 # prove the free/open model answers
  python3 -m factory report-test                # prove big-screen reporting (stages + heartbeat)
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Optional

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


def cmd_app(args: argparse.Namespace) -> int:
    from factory.app import serve as serve_app

    serve_app(Path(args.jobs_root), port=args.port)
    return 0


def cmd_dashboard(args: argparse.Namespace) -> int:
    from factory.dashboard import serve

    serve(Path(args.workdir) / "repo" / LOGS, port=args.port)
    return 0


def cmd_ping_model(args: argparse.Namespace) -> int:
    """Prove the configured free/open model answers (one real call, recorded in a scratch ledger)."""
    import tempfile

    from factory.gateway import GatewayError, ModelGateway
    from factory.ledger import LedgerWriter, issue_orchestrator_authority

    try:
        config = GatewayConfig.from_env()
    except GatewayError as exc:
        print(f"!! {exc}")
        return 1
    role = args.role
    with tempfile.TemporaryDirectory(prefix="factory-ping-") as tmp:
        writer = LedgerWriter(Path(tmp) / "ledger.jsonl", run_id="ping", evidence_root=Path(tmp) / "evidence",
                              authority=issue_orchestrator_authority())
        try:
            result = ModelGateway(config, writer).chat(role, [
                {"role": "system", "content": "Reply with exactly one JSON object and nothing else."},
                {"role": "user", "content": 'Reply with {"action": "read", "path": "README.md"}'}])
        except GatewayError as exc:
            print(f"!! model call failed: {exc}")
            return 1
        finally:
            writer.close()
    usage = result.usage
    print(f"ok  provider {config.provider}, model {result.model} (reported: {result.reported_model or 'not reported'})")
    print(f"    {result.latency_ms:.0f} ms, tokens in/out {usage['tokens_in']}/{usage['tokens_out']}")
    print(f"    reply: {result.content.strip()[:200]}")
    return 0


def cmd_report_test(args: argparse.Namespace) -> int:
    """Prove Factory Floor reporting: stages + heartbeat (and done only with --with-done)."""
    import tempfile

    from factory.reporter import STAGES, FactoryFloorReporter

    snapshot = {"stage": STAGES[0], "status": "working", "now": "Reporting test before the reveal"}
    with tempfile.TemporaryDirectory(prefix="factory-report-") as tmp:
        reporter = FactoryFloorReporter.from_env(lambda: dict(snapshot), Path(tmp))
        if not reporter.enabled:
            print("!! set FACTORY_FLOOR_URL and FACTORY_FLOOR_TOKEN first")
            return 1
        results = [("pipeline", reporter.send({"type": "pipeline", "stages": STAGES, **snapshot})),
                   ("heartbeat", reporter.heartbeat())]
        if args.with_done:
            results.append(("done", reporter.done("Reporting test before the reveal", attempts=1)))
        log = (Path(tmp) / "reporter-log.txt").read_text()
    for name, ok in results:
        print(f"{'ok' if ok else '!!'}  {name}")
    print(log.strip())
    return 0 if all(ok for _, ok in results) else 1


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


def load_private_settings(path: Optional[Path] = None) -> int:
    """Load KEY=VALUE lines from a private file outside the repo; real environment variables win.

    Default ~/.factory-env; FACTORY_SETTINGS_FILE overrides the location (tests point it at nothing).
    """
    path = path or Path(os.environ.get("FACTORY_SETTINGS_FILE", str(Path.home() / ".factory-env")))
    if not path.is_file():
        return 0
    loaded = 0
    for line in path.read_text("utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.split(" #", 1)[0].strip()
        if key.startswith("FACTORY_") and value and key not in os.environ:
            os.environ[key] = value
            loaded += 1
    return loaded


def main() -> int:
    load_private_settings()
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
    app = sub.add_parser("app", help="Hems Factory app: readiness, start jobs, watch agents, answer questions")
    app.add_argument("--jobs-root", default=str(Path.home() / "factory-jobs"))
    app.add_argument("--port", type=int, default=8770)
    dash = sub.add_parser("dashboard", help="live local dashboard of a job (read-only)")
    dash.add_argument("--workdir", required=True)
    dash.add_argument("--port", type=int, default=8765)
    ping = sub.add_parser("ping-model", help="one real call to the configured model")
    ping.add_argument("--role", default="builder", choices=["manager", "builder", "tester", "reviewer"])
    report = sub.add_parser("report-test", help="send stages and a heartbeat to Factory Floor")
    report.add_argument("--with-done", action="store_true",
                        help="also send done (careful: a real done sets your finish time)")
    args = parser.parse_args()
    return {"check": cmd_check, "run": cmd_run, "resume": cmd_resume, "status": cmd_status,
            "dashboard": cmd_dashboard, "app": cmd_app, "ping-model": cmd_ping_model,
            "report-test": cmd_report_test}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
