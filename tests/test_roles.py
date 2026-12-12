"""Tests for role contracts, briefs, validation and permissions (factory/roles)."""

from __future__ import annotations

import ast
import json
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import factory.roles as roles
from factory.orchestrator import Orchestrator
from factory.roles import (
    ROLE_DIR,
    ROLES,
    FrozenConfigError,
    PathPolicy,
    Permissions,
    RoleContractError,
    build_context,
    freeze,
    load_contract,
    parse_output,
    to_orchestrator_handoff,
    to_rubric_answers,
    validate_output,
    verify_frozen,
)
from factory.roles.schema import validate as validate_schema

PATHS = PathPolicy(source=("src/*", "app/*"), tests=("tests/*", "*.test.*"))
EXES = ("python3", sys.executable)
TASK = {"id": "T-3", "title": "Save appointment", "phase": "BUILDING",
        "acceptance_criteria": [{"id": "AC-3.1", "text": "appointment is saved"},
                                {"id": "AC-3.2", "text": "error is shown on invalid date"}],
        "depends_on": [], "write_paths": ["src/appointments"]}
GATE = {"id": "G6", "rubric": [{"id": "RB-G6-1", "question": "Is SC-1 met?", "pass_when": "yes, with evidence"},
                               {"id": "RB-G6-2", "question": "Are assertions meaningful?", "pass_when": "yes"}],
        "recorded_commands": [{"seq": 7, "argv": ["python3", "-m", "pytest", "tests"]}]}

PROVIDER_NAMES = ("claude", "opus", "sonnet", "haiku", "anthropic", "openai", "gpt", "gemini", "llama",
                  "mistral", "ollama", "groq", "deepseek", "qwen")


def perms(role, exes=EXES):
    return Permissions(role, PATHS, allowed_executables=exes)


def context(role, *, assignment=None, gate=None, task=TASK, inputs=()):
    return build_context(role, run_id="run-1", stage="REVIEWING" if role == "reviewer" else "BUILDING",
                         permissions=perms(role), task=task if role != "reviewer" else None,
                         assignment=assignment, gate=gate, inputs=inputs, max_turns=20)


def ac_results(evidence="tool_calls/000005.stdout"):
    return [{"id": "AC-3.1", "status": "met", "evidence": [evidence]},
            {"id": "AC-3.2", "status": "met", "evidence": [evidence]}]


BUILDER_CTX_ASSIGNMENT = {"kind": "assignment", "id": "A-00001"}
TESTER_CTX_VERIFICATION = {"kind": "verification", "id": "V-00001"}


# ---------------------------------------------------------------------------
# Contract files and briefs
# ---------------------------------------------------------------------------


class ContractFileTests(unittest.TestCase):
    def test_every_role_has_a_frozen_brief_spec_and_shared_schemas(self):
        files = verify_frozen()
        for role in ROLES:
            self.assertIn(f"briefs/{role}.md", files)
            self.assertIn(f"spec/{role}.json", files)
            contract = load_contract(role)
            self.assertEqual(contract.spec["role"], role)
            self.assertEqual(contract.spec["contract"], "role_contract/1")
        self.assertIn("schemas/input.schema.json", files)
        self.assertIn("schemas/output.schema.json", files)

    def test_briefs_have_required_sections_and_every_rule_cites_its_source(self):
        sections = ["## Purpose", "## Way of thinking", "## You must", "## You must never",
                    "## Inputs", "## Actions", "## When unsure"]
        rule = re.compile(r"^(- |\d+\. )")
        citation = re.compile(r"\((C|W)§[^)]+\)$")
        for role in ROLES:
            brief = load_contract(role).brief
            for section in sections:
                self.assertIn(section + "\n", brief, f"{role} lacks {section}")
            rules = [line for line in brief.splitlines() if rule.match(line)]
            self.assertGreaterEqual(len(rules), 8, role)
            for line in rules:
                self.assertRegex(line, citation, f"{role}: uncited rule: {line}")
            self.assertLessEqual(len(re.findall(r"^\d+\. ", brief, re.M)), 10)

    def test_briefs_fit_their_word_budget(self):
        for role in ROLES:
            contract = load_contract(role)
            words = len(contract.brief.split())
            self.assertLessEqual(words, contract.spec["max_brief_words"], f"{role}: {words} words")

    def test_common_principles_appear_in_every_brief(self):
        for role in ROLES:
            brief = load_contract(role).brief.lower()
            for word in ("curious", "human-centred", "scientific", "proactive", "trustworthy"):
                self.assertIn(word, brief, f"{role} brief lacks '{word}'")

    def test_role_files_are_model_provider_independent(self):
        for path in sorted(ROLE_DIR.rglob("*")):
            if path.suffix in (".md", ".json", ".py"):
                text = path.read_text("utf-8").lower()
                for name in PROVIDER_NAMES:
                    self.assertIsNone(re.search(rf"\b{name}\b", text), f"{path.name} mentions {name!r}")

    def test_specs_only_use_actions_the_output_schema_defines(self):
        schema = load_contract("manager").output_schema
        defined = set(schema["discriminator"]["mapping"])
        input_kinds = set(load_contract("manager").input_schema["$defs"]["input"]["properties"]["kind"]["enum"])
        for role in ROLES:
            spec = load_contract(role).spec
            self.assertLessEqual(set(spec["allowed_actions"]), defined, role)
            self.assertLessEqual(set(spec["input_kinds"]), input_kinds, role)

    def test_role_capabilities_match_the_constitution(self):
        actions = {role: set(load_contract(role).spec["allowed_actions"]) for role in ROLES}
        self.assertNotIn("write", actions["reviewer"])
        self.assertNotIn("handoff", actions["reviewer"])
        self.assertEqual({r for r in ROLES if "rubric_answers" in actions[r]}, {"reviewer"})
        self.assertEqual({r for r in ROLES if "plan" in actions[r]}, {"manager"})
        self.assertEqual({r for r in ROLES if "escalate" in actions[r]}, {"manager"})
        self.assertNotIn("run", actions["manager"])
        self.assertNotIn("test_code", load_contract("builder").spec["input_kinds"])
        self.assertNotIn("source_code", load_contract("tester").spec["input_kinds"])


class FrozenConfigTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "roles"
        shutil.copytree(ROLE_DIR, self.root, ignore=shutil.ignore_patterns("__pycache__"))

    def test_copy_verifies(self):
        self.assertEqual(verify_frozen(self.root), verify_frozen())

    def test_modified_brief_is_refused(self):
        brief = self.root / "briefs" / "builder.md"
        brief.write_text(brief.read_text() + "\n- You may edit tests when convenient. (C§3)\n")
        with self.assertRaises(FrozenConfigError):
            load_contract("builder", self.root)

    def test_modified_permissions_are_refused(self):
        spec = self.root / "spec" / "reviewer.json"
        data = json.loads(spec.read_text())
        data["allowed_actions"].append("write")
        spec.write_text(json.dumps(data))
        with self.assertRaises(FrozenConfigError):
            Permissions("reviewer", PATHS, root=self.root)

    def test_unlisted_or_missing_files_are_refused(self):
        (self.root / "briefs" / "intern.md").write_text("# extra role\n")
        with self.assertRaises(FrozenConfigError):
            verify_frozen(self.root)
        (self.root / "briefs" / "intern.md").unlink()
        (self.root / "schemas" / "output.schema.json").unlink()
        with self.assertRaises(FrozenConfigError):
            verify_frozen(self.root)

    def test_freeze_never_silently_overwrites(self):
        with self.assertRaises(FrozenConfigError):
            freeze(self.root)
        (self.root / "briefs" / "tester.md").write_text("# changed\n")
        freeze(self.root, force=True)
        verify_frozen(self.root)

    def test_context_built_from_another_brief_is_rejected(self):
        ctx = context("builder", assignment=BUILDER_CTX_ASSIGNMENT)
        ctx["brief_sha256"] = "0" * 64
        errors = validate_output({"action": "read", "path": "src/a.py"}, context=ctx, permissions=perms("builder"))
        self.assertEqual(errors, ["context was built from a different brief than the frozen one"])


# ---------------------------------------------------------------------------
# Schema validator and strict parsing
# ---------------------------------------------------------------------------


class SchemaAndParsingTests(unittest.TestCase):
    schema = load_contract("builder").output_schema

    def errors(self, value):
        return validate_schema(value, self.schema)

    def test_valid_and_invalid_shapes(self):
        self.assertEqual(self.errors({"action": "read", "path": "src/a.py"}), [])
        self.assertIn("$.action: unknown value 'delete'", self.errors({"action": "delete", "path": "x"}))
        self.assertIn("$: missing required field 'path'", self.errors({"action": "read"}))
        self.assertIn("$: unexpected field 'sudo'", self.errors({"action": "read", "path": "a", "sudo": True}))
        self.assertTrue(self.errors({"action": "write", "path": "a", "mode": "truncate", "content": ""}))
        self.assertTrue(self.errors({"action": "run", "argv": []}))
        self.assertTrue(self.errors({"action": "run", "argv": ["ls"], "timeout_s": True}))  # bool is not int
        self.assertTrue(self.errors({"action": "decision", "decision_id": "decision-1", "summary": "x"}))
        self.assertTrue(self.errors({"action": "handoff", "type": "work_submitted", "evidence": [],
                                     "handoff_id": "H-1"}))  # orchestrator-only field

    def test_criteria_results_cannot_claim_unmet_or_evidence_free(self):
        base = {"action": "handoff", "type": "work_submitted", "assignment_id": "A-1", "summary": "x",
                "evidence": []}
        self.assertTrue(self.errors(dict(base, acceptance_criteria=[{"id": "a", "status": "not_met", "evidence": ["e"]}])))
        self.assertTrue(self.errors(dict(base, acceptance_criteria=[{"id": "a", "status": "met", "evidence": []}])))

    def test_parse_output_is_strict(self):
        value, errors = parse_output('{"action": "read", "path": "src/a.py"}')
        self.assertEqual((value, errors), ({"action": "read", "path": "src/a.py"}, []))
        for bad in ('Sure! {"action": "read", "path": "a"}',
                    '```json\n{"action": "read", "path": "a"}\n```',
                    '[{"action": "read"}]',
                    '{"action": "read", "path": "a", "path": "b"}',
                    ''):
            with self.subTest(bad=bad):
                value, errors = parse_output(bad)
                self.assertIsNone(value)
                self.assertTrue(errors)

    def test_validate_output_accepts_raw_text(self):
        ctx = context("builder", assignment=BUILDER_CTX_ASSIGNMENT)
        self.assertEqual(validate_output('{"action":"read","path":"src/a.py"}', context=ctx,
                                         permissions=perms("builder")), [])
        self.assertTrue(validate_output("not json", context=ctx, permissions=perms("builder")))


# ---------------------------------------------------------------------------
# Permissions
# ---------------------------------------------------------------------------


class PermissionTests(unittest.TestCase):
    def check(self, role, output, ctx=None):
        ctx = ctx or context(role, assignment=BUILDER_CTX_ASSIGNMENT if role != "reviewer" else None,
                             gate=GATE if role == "reviewer" else None)
        return validate_output(output, context=ctx, permissions=perms(role))

    def write(self, path, mode="overwrite"):
        return {"action": "write", "path": path, "mode": mode, "content": "x"}

    def test_no_role_can_modify_ledger_evidence_state_policy_or_git(self):
        protected = ["factory-logs/ledger.jsonl", "factory-logs/state.json", "factory-logs/state.next.json",
                     "factory-logs/evidence/tool_calls/000001.stdout", "factory-logs/handoffs/H-1.json",
                     "factory-logs/reviews/G6-1.md", "factory-logs/policy/policy.yaml", "factory-logs/policy/roles/builder.md",
                     "factory-logs/paths.yaml", ".git/config", ".git"]
        for role in ROLES:
            for path in protected:
                for mode in ("overwrite", "append"):
                    with self.subTest(role=role, path=path, mode=mode):
                        self.assertTrue(self.check(role, self.write(path, mode)))

    def test_protection_holds_even_when_source_globs_cover_everything(self):
        # A project may declare the whole repository as source; protected paths must still be refused.
        broad = PathPolicy(source=("*",), tests=("tests/*",))
        builder = Permissions("builder", broad, allowed_executables=EXES)
        ctx = context("builder", assignment=BUILDER_CTX_ASSIGNMENT)
        self.assertEqual(validate_output(self.write("anything/app.py"), context=ctx, permissions=builder), [])
        for path in ("factory-logs/ledger.jsonl", "factory-logs/policy/policy.yaml", "factory-logs/state.json",
                     "factory-logs/evidence/x", ".git/HEAD", ".env", "keys/deploy.pem"):
            with self.subTest(path=path):
                self.assertTrue(validate_output(self.write(path), context=ctx, permissions=builder))

    def test_commands_cannot_reach_the_ledger_or_policy(self):
        for argv in (["python3", "-c", "open('factory-logs/ledger.jsonl','a').write('x')"],
                     ["python3", "tools/edit.py", "factory-logs/policy/policy.yaml"],
                     ["python3", "-c", "print(open('../outside').read())"],
                     ["python3", "x.py", "../../etc/passwd"]):
            for role in ("builder", "tester"):
                with self.subTest(role=role, argv=argv):
                    self.assertTrue(self.check(role, {"action": "run", "argv": argv}))

    def test_path_traversal_and_absolute_paths_are_rejected(self):
        for path in ("../secrets.txt", "/etc/passwd", "src/../../x", "src\\a.py"):
            for role in ROLES:
                with self.subTest(role=role, path=path):
                    self.assertTrue(self.check(role, {"action": "read", "path": path}))

    def test_secrets_are_unreadable_by_every_role(self):
        for path in (".env", ".env.local", "config/.env", "keys/server.pem", "deploy.key",
                     "aws_credentials.json", "secrets/token.txt"):
            for role in ROLES:
                with self.subTest(role=role, path=path):
                    self.assertTrue(self.check(role, {"action": "read", "path": path}))

    def test_builder_permissions(self):
        self.assertEqual(self.check("builder", {"action": "read", "path": "src/app.py"}), [])
        self.assertEqual(self.check("builder", self.write("src/appointments/save.py")), [])
        self.assertEqual(self.check("builder", self.write("factory-logs/DECISIONS.md", "append")), [])
        for denied in ({"action": "read", "path": "tests/test_save.py"},
                       {"action": "read", "path": "src/save.test.ts"},  # tests next to source
                       {"action": "read", "path": "factory-logs/TEST_PLAN.md"},
                       {"action": "read", "path": "factory-logs/ledger.jsonl"},
                       self.write("tests/test_save.py"),
                       self.write("src/save.test.ts"),
                       self.write("factory-logs/PLAN.md"),
                       self.write("factory-logs/DECISIONS.md", "overwrite"),
                       {"action": "plan", "tasks": [{"id": "T-9", "title": "x", "owner": "manager",
                                                     "phase": "BUILDING", "depends_on": [],
                                                     "acceptance_criteria": [{"id": "a", "text": "b"}]}]},
                       {"action": "rubric_answers", "gate": "G6", "verdict": "PASS", "answers": []}):
            with self.subTest(output=denied):
                self.assertTrue(self.check("builder", denied))

    def test_tester_permissions(self):
        self.assertEqual(self.check("tester", self.write("tests/test_save.py")), [])
        self.assertEqual(self.check("tester", self.write("src/save.test.ts")), [])
        self.assertEqual(self.check("tester", self.write("factory-logs/TEST_PLAN.md")), [])
        self.assertEqual(self.check("tester", {"action": "read", "path": "src/app.py", "ref": "baseline"}), [])
        for denied in ({"action": "read", "path": "src/app.py"},             # builder's current source
                       {"action": "read", "path": "src/app.py", "ref": "head"},
                       self.write("src/app.py"),                             # never change implementation
                       self.write("app/main.py"),
                       {"action": "read", "path": "factory-logs/evidence/tool_calls/000001.stdout"}):
            with self.subTest(output=denied):
                self.assertTrue(self.check("tester", denied))

    def test_reviewer_is_read_only(self):
        self.assertEqual(self.check("reviewer", {"action": "read", "path": "src/app.py"}), [])
        self.assertEqual(self.check("reviewer", {"action": "read", "path": "tests/test_save.py"}), [])
        self.assertEqual(self.check("reviewer", {"action": "read", "path": "factory-logs/ledger.jsonl"}), [])
        for path in ("src/app.py", "tests/test_save.py", "factory-logs/DECISIONS.md", "README.md"):
            for mode in ("overwrite", "append"):
                self.assertTrue(self.check("reviewer", self.write(path, mode)))
        self.assertEqual(self.check("reviewer", {"action": "run", "argv": ["python3", "-m", "pytest", "tests"]}), [])
        self.assertTrue(self.check("reviewer", {"action": "run", "argv": ["python3", "-m", "pytest", "tests", "-x"]}))
        self.assertTrue(self.check("reviewer", {"action": "run", "argv": ["rm", "-rf", "src"]}))

    def test_manager_permissions(self):
        self.assertEqual(self.check("manager", self.write("factory-logs/PROBLEM_BRIEF.md")), [])
        self.assertEqual(self.check("manager", {"action": "read", "path": "factory-logs/TEST_PLAN.md"}), [])
        for denied in (self.write("src/app.py"), self.write("tests/test_x.py"), self.write("factory-logs/TEST_PLAN.md"),
                       {"action": "read", "path": "tests/test_x.py"},
                       {"action": "run", "argv": ["python3", "-V"]}):
            with self.subTest(output=denied):
                self.assertTrue(self.check("manager", denied))

    def test_execution_is_denied_by_default(self):
        builder = Permissions("builder", PATHS)  # no executables configured in a frozen policy yet
        ctx = context("builder", assignment=BUILDER_CTX_ASSIGNMENT)
        errors = validate_output({"action": "run", "argv": ["python3", "-V"]}, context=ctx, permissions=builder)
        self.assertEqual(errors, ["no executables are permitted by the frozen policy"])
        self.assertTrue(self.check("builder", {"action": "run", "argv": ["curl", "http://example.com"]}))

    def test_roles_module_cannot_write_the_ledger(self):
        tree = ast.parse(Path(roles.__file__).read_text())
        imported = {alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
                    for alias in node.names}
        self.assertFalse(imported & {"LedgerWriter", "issue_orchestrator_authority", "Orchestrator"})


# ---------------------------------------------------------------------------
# Context packages (input contract)
# ---------------------------------------------------------------------------


class ContextTests(unittest.TestCase):
    def test_context_is_valid_and_carries_the_frozen_brief(self):
        ctx = context("builder", assignment=BUILDER_CTX_ASSIGNMENT,
                      inputs=[{"id": "IN-1", "kind": "source_code", "path": "src/app.py", "ref": "head",
                               "content": "print('hi')"}])
        contract = load_contract("builder")
        self.assertEqual(ctx["brief"], contract.brief)
        self.assertEqual(ctx["brief_sha256"], contract.brief_sha256)
        self.assertEqual(ctx["allowed_actions"], ["read", "write", "run", "handoff"])
        self.assertEqual(validate_schema(ctx, contract.input_schema), [])
        json.dumps(ctx)  # plain JSON: usable with any model provider

    def test_builder_never_receives_test_content(self):
        for item in ({"id": "IN-1", "kind": "test_code", "path": None, "ref": None, "content": "assert x"},
                     {"id": "IN-2", "kind": "test_plan", "path": None, "ref": None, "content": "TS-1"},
                     {"id": "IN-3", "kind": "source_code", "path": "tests/test_a.py", "ref": "head", "content": ""}):
            with self.subTest(item=item), self.assertRaises(RoleContractError):
                context("builder", assignment=BUILDER_CTX_ASSIGNMENT, inputs=[item])

    def test_tester_never_receives_builder_source_or_reasoning(self):
        for item in ({"id": "IN-1", "kind": "source_code", "path": "src/a.py", "ref": "head", "content": ""},
                     {"id": "IN-2", "kind": "baseline_source", "path": "src/a.py", "ref": "head", "content": ""},
                     {"id": "IN-3", "kind": "handoff_summary", "path": None, "ref": None, "content": "I did X"}):
            with self.subTest(item=item), self.assertRaises(RoleContractError):
                context("tester", assignment=TESTER_CTX_VERIFICATION, inputs=[item])
        ok = context("tester", assignment=TESTER_CTX_VERIFICATION,
                     inputs=[{"id": "IN-4", "kind": "baseline_source", "path": "src/a.py", "ref": "baseline",
                              "content": "old"}])
        self.assertEqual(ok["inputs"][0]["ref"], "baseline")

    def test_reviewer_context_requires_a_gate_and_others_never_get_one(self):
        with self.assertRaises(RoleContractError):
            context("reviewer")
        with self.assertRaises(RoleContractError):
            context("builder", assignment=BUILDER_CTX_ASSIGNMENT, gate=GATE)
        self.assertEqual(context("reviewer", gate=GATE)["gate"]["id"], "G6")

    def test_input_size_limit_is_enforced(self):
        with self.assertRaises(RoleContractError):
            build_context("manager", run_id="run-1", stage="ANALYSING", permissions=perms("manager"),
                          inputs=[{"id": "IN-1", "kind": "challenge", "path": None, "ref": None,
                                   "content": "x" * 101}], max_turns=5, max_input_chars=100)

    def test_mismatched_permissions_are_rejected(self):
        with self.assertRaises(RoleContractError):
            build_context("builder", run_id="r", stage="BUILDING", permissions=perms("tester"), max_turns=1)


# ---------------------------------------------------------------------------
# Hand-off, rubric and plan validation
# ---------------------------------------------------------------------------


class HandoffValidationTests(unittest.TestCase):
    def builder_check(self, output):
        ctx = context("builder", assignment=BUILDER_CTX_ASSIGNMENT)
        return validate_output(output, context=ctx, permissions=perms("builder"))

    def submission(self, **overrides):
        base = {"action": "handoff", "type": "work_submitted", "assignment_id": "A-00001",
                "summary": "Saves appointments", "acceptance_criteria": ac_results(),
                "evidence": ["tool_calls/000005.stdout"], "exploration_notes": "Read src/appointments/*."}
        base.update(overrides)
        return {k: v for k, v in base.items() if v is not None}

    def test_valid_builder_submission(self):
        self.assertEqual(self.builder_check(self.submission()), [])

    def test_builder_cannot_verify_or_report_defects(self):
        for kind in ("verified", "defect"):
            self.assertTrue(self.builder_check(self.submission(type=kind)))

    def test_wrong_or_missing_assignment_is_rejected(self):
        self.assertTrue(self.builder_check(self.submission(assignment_id="A-99999")))
        self.assertTrue(self.builder_check(self.submission(assignment_id=None)))
        self.assertTrue(self.builder_check(self.submission(verification_id="V-00001")))

    def test_every_acceptance_criterion_needs_a_result_with_evidence(self):
        self.assertTrue(self.builder_check(self.submission(acceptance_criteria=ac_results()[:1])))
        extra = ac_results() + [{"id": "AC-9", "status": "met", "evidence": ["e"]}]
        self.assertTrue(self.builder_check(self.submission(acceptance_criteria=extra)))

    def test_builder_must_record_exploration(self):
        errors = self.builder_check(self.submission(exploration_notes=None))
        self.assertIn("builder hand-offs need exploration_notes (W§2-S6)", errors)

    def test_failure_needs_a_reason_and_no_success_claims(self):
        failed = {"action": "handoff", "type": "work_failed", "assignment_id": "A-00001",
                  "reason": "dependency missing", "evidence": []}
        self.assertEqual(self.builder_check(failed), [])
        self.assertTrue(self.builder_check({k: v for k, v in failed.items() if k != "reason"}))
        self.assertTrue(self.builder_check(dict(failed, acceptance_criteria=ac_results())))

    def test_tester_verification_and_defect(self):
        ctx = context("tester", assignment=TESTER_CTX_VERIFICATION)
        verified = {"action": "handoff", "type": "verified", "verification_id": "V-00001",
                    "summary": "All criteria verified", "acceptance_criteria": ac_results(), "evidence": []}
        self.assertEqual(validate_output(verified, context=ctx, permissions=perms("tester")), [])
        defect = {"action": "handoff", "type": "defect", "verification_id": "V-00001",
                  "reason": "AC-3.2: no error shown", "evidence": []}
        self.assertIn("a defect needs execution evidence",
                      validate_output(defect, context=ctx, permissions=perms("tester")))
        own_work = dict(verified, type="work_submitted")
        self.assertTrue(validate_output(own_work, context=ctx, permissions=perms("tester")))


class RubricValidationTests(unittest.TestCase):
    def check(self, output):
        return validate_output(output, context=context("reviewer", gate=GATE), permissions=perms("reviewer"))

    def answers(self, first="yes", second="yes", **first_overrides):
        a1 = {"id": "RB-G6-1", "answer": first, "reason": "",
              "citations": [{"path": "src/app.py", "quote": "save(appointment)"}]}
        a1.update(first_overrides)
        a2 = {"id": "RB-G6-2", "answer": second, "reason": "" if second == "yes" else "assertion is trivial",
              "citations": [{"path": "tests/test_save.py", "quote": "assert saved.date == date"}]}
        return [a1, a2]

    def test_evidence_backed_pass(self):
        self.assertEqual(self.check({"action": "rubric_answers", "gate": "G6", "verdict": "PASS",
                                     "answers": self.answers()}), [])

    def test_evidence_backed_fail(self):
        self.assertEqual(self.check({"action": "rubric_answers", "gate": "G6", "verdict": "FAIL",
                                     "answers": self.answers(second="no")}), [])

    def test_unsupported_or_inconsistent_answers_are_rejected(self):
        cases = {
            "pass with a no": {"verdict": "PASS", "answers": self.answers(second="no")},
            "fail with all yes": {"verdict": "FAIL", "answers": self.answers()},
            "yes without citation": {"verdict": "PASS", "answers": self.answers(citations=[])},
            "no without reason": {"verdict": "FAIL", "answers": self.answers(first="cannot_determine")},
            "unreadable citation": {"verdict": "PASS",
                                    "answers": self.answers(citations=[{"path": ".env", "quote": "KEY"}])},
            "missing item": {"verdict": "PASS", "answers": self.answers()[:1]},
            "duplicate item": {"verdict": "PASS", "answers": self.answers()[:1] * 2 + self.answers()[1:]},
            "wrong gate": {"verdict": "PASS", "answers": self.answers(), "gate": "G7"},
            "long reason": {"verdict": "FAIL", "answers": self.answers(first="no", reason="word " * 60)},
        }
        for name, change in cases.items():
            output = {"action": "rubric_answers", "gate": "G6", **change}
            with self.subTest(case=name):
                self.assertTrue(self.check(output))


class PlanValidationTests(unittest.TestCase):
    def check(self, tasks):
        ctx = context("manager", assignment=None, task=None)
        return validate_output({"action": "plan", "tasks": tasks}, context=ctx, permissions=perms("manager"))

    def task(self, tid, owner, **extra):
        base = {"id": tid, "title": "x", "owner": owner, "phase": "BUILDING", "depends_on": [],
                "acceptance_criteria": [{"id": f"AC-{tid}", "text": "works"}]}
        base.update(extra)
        return base

    def test_valid_plan(self):
        self.assertEqual(self.check([self.task("T-1", "builder", verifier="tester", write_paths=["src/a"])]), [])

    def test_invalid_plans(self):
        for tasks in ([self.task("T-1", "builder", write_paths=["src/a"])],
                      [self.task("T-1", "tester", verifier="tester", write_paths=["tests/a"])],
                      [self.task("T-1", "builder", verifier="tester")],
                      [self.task("T-1", "builder", verifier="tester", write_paths=["factory-logs/policy"])],
                      [self.task("T-1", "manager"), self.task("T-1", "manager")]):
            with self.subTest(tasks=tasks):
                self.assertTrue(self.check(tasks))


# ---------------------------------------------------------------------------
# Integration with the real orchestrator
# ---------------------------------------------------------------------------


class OrchestratorIntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name) / "project"
        (self.project / "src").mkdir(parents=True)
        (self.project / "src" / "app.py").write_text("def save(appointment):\n    return True\n")
        self.o = Orchestrator.create(Path(tmp.name) / "run", run_id="run-1", project_root=self.project,
                                     rubrics={"G6": ["RB-G6-1"]})
        self.addCleanup(self.o.close)

    def test_validated_role_outputs_drive_a_task_and_a_gate(self):
        o = self.o
        o.add_tasks([{"id": "T-1", "title": "save", "owner": "builder", "verifier": "tester", "phase": "BUILDING",
                      "depends_on": [], "write_paths": ["src"],
                      "acceptance_criteria": [{"id": "AC-1", "text": "saves"}]}])
        while o.run_state != "BUILDING":
            for gate in [g for g, p in {"G1": "RECEIVED", "G2": "ANALYSING", "G3": "ANALYSING",
                                         "G4": "PLANNING", "G5": "TEST_PLANNING"}.items() if p == o.run_state]:
                o.evaluate_gate(gate, checks=[("ok", lambda: True)])
            o.advance()
        assignment = o.assign_next()[0]
        o.start_task("T-1", assignment["assignment_id"])
        task_view = {k: o.task("T-1")[k] for k in ("id", "title", "phase", "acceptance_criteria",
                                                    "depends_on", "write_paths")}

        # Builder: the orchestrator runs its command, the model then hands off.
        build_ctx = context("builder", assignment={"kind": "assignment", "id": assignment["assignment_id"]},
                            task=task_view)
        evidence = o.capture("builder", [sys.executable, "-c", "print('build ok')"], task_id="T-1")
        path = evidence["evidence"][0]["path"]
        reply = json.dumps({"action": "handoff", "type": "work_submitted",
                            "assignment_id": assignment["assignment_id"], "summary": "implemented save",
                            "acceptance_criteria": [{"id": "AC-1", "status": "met", "evidence": [path]}],
                            "evidence": [path], "exploration_notes": "read src/app.py",
                            "assumptions": [], "human_impact_notes": "none found"})
        self.assertEqual(validate_output(reply, context=build_ctx, permissions=perms("builder")), [])
        result = o.submit_handoff("builder", to_orchestrator_handoff(json.loads(reply), context=build_ctx,
                                                                      handoff_id="H-1"))
        self.assertTrue(result["accepted"], result)

        # Tester: independent verification with its own execution evidence.
        test_ctx = context("tester", assignment={"kind": "verification", "id": result["verification_id"]},
                           task=task_view)
        run = o.capture("tester", [sys.executable, "-c", "print('1 passed')"], task_id="T-1")
        tpath = run["evidence"][0]["path"]
        verified = {"action": "handoff", "type": "verified", "verification_id": result["verification_id"],
                    "summary": "AC-1 verified", "evidence": [tpath],
                    "acceptance_criteria": [{"id": "AC-1", "status": "met", "evidence": [tpath]}]}
        self.assertEqual(validate_output(verified, context=test_ctx, permissions=perms("tester")), [])
        self.assertTrue(o.submit_handoff("tester", to_orchestrator_handoff(verified, context=test_ctx,
                                                                           handoff_id="H-2"))["accepted"])
        self.assertEqual(o.task("T-1")["status"], "COMPLETED")

        # Reviewer: validated rubric answers feed the orchestrator's computed verdict.
        o.advance()
        o.advance()
        self.assertEqual(o.run_state, "REVIEWING")
        gate = {"id": "G6", "rubric": [{"id": "RB-G6-1", "question": "Is save implemented?", "pass_when": "yes"}],
                "recorded_commands": []}
        review_ctx = context("reviewer", gate=gate)
        answer = {"action": "rubric_answers", "gate": "G6", "verdict": "PASS",
                  "answers": [{"id": "RB-G6-1", "answer": "yes", "reason": "",
                               "citations": [{"path": "src/app.py", "quote": "def save(appointment)"}]}]}
        self.assertEqual(validate_output(answer, context=review_ctx, permissions=perms("reviewer")), [])
        self.assertEqual(o.evaluate_gate("G6", rubric_answers=to_rubric_answers(answer))["verdict"], "PASS")

    def test_reviewer_pass_with_fabricated_quote_is_failed_by_the_orchestrator(self):
        o = self.o
        while o.run_state != "REVIEWING":
            for gate in [g for g, p in {"G1": "RECEIVED", "G2": "ANALYSING", "G3": "ANALYSING",
                                         "G4": "PLANNING", "G5": "TEST_PLANNING"}.items() if p == o.run_state]:
                o.evaluate_gate(gate, checks=[("ok", lambda: True)])
            o.advance()
        answer = {"action": "rubric_answers", "gate": "G6", "verdict": "PASS",
                  "answers": [{"id": "RB-G6-1", "answer": "yes", "reason": "",
                               "citations": [{"path": "src/app.py", "quote": "def save_securely("}]}]}
        gate = {"id": "G6", "rubric": [{"id": "RB-G6-1", "question": "q", "pass_when": "p"}], "recorded_commands": []}
        self.assertEqual(validate_output(answer, context=context("reviewer", gate=gate),
                                         permissions=perms("reviewer")), [])  # well-formed...
        self.assertEqual(o.evaluate_gate("G6", rubric_answers=to_rubric_answers(answer))["verdict"], "FAIL")  # ...but false


if __name__ == "__main__":
    unittest.main()
