"""Machine and settings readiness (shared by `python3 -m factory check` and the app). Never returns secrets."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Dict, List

from factory.gateway import GatewayConfig, GatewayError
from factory.stack import find_executable, tool_env


def _version(cmd: List[str]) -> tuple:
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, env=tool_env(), timeout=30, check=False)
        text = (out.stdout or out.stderr).strip().splitlines()
        return out.returncode == 0, text[0] if text else ""
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, type(exc).__name__


def readiness() -> List[Dict[str, object]]:
    from factory.runner import github_token  # local import: runner imports much of the factory

    items: List[Dict[str, object]] = []

    def add(group: str, label: str, ok: bool, detail: str = "", fix: str = "") -> None:
        items.append({"group": group, "label": label, "ok": ok, "detail": detail, "fix": fix})

    for name, cmd, fix in (("node", ["node", "-v"], "install Node 22+"),
                           ("pnpm", ["pnpm", "-v"], "npm install -g pnpm@10"),
                           ("git", ["git", "--version"], "install git"),
                           ("docker", ["docker", "info", "--format", "{{.ServerVersion}}"],
                            "install Docker Desktop (Mac with Intel chip) and open it")):
        ok, detail = _version(cmd) if find_executable(name) else (False, "not installed")
        add("Tools", name, ok, detail, "" if ok else fix)
    browsers = Path.home() / "Library" / "Caches" / "ms-playwright"
    add("Tools", "Playwright Chromium", browsers.is_dir() and any(browsers.glob("chromium*")), "",
        "npx playwright install chromium")
    npmrc = Path.home() / ".npmrc"
    add("Credentials", "private registry token in ~/.npmrc",
        npmrc.is_file() and "_authToken" in npmrc.read_text(errors="ignore"), "",
        "sign in to the registry and add the token line to ~/.npmrc")
    add("Credentials", "GitHub login", bool(github_token()), "", "gh auth login")
    try:
        config = GatewayConfig.from_env()
        add("Credentials", "model endpoint", True, f"{config.provider} · {config.models['builder'][0]}")
    except GatewayError as exc:
        add("Credentials", "model endpoint", False, str(exc),
            "export FACTORY_LLM_BASE_URL, FACTORY_LLM_MODEL (and FACTORY_LLM_API_KEY) before starting")
    add("On the day", "Factory Floor reporting",
        bool(os.environ.get("FACTORY_FLOOR_URL") and os.environ.get("FACTORY_FLOOR_TOKEN")), "",
        "export FACTORY_FLOOR_URL and FACTORY_FLOOR_TOKEN (given at the reveal)")
    add("On the day", "forbidden names (organiser, client)", bool(os.environ.get("FACTORY_FORBIDDEN_NAMES")), "",
        "export FACTORY_FORBIDDEN_NAMES=name1,name2")
    return items
