# Orchestrator

**Component:** `factory/orchestrator.py` · **Tests:** `tests/test_orchestrator.py`
**Depends on:** `factory/ledger.py` (the Evidence Ledger, the only place anything is recorded)
**Runtime:** Python 3 standard library only. No model provider, no credentials, no network.

---

## 1. What it is

A deterministic program that runs one factory run. It:
- holds the run and task state machines;
- decides which tasks are eligible and assigns them to their owner role;
- validates every hand-off;
- computes gate verdicts;
- enters and leaves recovery;
- ends the run as DELIVERED or BLOCKED.

**No AI model controls any transition or verdict.** Agents only *send* hand-offs and rubric answers. The orchestrator validates them, decides with fixed rules, and records each change in the ledger.

## 2. State machines

### Run

```
RECEIVED → ANALYSING → PLANNING → TEST_PLANNING → BUILDING → VERIFYING → REVIEWING → READY_TO_DELIVER → DELIVERED
     ↘ any working state → RECOVERING → (routed working state) | BLOCKED
     ↘ any non-terminal state → BLOCKED
```

- **Forward:** only one phase at a time; no skipping.
- **Advancing** (`advance()`) requires every task of the current phase to be `COMPLETED` and every gate of that phase to be `PASS`.
- **`DELIVERED`** is reachable only from `READY_TO_DELIVER`, through `deliver()`, which re-checks:
  - all gates G1–G7 are `PASS`;
  - all tasks are `COMPLETED`;
  - the ledger verifies.
- **`DELIVERED` and `BLOCKED` are terminal.** Every further change is refused.

### Task

```
PENDING → READY → ASSIGNED → IN_PROGRESS → COMPLETED
                     ↓ (restart, never started)   ↓
                   READY                      FAILED → READY (retry) | BLOCKED (limit) → PENDING (recovery + DR)
```

- **`PENDING → READY`** happens automatically when:
  - the run is in the task's phase;
  - every dependency is `COMPLETED`;
  - every `required_gate` is `PASS`.
- **Assignment:** only the orchestrator assigns (`assign_next()`), always to the task's owner role. Tasks whose `write_paths` overlap an active task are held back (W§7.5).
- **Independent verification:** a task with a `verifier` stays `IN_PROGRESS` after the owner submits. Only a `verified` hand-off from the verifier completes it.
  - Builder tasks **must** have `verifier: tester`.
  - The owner can never verify its own work.
- **`COMPLETED → PENDING`** happens only when recovery routes the run back to an earlier phase. Later-phase work must then be re-run on current evidence.

### Mapping to the workflow (W§4)

| This orchestrator | Workflow v1.1 |
|-------------------|---------------|
| `RECEIVED` (+ gate G1) | `INTAKE`, `G1_REVIEW` |
| `ANALYSING` (+ G2, G3) | `UNDERSTANDING`, `G2_REVIEW`, `EXPLORATION`, `G3_REVIEW` |
| `PLANNING` (+ G4) | `PLANNING`, `G4_REVIEW` |
| `TEST_PLANNING` (+ G5) | `TEST_PLANNING`, `G5_REVIEW` |
| `BUILDING` | `BUILD` |
| `VERIFYING` | `VERIFICATION` |
| `REVIEWING` (+ G6) | `REVIEW` |
| `READY_TO_DELIVER` (+ G7) | `DELIVERY`, `G7_REVIEW` |
| `RECOVERING`, `DELIVERED`, `BLOCKED` | same names |
| task `PENDING` / `READY` | `TODO` |
| task `ASSIGNED` / `IN_PROGRESS` | `IN_PROGRESS`, `READY_FOR_TEST` (awaiting verification) |
| task `COMPLETED` | `VERIFIED` |
| task `FAILED` → `READY` | `REWORK` / `TEST_REWORK` |
| task `BLOCKED` → `PENDING` with a DR | `REDESIGN` |

**Known divergences from the workflow** (to be reconciled in the documents):
1. **No `SUSPENDED` state.** That state isn't in the required list. An escalation therefore ends the run with `block(reason, requires_human=True)` instead of pausing it. This is stricter than W§7.3, not looser.
2. **No `DESCOPED` task state.** Scope reduction is not implemented yet. A task that exhausts its retries and recoveries blocks the run.
3. **No `POLICY_FROZEN` state or `policy_frozen` event.** The frozen policy component isn't built yet, so the first event is `reveal`.
4. **Gates are records, not states.** Each gate is evaluated while the run is in the phase it guards.

## 3. Gates

`evaluate_gate(gate, checks=..., rubric_answers=..., route_phase=...)`:
1. The run must be in the gate's phase, with every task of that phase `COMPLETED`.
2. **Mechanical checks** are callables the orchestrator runs itself. A check passes only if it returns exactly `True`. A check that raises an exception fails.
3. **Rubric answers** come from the Reviewer. An item passes only if its answer is `yes` and every citation verifies: the file exists inside the project and the quote appears in it verbatim. Missing, `no`, `cannot_determine` or unknown items fail.
4. **PASS** if and only if at least one item was evaluated and every item passed. A gate with nothing evaluated cannot pass.
5. **On FAIL:**
   - the failure count increments and the run enters `RECOVERING`, routed to `route_phase` (default: the gate's own phase);
   - the 3rd failure requires a Decision Record recorded *after* the failure before recovery can complete;
   - the 4th failure blocks the run (W§6.3).

When recovery completes to phase P:
- every gate of P or later becomes `STALE`, so it must be re-evaluated;
- every completed task of a phase after P goes back to `PENDING`, so it must re-run.

## 4. Failure, retry and recovery

| Event | Deterministic result |
|-------|----------------------|
| `work_failed` from the owner, or `defect` from the verifier | Task → `FAILED` → `READY` while attempts < `max_task_attempts` (default 3) |
| Attempt limit reached | Task → `BLOCKED`; run → `RECOVERING`. Completing the recovery needs a Decision Record. The task restarts with fresh attempts, up to `max_task_recoveries` (default 2). |
| Invalid hand-off for the current assignment | Rejected and counted. More than `max_handoff_rejections` (default 2) fails the attempt. |
| Stale or duplicate hand-off | Rejected and not counted |
| Any limit exhausted | Run → `BLOCKED`, with a blocked report |
| More than `max_recoveries` (default 10) | Run → `BLOCKED`. This is the global loop backstop. |

All limits are checked again after a restart.

## 5. Evidence and hand-offs

- A role can only execute commands through `capture()`, and only for a task it currently owns or verifies. The orchestrator runs the command and records the real output through the ledger.
- Hand-off claims must cite **orchestrator-recorded execution evidence** (`tool_call`, `test_run` or `negative_control` events):
  - the owner must cite its own executions, and the verifier must cite *its own*;
  - stored hand-off files are claims, not evidence, and cannot be cited.
- Every hand-off, accepted or rejected, is stored byte-for-byte in `evidence/handoffs/` and referenced from its ledger event.

## 6. Persistence and restart

Every state change follows the same order:
1. write `state.next.json` and flush it to disk;
2. append **one** ledger event carrying the `state_digest` of the new state;
3. atomically replace `state.json`.

On `open()`:

| Situation found | Meaning | Action |
|-----------------|---------|--------|
| `state.json` matches the last recorded digest | normal | resume |
| `state.next.json` matches it | crashed after the ledger append | adopt `state.next.json` |
| `state.next.json` doesn't match it | crashed before the append | discard it: that change never happened |
| anything else | state edited or out of sync | `OrchestratorIntegrityError`, refuse to resume |

After resuming:
- tasks that were `ASSIGNED` but never started return to `READY`;
- tasks that were `IN_PROGRESS` are marked failed as "interrupted", which uses up an attempt, so a crash loop cannot run forever;
- pending verifications get a new verification ID, so late results from before the restart are rejected.

**Duplicate execution is prevented by:**
- assignment IDs and verification IDs;
- unique `handoff_id`s;
- refusing hand-offs that arrive after completion;
- the ledger's exclusive lock, so a second orchestrator on the same run fails to open.

## 7. Not yet built
- The agents and the agent runner that calls `assign_next` / `start_task` / `submit_handoff`.
- The model gateway.
- The frozen policy and `policy_frozen` event.
- The full deterministic failure classification (W§8.1).
- Scope reduction (`DESCOPED`).
- `SUSPENDED`.
- Git commit and merge automation.
- The dashboard.
