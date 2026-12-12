"""One role invocation: ask the model for an action, execute it, feed back the result.

The model never touches files, processes or git. It proposes one JSON action per
turn; the role contract validates it (factory.roles); the orchestrator executes
it and records what actually happened. The session ends on a hand-off, on
rubric answers (reviewer), or at the turn limit.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

from factory.gateway import InvalidModelOutput, ModelCallFailed, ModelGateway, ModelRefused
from factory.orchestrator import Orchestrator, OrchestratorError
from factory.roles import Permissions, to_orchestrator_handoff
from factory.stack import tool_env

MAX_RESULT_CHARS = 12_000
KEEP_TURNS = 10  # most recent action/result pairs kept in the conversation


class HumanChannel:
    """How the factory asks a person (official rules: 'give it a clear way to reach you').

    Questions go to the terminal running the factory. Answers are typed there —
    a person never edits files or commits. Without a terminal (headless), the
    factory decides on purpose instead and records that it did.
    """

    def __init__(self, ask: Optional[Callable[[str], Optional[str]]] = None, *,
                 question_dir: Optional[Path] = None, wait_s: Optional[float] = None) -> None:
        self._ask = ask or self._default
        self.question_dir = Path(question_dir) if question_dir else None
        self.wait_s = wait_s if wait_s is not None else float(os.environ.get("FACTORY_QUESTION_WAIT_S", "600"))

    def _default(self, question: str) -> Optional[str]:
        if sys.stdin and sys.stdin.isatty():
            return self._terminal(question)
        if self.question_dir is not None:
            return self._via_app(question)
        return None

    def _via_app(self, question: str) -> Optional[str]:
        """Started from the app: the question is shown there (file outside the challenge repo)."""
        qfile, afile = self.question_dir / "question.json", self.question_dir / "answer.json"
        qid = f"Q-{int(time.time() * 1000)}"
        if afile.exists():
            afile.unlink()
        qfile.write_text(json.dumps({"id": qid, "question": question, "asked_at": time.time(),
                                     "wait_s": self.wait_s}), encoding="utf-8")
        deadline = time.monotonic() + self.wait_s
        try:
            while time.monotonic() < deadline:
                if afile.exists():
                    try:
                        data = json.loads(afile.read_text("utf-8"))
                    except ValueError:
                        data = {}
                    if data.get("id") == qid:
                        answer = str(data.get("answer", "")).strip()
                        return answer or None
                time.sleep(1.0)
            return None
        finally:
            for path in (qfile, afile):
                if path.exists():
                    path.unlink()

    @staticmethod
    def _terminal(question: str) -> Optional[str]:
        if not sys.stdin or not sys.stdin.isatty():
            return None
        print("\n" + "=" * 72 + "\nTHE FACTORY HAS A QUESTION\n" + "=" * 72 + f"\n{question}\n", flush=True)
        try:
            answer = input("Your answer (press Enter to let the factory decide): ").strip()
        except EOFError:
            return None
        return answer or None

    def ask(self, question: str) -> Optional[str]:
        return self._ask(question)


class AgentSession:
    def __init__(
        self,
        orchestrator: Orchestrator,
        gateway: ModelGateway,
        permissions: Permissions,
        context: Dict[str, Any],
        *,
        task_id: Optional[str] = None,
        human: Optional[HumanChannel] = None,
        baseline_ref: Optional[str] = None,
        on_human: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.o = orchestrator
        self.gateway = gateway
        self.permissions = permissions
        self.context = context
        self.role = context["role"]
        self.task_id = task_id
        self.human = human or HumanChannel()
        self.baseline_ref = baseline_ref
        self.on_human = on_human
        self.root = Path(orchestrator.snapshot()["project_root"])
        self.history: List[Dict[str, str]] = []
        self.handoff_counter = 0

    def run(self) -> Dict[str, Any]:
        """Returns {"status": "handoff"|"rubric_answers"|"turn_limit"|"model_failure", ...}."""
        for turn in range(self.context["limits"]["max_turns"]):
            try:
                action = self.gateway.request_action(self.context, self.permissions, task_id=self.task_id,
                                                     history=self.history[-2 * KEEP_TURNS:])
            except (InvalidModelOutput, ModelCallFailed, ModelRefused) as exc:
                return {"status": "model_failure", "error": str(exc)}
            result, outcome = self.execute(action)
            self.history += [{"role": "assistant", "content": json.dumps(action, ensure_ascii=False)},
                             {"role": "user", "content": result[:MAX_RESULT_CHARS]}]
            if outcome is not None:
                return outcome
        self.o.record("failure", actor=self.role, task_id=self.task_id,
                      payload={"kind": "turn_limit", "turns": self.context["limits"]["max_turns"]})
        return {"status": "turn_limit"}

    # -- execution of one validated action ------------------------------------------

    def execute(self, action: Mapping[str, Any]):
        kind = action["action"]
        try:
            return getattr(self, f"_do_{kind}")(action)
        except OrchestratorError as exc:
            return f"REFUSED by the orchestrator: {exc}", None

    def _do_read(self, action):
        path = action["path"]
        if action.get("ref") == "baseline" and self.baseline_ref:
            shown = subprocess.run(["git", "show", f"{self.baseline_ref}:{path}"], cwd=self.root,
                                   capture_output=True, text=True, check=False)
            return (shown.stdout if shown.returncode == 0 else f"not found at baseline: {path}"), None
        target = (self.root / path).resolve()
        if not str(target).startswith(str(self.root.resolve())):
            return "REFUSED: outside the project", None
        if target.is_dir():
            entries = sorted(p.name + ("/" if p.is_dir() else "") for p in target.iterdir()
                             if p.name not in (".git", "node_modules"))
            return f"directory {path}:\n" + "\n".join(entries[:500]), None
        if not target.is_file():
            return f"not found: {path}", None
        text = target.read_text("utf-8", errors="replace")
        suffix = "" if len(text) <= MAX_RESULT_CHARS else f"\n... [truncated, {len(text)} chars total]"
        return f"file {path}:\n{text[:MAX_RESULT_CHARS]}{suffix}", None

    def _do_write(self, action):
        target = self.root / action["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a" if action["mode"] == "append" else "w", encoding="utf-8") as handle:
            handle.write(action["content"])
        snapshot = (self.o.evidence_root / "writes" /
                    f"{self.o.checkpoint().seq + 1:06d}-{action['path'].replace('/', '__')}")
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        snapshot.write_bytes(target.read_bytes())
        event = self.o.record("tool_call", actor=self.role, task_id=self.task_id, evidence=[snapshot], payload={
            "kind": "file_write", "path": action["path"], "mode": action["mode"],
            "sha256": hashlib.sha256(target.read_bytes()).hexdigest()})
        ref = event["evidence"][0]["path"]
        return f"wrote {action['path']} ({action['mode']}). Evidence path: {ref}", None

    def _do_run(self, action):
        event = self.o.capture(self.role, action["argv"], task_id=self.task_id,
                               timeout=action.get("timeout_s", 600), env=tool_env())
        refs = [ref["path"] for ref in event["evidence"]]
        out = (self.o.evidence_root / refs[0]).read_text("utf-8", "replace")
        err = (self.o.evidence_root / refs[1]).read_text("utf-8", "replace")
        payload = event["payload"]
        return (f"exit code {payload['exit_code']}{' (' + payload['error'] + ')' if payload['error'] else ''}\n"
                f"evidence paths: {refs[0]} , {refs[1]}\n--- stdout (tail)\n{out[-6000:]}\n--- stderr (tail)\n"
                f"{err[-3000:]}"), None

    def _do_handoff(self, action):
        self.handoff_counter += 1
        handoff_id = f"H-{self.o.checkpoint().seq + 1:06d}-{self.role}"
        result = self.o.submit_handoff(self.role, to_orchestrator_handoff(action, context=self.context,
                                                                          handoff_id=handoff_id))
        if result["accepted"]:
            return "hand-off accepted", {"status": "handoff", "type": action["type"], "result": result}
        if self.o.task(self.task_id)["status"] != "IN_PROGRESS":  # attempt failed after repeated rejections
            return "hand-off rejected: " + "; ".join(result["errors"]), {
                "status": "handoff", "type": "rejected", "result": result}
        return "hand-off REJECTED, fix and resubmit:\n- " + "\n- ".join(result["errors"]), None

    def _do_plan(self, action):
        added = self.o.add_tasks(action["tasks"], actor="manager")
        return f"tasks added: {', '.join(added)}", None

    def _do_decision(self, action):
        self.o.record_decision(action["decision_id"], summary=action["summary"], actor=self.role)
        return f"{action['decision_id']} recorded", None

    def _do_escalate(self, action):
        question = (f"[{action['category']}] {action['blocker']}\nOptions:\n- " + "\n- ".join(action["options"])
                    + f"\nFactory recommends: {action['recommendation']}")
        answer = self.human.ask(question)
        if answer is None:
            self.o.record("tool_call", actor=self.role, task_id=self.task_id,
                          payload={"kind": "decided_without_human", "question": question[:2000],
                                   "chosen": action["recommendation"]})
            return ("No person answered. Proceed with your recommendation and record it as an "
                    "assumption: " + action["recommendation"]), None
        self.o.record("human_input", actor="human", task_id=self.task_id,
                      payload={"question": question[:2000], "answer": answer[:2000]})
        if self.on_human:
            self.on_human(f"Answered: {answer[:150]}")
        return f"The person answered: {answer}", None

    def _do_rubric_answers(self, action):
        return "answers received", {"status": "rubric_answers", "action": dict(action)}
