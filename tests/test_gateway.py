"""Tests for the model gateway (factory/gateway.py) against a local fake server.

No real model or network beyond 127.0.0.1 is used, and no real credentials exist.
"""

from __future__ import annotations

import json
import socket
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from factory.gateway import (
    AGENT_LOG,
    GatewayConfig,
    GatewayError,
    InvalidModelOutput,
    ModelCallFailed,
    ModelRefused,
    ModelGateway,
    build_messages,
    usage_from_ledger,
)
from factory.ledger import LedgerWriter, issue_orchestrator_authority, verify_ledger
from factory.orchestrator import Orchestrator
from factory.roles import PathPolicy, Permissions, build_context

FAKE_KEY = "test-key-not-a-real-secret-123456"
ROLES = ("manager", "builder", "tester", "reviewer")


def completion(content, *, usage=True, model="open-model-a"):
    body = {"id": "x", "object": "chat.completion", "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}]}
    if usage:
        body["usage"] = {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150}
    return body


class FakeServer:
    """Answers POST /v1/chat/completions from a scripted queue; records every request."""

    def __init__(self):
        self.script = []
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                outer.requests.append({"path": self.path, "headers": dict(self.headers),
                                       "body": json.loads(self.rfile.read(length))})
                step = outer.script.pop(0) if outer.script else (200, completion('{"action":"read","path":"src/a.py"}'), {})
                status, body, headers = step
                if status == "sleep":
                    time.sleep(body)
                    status, body, headers = 200, completion("{}"), {}
                data = json.dumps(body).encode() if not isinstance(body, bytes) else body
                try:
                    self.send_response(status)
                    for key, value in headers.items():
                        self.send_header(key, value)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class GatewayTestCase(unittest.TestCase):
    def setUp(self):
        self.server = FakeServer()
        self.addCleanup(self.server.close)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.writer = LedgerWriter(self.root / "factory-logs" / "ledger.jsonl", run_id="run-gw",
                                   evidence_root=self.root / "factory-logs" / "evidence",
                                   authority=issue_orchestrator_authority())
        self.addCleanup(self.writer.close)
        self.sleeps = []

    def config(self, **overrides):
        values = dict(base_url=self.server.url, api_key=FAKE_KEY,
                      models={role: ("open-model-a", "open-model-b") for role in ROLES},
                      allowed=frozenset({"open-model-a", "open-model-b"}), max_retries=2, backoff_s=1.0,
                      timeout_s=5.0)
        values.update(overrides)
        return GatewayConfig(**values)

    def gateway(self, **overrides):
        return ModelGateway(self.config(**overrides), self.writer, sleep=self.sleeps.append)

    def events(self):
        return [json.loads(line) for line in self.writer.path.read_text().splitlines()]

    def all_written_bytes(self):
        return b"".join(p.read_bytes() for p in (self.root / "factory-logs").rglob("*") if p.is_file())


# ---------------------------------------------------------------------------
# Calls, ledger records and logs
# ---------------------------------------------------------------------------


class CallTests(GatewayTestCase):
    def test_successful_call_is_recorded_with_reported_usage(self):
        result = self.gateway().chat("builder", [{"role": "user", "content": "hello"}], task_id="T-1")
        self.assertEqual(result.content, '{"action":"read","path":"src/a.py"}')
        event = self.events()[-1]
        self.assertEqual(event["type"], "model_call")
        self.assertEqual(event["actor"], "builder")
        self.assertEqual(event["task_id"], "T-1")
        payload = event["payload"]
        self.assertEqual((payload["model"], payload["tokens_in"], payload["tokens_out"]), ("open-model-a", 120, 30))
        self.assertEqual(payload["provider"], "127.0.0.1")
        self.assertEqual(payload["usage_source"], "provider_reported")
        self.assertEqual(payload["cost"], "unavailable")  # no price table: never invented
        self.assertTrue(verify_ledger(self.writer.path, evidence_root=self.writer.evidence_root).ok)

    def test_request_is_openai_compatible(self):
        self.gateway(json_mode=True, max_tokens=500).chat("tester", [{"role": "user", "content": "hi"}])
        request = self.server.requests[0]
        self.assertEqual(request["path"], "/v1/chat/completions")
        self.assertEqual(request["headers"]["Authorization"], f"Bearer {FAKE_KEY}")
        self.assertEqual(request["body"]["model"], "open-model-a")
        self.assertEqual(request["body"]["messages"], [{"role": "user", "content": "hi"}])
        self.assertEqual(request["body"]["response_format"], {"type": "json_object"})
        self.assertEqual(request["body"]["max_tokens"], 500)

    def test_no_key_means_no_authorization_header(self):
        self.gateway(api_key="").chat("tester", [{"role": "user", "content": "hi"}])
        self.assertNotIn("Authorization", self.server.requests[0]["headers"])

    def test_missing_usage_is_recorded_as_unavailable(self):
        self.server.script.append((200, completion("{}", usage=False), {}))
        self.gateway().chat("manager", [{"role": "user", "content": "x"}])
        payload = self.events()[-1]["payload"]
        self.assertEqual((payload["tokens_in"], payload["tokens_out"], payload["usage_source"]),
                         ("unavailable", "unavailable", "unavailable"))

    def test_prompt_and_response_are_saved_as_evidence_and_logged(self):
        self.gateway().chat("builder", [{"role": "user", "content": "implement the save button"}], task_id="T-2")
        ref = self.events()[-1]["evidence"][0]["path"]
        record = json.loads((self.writer.evidence_root / ref).read_text())
        self.assertEqual(record["request"]["messages"][0]["content"], "implement the save button")
        self.assertEqual(record["response"]["choices"][0]["message"]["content"], '{"action":"read","path":"src/a.py"}')
        log = (self.writer.path.parent / AGENT_LOG).read_text()
        self.assertIn("| builder  | T-2    | open-model-a | ok | ", log)
        self.assertIn("tokens in/out 120/30", log)
        self.assertIn(ref, log)

    def test_api_key_and_secret_like_tokens_never_stored(self):
        secret_in_prompt = "ghp_" + "A" * 36
        self.server.script.append((200, completion(f"echo {FAKE_KEY} and {secret_in_prompt}"), {}))
        self.gateway().chat("builder", [{"role": "user", "content": f"token is {secret_in_prompt} key {FAKE_KEY}"}])
        self.server.script.append((500, {"error": f"bad key {FAKE_KEY}"}, {}))
        self.server.script.extend([(500, {}, {})] * 2)
        with self.assertRaises(ModelCallFailed):
            self.gateway().chat("builder", [{"role": "user", "content": FAKE_KEY}])
        written = self.all_written_bytes()
        self.assertNotIn(FAKE_KEY.encode(), written)
        self.assertNotIn(secret_in_prompt.encode(), written)
        self.assertIn(b"[REDACTED]", written)
        self.assertNotIn(FAKE_KEY, repr(self.config()))


# ---------------------------------------------------------------------------
# Forbidden and non-allow-listed models
# ---------------------------------------------------------------------------


class RefusalTests(GatewayTestCase):
    def test_forbidden_models_cannot_even_be_configured(self):
        for name in ("claude-sonnet-x", "Claude-3", "opus-large", "my-OPUS-model"):
            with self.subTest(name=name), self.assertRaises(ModelRefused):
                self.config(models={role: (name,) for role in ROLES}, allowed=frozenset({name}))

    def test_models_outside_the_allowlist_cannot_be_configured(self):
        with self.assertRaises(ModelRefused):
            self.config(models={role: ("open-model-a", "unlisted") for role in ROLES})

    def test_forbidden_or_unlisted_model_refused_at_call_time_without_any_request(self):
        gateway = self.gateway()
        for name in ("claude-anything", "unlisted-model"):
            with self.subTest(name=name), self.assertRaises(ModelRefused):
                gateway.chat("builder", [{"role": "user", "content": "x"}], model=name)
        self.assertEqual(self.server.requests, [])
        refusals = [e for e in self.events() if e["type"] == "failure"]
        self.assertEqual([e["payload"]["model"] for e in refusals], ["claude-anything", "unlisted-model"])
        self.assertTrue(all(e["payload"]["kind"] == "model_refused" for e in refusals))
        self.assertIn("forbidden", refusals[0]["payload"]["reason"])
        self.assertIn("not on the allowlist", refusals[1]["payload"]["reason"])
        self.assertIn("refused", (self.writer.path.parent / AGENT_LOG).read_text())

    def test_forbidden_model_refused_even_if_it_reached_the_allowlist(self):
        config = self.config()
        object.__setattr__(config, "allowed", config.allowed | {"claude-smuggled"})  # simulate tampering
        with self.assertRaises(ModelRefused):
            ModelGateway(config, self.writer).chat("builder", [{"role": "user", "content": "x"}],
                                                   model="claude-smuggled")
        self.assertEqual(self.server.requests, [])
        self.assertIn("forbidden", self.events()[-1]["payload"]["reason"])

    def test_provider_answering_with_a_forbidden_model_is_refused(self):
        self.server.script.append((200, completion("{}", model="claude-hidden-route"), {}))
        with self.assertRaises(ModelRefused):
            self.gateway().chat("builder", [{"role": "user", "content": "x"}])
        self.assertFalse([e for e in self.events() if e["type"] == "model_call"])
        self.assertEqual(self.events()[-1]["payload"]["kind"], "model_refused")


# ---------------------------------------------------------------------------
# Rate limits, retries and timeouts
# ---------------------------------------------------------------------------


class RetryTests(GatewayTestCase):
    def test_429_is_retried_honouring_retry_after(self):
        self.server.script.extend([(429, {"error": "slow down"}, {"Retry-After": "7"}),
                                   (429, {"error": "slow down"}, {})])
        result = self.gateway().chat("tester", [{"role": "user", "content": "x"}])
        self.assertEqual(len(self.server.requests), 3)
        self.assertEqual(self.sleeps, [7.0, 2.0])  # Retry-After, then exponential backoff
        self.assertTrue(result.content)

    def test_gives_up_at_the_retry_limit_and_records_every_attempt(self):
        self.server.script.extend([(429, {}, {})] * 5)
        with self.assertRaises(ModelCallFailed):
            self.gateway().chat("tester", [{"role": "user", "content": "x"}])
        self.assertEqual(len(self.server.requests), 3)  # 1 + max_retries(2)
        failure = self.events()[-1]
        self.assertEqual(failure["payload"]["kind"], "model_call_failed")
        self.assertEqual([a["status"] for a in failure["payload"]["attempts"]], [429, 429, 429])
        self.assertFalse([e for e in self.events() if e["type"] == "model_call"])

    def test_client_errors_are_not_retried(self):
        self.server.script.append((400, {"error": "bad request"}, {}))
        with self.assertRaises(ModelCallFailed):
            self.gateway().chat("tester", [{"role": "user", "content": "x"}])
        self.assertEqual(len(self.server.requests), 1)

    def test_timeouts_are_retried_then_reported(self):
        self.server.script.extend([("sleep", 1.0, {})] * 3)
        with self.assertRaises(ModelCallFailed):
            self.gateway(timeout_s=0.2).chat("tester", [{"role": "user", "content": "x"}])
        attempts = self.events()[-1]["payload"]["attempts"]
        self.assertEqual(len(attempts), 3)
        self.assertTrue(all(a["status"] is None and "timed out" in a["error"].lower() for a in attempts), attempts)

    def test_unreachable_endpoint_is_reported(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        with self.assertRaises(ModelCallFailed):
            self.gateway(base_url=f"http://127.0.0.1:{port}/v1", max_retries=1).chat(
                "tester", [{"role": "user", "content": "x"}])
        self.assertIn("Error", self.events()[-1]["payload"]["attempts"][0]["error"])

    def test_malformed_provider_response_is_not_retried(self):
        self.server.script.append((200, b"not json", {}))
        with self.assertRaises(ModelCallFailed):
            self.gateway().chat("tester", [{"role": "user", "content": "x"}])
        self.assertEqual(len(self.server.requests), 1)

    def test_minimum_interval_between_calls(self):
        gateway = self.gateway(min_interval_s=30.0)
        gateway.chat("tester", [{"role": "user", "content": "1"}])
        gateway.chat("tester", [{"role": "user", "content": "2"}])
        self.assertEqual(len(self.sleeps), 1)
        self.assertGreater(self.sleeps[0], 29.0)


# ---------------------------------------------------------------------------
# Validated role actions and fallback
# ---------------------------------------------------------------------------


class ActionTests(GatewayTestCase):
    def context(self):
        permissions = Permissions("builder", PathPolicy(source=("src/*",), tests=("tests/*",)))
        context = build_context("builder", run_id="run-gw", stage="BUILDING", permissions=permissions, max_turns=5,
                                task={"id": "T-1", "title": "save", "phase": "BUILDING", "depends_on": [],
                                      "write_paths": ["src"], "acceptance_criteria": [{"id": "AC-1", "text": "saves"}]},
                                assignment={"kind": "assignment", "id": "A-00001"})
        return context, permissions

    def test_valid_action_is_returned(self):
        context, permissions = self.context()
        action = self.gateway().request_action(context, permissions, task_id="T-1")
        self.assertEqual(action, {"action": "read", "path": "src/a.py"})
        system = self.server.requests[0]["body"]["messages"][0]["content"]
        self.assertIn("Builder — role brief", system)
        self.assertIn("role_output/1", system)

    def test_invalid_reply_is_retried_with_the_errors_attached(self):
        context, permissions = self.context()
        self.server.script.extend([(200, completion("Sure! here you go"), {}),
                                   (200, completion('{"action":"read","path":"src/b.py"}'), {})])
        action = self.gateway().request_action(context, permissions)
        self.assertEqual(action["path"], "src/b.py")
        second = self.server.requests[1]["body"]
        self.assertEqual(second["model"], "open-model-a")
        self.assertIn("was rejected by the orchestrator", second["messages"][-1]["content"])

    def test_falls_back_to_the_next_allowed_model(self):
        context, permissions = self.context()
        self.server.script.extend([(200, completion('{"action":"write","path":"tests/x.py","mode":"overwrite","content":""}'), {}),
                                   (200, completion("still not json"), {}),
                                   (200, completion('{"action":"read","path":"src/c.py"}'), {})])
        action = self.gateway().request_action(context, permissions)
        self.assertEqual(action["path"], "src/c.py")
        self.assertEqual([r["body"]["model"] for r in self.server.requests],
                         ["open-model-a", "open-model-a", "open-model-b"])

    def test_gives_up_and_records_when_no_valid_output(self):
        context, permissions = self.context()
        self.server.script.extend([(200, completion("nope"), {})] * 3)
        with self.assertRaises(InvalidModelOutput):
            self.gateway().request_action(context, permissions)
        failure = self.events()[-1]
        self.assertEqual(failure["payload"]["kind"], "invalid_model_output")
        self.assertEqual(failure["payload"]["models_tried"], ["open-model-a", "open-model-a", "open-model-b"])

    def test_brief_is_not_duplicated_into_the_user_message(self):
        context, _ = self.context()
        system, user = build_messages(context)
        self.assertNotIn('"brief"', user["content"])
        self.assertEqual(json.loads(user["content"])["role"], "builder")


# ---------------------------------------------------------------------------
# Configuration from the environment and usage totals
# ---------------------------------------------------------------------------


class ConfigAndUsageTests(GatewayTestCase):
    def test_from_env_one_line_switch(self):
        env = {"FACTORY_LLM_BASE_URL": "http://localhost:8000/v1", "FACTORY_LLM_MODEL": "open-model-a",
               "FACTORY_LLM_API_KEY": FAKE_KEY, "FACTORY_LLM_FALLBACK_MODELS": "open-model-b",
               "FACTORY_LLM_MODEL_REVIEWER": "open-model-c", "FACTORY_LLM_MAX_RETRIES": "1"}
        config = GatewayConfig.from_env(env)
        self.assertEqual(config.models["builder"], ("open-model-a", "open-model-b"))
        self.assertEqual(config.models["reviewer"], ("open-model-c", "open-model-b"))
        self.assertEqual(config.allowed, {"open-model-a", "open-model-b", "open-model-c"})
        self.assertEqual(config.max_retries, 1)
        switched = GatewayConfig.from_env(dict(env, FACTORY_LLM_MODEL="open-model-z"))
        self.assertEqual(switched.models["builder"][0], "open-model-z")

    def test_from_env_rejects_missing_or_forbidden_settings(self):
        with self.assertRaises(GatewayError):
            GatewayConfig.from_env({})
        with self.assertRaises(ModelRefused):
            GatewayConfig.from_env({"FACTORY_LLM_BASE_URL": "http://x/v1", "FACTORY_LLM_MODEL": "claude-y"})
        with self.assertRaises(ModelRefused):
            GatewayConfig.from_env({"FACTORY_LLM_BASE_URL": "http://x/v1", "FACTORY_LLM_MODEL": "a",
                                    "FACTORY_LLM_ALLOWED_MODELS": "b"})
        with self.assertRaises(GatewayError):
            GatewayConfig.from_env({"FACTORY_LLM_BASE_URL": "ftp://x", "FACTORY_LLM_MODEL": "a"})

    def test_usage_totals_are_running_and_survive_restart(self):
        gateway = self.gateway()
        gateway.chat("builder", [{"role": "user", "content": "1"}])
        gateway.chat("tester", [{"role": "user", "content": "2"}])
        self.server.script.append((200, completion("{}", usage=False), {}))
        gateway.chat("tester", [{"role": "user", "content": "3"}])
        expected = {"open-model-a": {"calls": 3, "input_tokens": 240, "output_tokens": 60, "calls_without_usage": 1}}
        self.assertEqual(gateway.usage_totals(), expected)
        self.writer.close()
        self.assertEqual(usage_from_ledger(self.writer.path), expected)

    def test_gateway_refuses_anything_but_the_orchestrator_writer(self):
        with self.assertRaises(GatewayError):
            ModelGateway(self.config(), writer=object())  # type: ignore[arg-type]


class OrchestratorIntegrationTests(unittest.TestCase):
    def test_gateway_records_into_the_run_ledger(self):
        server = FakeServer()
        self.addCleanup(server.close)
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "project"
            project.mkdir()
            o = Orchestrator.create(Path(tmp) / "factory-logs", run_id="run-int", project_root=project)
            config = GatewayConfig(base_url=server.url, api_key=FAKE_KEY,
                                   models={role: ("open-model-a",) for role in ROLES},
                                   allowed=frozenset({"open-model-a"}))
            o.model_gateway(config).chat("manager", [{"role": "user", "content": "read the problem"}])
            ledger = o.ledger_path
            o.close()
            result = verify_ledger(ledger, evidence_root=Path(tmp) / "factory-logs" / "evidence")
            self.assertTrue(result.ok, result.errors)
            types = [json.loads(line)["type"] for line in ledger.read_text().splitlines()]
            self.assertEqual(types, ["reveal", "model_call"])
            reopened = Orchestrator.open(Path(tmp) / "factory-logs")  # model calls don't disturb state
            reopened.close()


if __name__ == "__main__":
    unittest.main()
