# Roles: contracts, briefs and permissions

**Component:** `factory/roles/` · **Tests:** `tests/test_roles.py`
**Implements:** C§3 (roles), C§1.3 (frozen files), W§0.1 (role interface), W§0.6 (views), W§5 (hand-offs), W§11 (briefs instead of full documents), W§12 (rubric answers).
**Runtime:** Python 3 standard library only. No model provider, no credentials, no network.

---

## 1. Files

| Path | Frozen? | Purpose |
|------|---------|---------|
| `briefs/{manager,builder,tester,reviewer}.md` | yes | Short, model-independent instructions (294–346 words each; limit 450) |
| `spec/{role}.json` | yes | Role contract: allowed actions, hand-off types, input kinds, read and write classes, run mode |
| `schemas/input.schema.json` | yes | `role_input/1`: the context package the orchestrator builds |
| `schemas/output.schema.json` | yes | `role_output/1`: exactly one action per turn |
| `manifest.json` | — | SHA-256 of every frozen file |
| `__init__.py` | no (code) | Loading, permissions, context building, output validation, conversion |
| `schema.py` | no (code) | Dependency-free validator for the JSON Schema subset the contracts use |

The contracts are plain JSON Schema (draft 2020-12 subset, plus an OpenAPI-style `discriminator`). Any model that can return JSON can be used. Nothing here names, assumes or calls a model provider, and a test enforces that.

## 2. How a role invocation works

```
orchestrator ──build_context()──▶ JSON context package ──▶ any model ──▶ reply text
     ▲                                                                       │
     └── act only if validate_output() returns no errors ◀── parse_output() ─┘
```

1. **`build_context(role, …)`** assembles the package:
   - the frozen brief and its hash;
   - the task and its acceptance criteria;
   - the current assignment or verification ID, or the gate rubric for the Reviewer;
   - the permitted inputs;
   - the allowed actions and turn limit.

   It **refuses** inputs the role may not see. The Builder never receives test code or the test plan. The Tester never receives the Builder's current source or reasoning; baseline source is allowed.
2. **`parse_output(text)`** is strict: the whole reply must be exactly one JSON object, with no extra text, no code fences and no duplicate keys.
3. **`validate_output(output, context, permissions)`** checks:
   - that the context was built from the frozen brief;
   - the output against the schema;
   - that the action is one the role may use;
   - the action's own rules, in §3 below.
4. **`to_orchestrator_handoff()`** and **`to_rubric_answers()`** convert validated output for the orchestrator. The orchestrator then applies its own checks: evidence must come from recorded runs, it checks stale or duplicate IDs, and it computes gate verdicts while verifying every quote.

## 3. Roles

| | Manager | Builder | Tester | Reviewer |
|---|---|---|---|---|
| Actions | read, write, plan, decision, handoff, escalate | read, write, run, handoff | read, write, run, handoff | read, run, rubric_answers |
| Writes | its factory documents | source paths | test paths, test plan | **nothing** |
| Append-only records (DECISIONS, FAILURES) | yes | yes | yes | no |
| Cannot read | test code | tests, test plan, ledger and evidence | current source (baseline only), ledger and evidence | — (secrets excepted) |
| Run | none | allow-listed executables | allow-listed executables | re-run of a recorded command, unchanged |
| Hand-offs | `work_submitted`, `work_failed` | `work_submitted`, `work_failed` | the same for its own tasks; `verified`, `defect` when verifying | none |

### Validation rules

**Hand-offs**
- The type must match the role and the kind of assignment.
- The `assignment_id` or `verification_id` must equal the current one; the other ID must be absent.
- `work_submitted` and `verified` must give a result for **exactly** the task's acceptance criteria, each one `met` with at least one evidence path.
- `work_failed` and `defect` need a reason and may not claim success. A `defect` needs evidence.
- Builder submissions need `exploration_notes`.
- `handoff_id` and `from` are rejected, because only the orchestrator fills those.

**Rubric answers**
- Every rubric item is answered exactly once, for the gate under review.
- A `yes` needs at least one citation the Reviewer may read.
- Any answer other than `yes` needs a reason, of at most 50 words.
- The verdict must be `PASS` exactly when every answer is `yes`. The orchestrator then recomputes the verdict and checks every quote; a fabricated quote fails the gate (tested).

**Plans**
- Task IDs are unique.
- Builder tasks are verified by the Tester, and no owner verifies its own task.
- Builder and Tester tasks declare write paths, and none of those paths is protected.

## 4. What protects what

| Requirement | Mechanism | Strength |
|-------------|-----------|----------|
| Agents never modify the ledger | **Architecture:** roles never get file, process or git access; the orchestrator executes every action and runs commands in worktrees that don't contain the ledger (W§0.6). **Validation:** `write` to the ledger, state, evidence, hand-offs, reviews, policy, `paths.yaml` or `.git` is refused for every role, even when a project declares everything as source (tested). This module does not import `LedgerWriter` (tested). | Strong once worktree isolation exists. The write check is enforced now. |
| Agents never change frozen configuration | Policy paths are write-protected. Briefs, specs and schemas are hash-listed; any change, missing file or extra file makes loading fail (`FrozenConfigError`). `freeze` refuses to overwrite without `force=True`, which is a human, pre-reveal action. | Tamper-evident. The manifest is not yet covered by the frozen-policy lock (C§1.3), which isn't built. |
| Commands cannot reach protected files | Executables are **denied by default**; only those the frozen policy lists may run. Arguments naming protected paths, or escaping the worktree with `..` or an absolute path, are refused. | **Guardrail only.** An allow-listed interpreter can still construct a path at runtime. The real protection is worktree isolation and the ledger's integrity checks. |
| Test independence | Input filtering, read restrictions, write restrictions and hand-off type rules, as in §3. | Enforced. |
| No self-verification | Only the verifier role can send `verified` or `defect`. The orchestrator also requires the verifier's *own* execution evidence. | Enforced (tested end to end). |

## 5. Coverage of the requested responsibilities (W§11.4)

| Requested behaviour | Where |
|---------------------|-------|
| **Manager:** understand challenges, users and business problem; first principles | Manager brief, must 1–3; C§4 |
| **Manager:** explore and compare alternatives | Manager brief, must 4; W§2-S3 |
| **Manager:** human impact | Manager brief, must 5; C§6 |
| **Manager:** requirements, criteria, tasks, dependencies | Manager brief, must 3 and 6; `plan` action and its validation |
| **Manager:** coordinate through the orchestrator | Manager brief, must 8; actions return to the orchestrator only |
| **Builder:** explore first; follow architecture and conventions | Builder brief, must 1–2; `exploration_notes` required |
| **Builder:** only assigned tasks, incrementally, run checks | Builder brief, must 3–4; write paths; allow-listed `run` |
| **Builder:** record files and commits; no unproven claims | Builder brief, must 6 and never 2; evidence must be recorded execution (orchestrator) |
| **Tester:** from the challenge, independently | Tester brief, must 1 and never 2; input and read filtering |
| **Tester:** normal, edge and failure cases; journeys; responsive; accessibility | Tester brief, must 2–4 |
| **Tester:** reproducible evidence; never change implementation | Tester brief, must 5–7 and never 1; source not writable |
| **Reviewer:** fresh context, read-only | Reviewer brief, must 1 and never 2–4; no write actions; recorded-only `run`; a new context package per review |
| **Reviewer:** requirements, evidence, quality, security, usability, standards | Reviewer brief, must 2–3; rubric (W§12) |
| **Reviewer:** evidence-backed PASS or FAIL; no unsupported approval | Reviewer brief, must 4–6; citation and verdict-consistency validation; the orchestrator verifies quotes |
| **Common:** curious, human-centred, scientific, proactive, trustworthy | "Way of thinking" in every brief (tested) |

## 6. Not yet built
- **The frozen policy**, with the executable allowlist, permitted models and `paths.yaml`. Until it exists, executables are denied by default and tests supply their own.
- **Worktree isolation** and the agent runner.
- **The model gateway.**
- **Gate rubric question banks as frozen files** (W§12.4). The contract format is ready.
- **Measuring brief adherence per model** (W§11.5). This needs the model gateway and the permitted models.
