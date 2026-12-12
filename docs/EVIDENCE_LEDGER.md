# Trust and Evidence Ledger

**Component:** `factory/ledger.py` · **Tests:** `tests/test_ledger.py`
**Implements:** constitution C§8 (Run Ledger), C§9.3 (evidence integrity), Operating Rule OR3; workflow W§0.1 (the orchestrator is the only ledger writer).
**Runtime:** Python 3 standard library only. No dependencies.

---

## 1. What it is

An append-only JSON Lines file (`ledger.jsonl`). Each line is one event, and each event is linked to the previous one by a SHA-256 hash chain. Together with the evidence files it references, the ledger is the factory's record of what actually happened.

## 2. Event format

| Field | Meaning |
|-------|---------|
| `schema` | Event format version (currently `1`). |
| `event_id` | Random UUID, unique within the ledger. |
| `seq` | Sequence number. Starts at 1 and increases by exactly 1 per event. |
| `ts` | UTC timestamp, `YYYY-MM-DDTHH:MM:SS.ffffffZ`, from the orchestrator's clock. |
| `type` | One of the event types in C§8.1 (`reveal`, `commit`, `test_run`, `model_call`, `tool_call`, `gate`, …). |
| `actor` | Whose action is recorded: `orchestrator`, `manager`, `builder`, `tester`, `reviewer` or `human`. This corresponds to `on_behalf_of` in C§8. |
| `recorded_by` | Always `orchestrator`. Any other value fails verification. |
| `run_id` | The run this ledger belongs to. One ledger per run. |
| `task_id` | Task ID (e.g. `T-3`), or `null` when the event is not task-specific. |
| `evidence` | List of `{path, sha256, bytes}` references to files under the evidence root. The **writer** computes these from the actual files. |
| `payload` | Event-specific data (JSON object). |
| `prev_hash` | `hash` of the previous event; 64 zeros for the first event. |
| `hash` | SHA-256 of the event's canonical JSON with the `hash` field removed. |

**Canonical JSON:** keys sorted, no whitespace, UTF-8, NaN and Infinity rejected. The same encoding is used for storage and hashing, so a stored line always re-hashes to its `hash`.

## 3. Rules the code enforces

| Rule | Mechanism |
|------|-----------|
| Only the orchestrator writes | `LedgerWriter` requires an `OrchestratorAuthority`, which only `issue_orchestrator_authority()` produces. Every event carries `recorded_by: orchestrator`. See §5 for what this does and does not protect against. |
| Append-only, never reset | The file is opened with `O_APPEND` only. No code path opens it for rewrite or truncation. Each line is `fsync`ed. |
| Refuse to build on a bad ledger | On open, the writer verifies the whole ledger and every evidence file. On any error it raises `LedgerIntegrityError` and leaves the file byte-for-byte unchanged. Recovery is a recorded failure (FC-2 → `BLOCKED`, W§8.1), never an automatic repair. |
| One writer at a time | An exclusive `flock` lock. A second writer gets `LedgerLockedError`. |
| Evidence, not claims | Evidence is passed as file paths. The writer hashes the files itself and accepts only files inside the evidence root. `capture_command()` executes a command (no shell) and stores its real stdout and stderr byte-for-byte, with its exit code, duration and failure mode (`command_not_found`, `timeout`, `os_error`). Evidence files are created with exclusive-create, so they are never overwritten. |
| Honest usage and cost | `record_model_call()` records `tokens_in` and `tokens_out` only when the provider reported them as non-negative integers; otherwise `"unavailable"`. Invalid values are **rejected, not coerced**. Cost is computed only as tokens × a price table that cites its source, using exact decimals, and only when both counts are known. Otherwise cost is `"unavailable"`. Nothing is estimated. |

## 4. Verification

```bash
python3 -m factory.ledger verify path/to/ledger.jsonl --evidence-root path/to/evidence --run-id RUN --checkpoint-seq N --checkpoint-hash HASH
```

The verifier is read-only. It prints a JSON result and exits with `0` (valid) or `1` (invalid). All flags except the ledger path are optional; supply as many as you have.

| Detected | How |
|----------|-----|
| Altered event | its recomputed hash ≠ stored `hash` |
| Altered event whose own hash was recomputed | the next event's `prev_hash` no longer matches |
| Deleted, inserted, duplicated or reordered events | `seq` must be 1, 2, 3, …; `prev_hash` links break |
| Invalid sequence numbers, even with a consistent chain | explicit `seq` check |
| Malformed, garbage or half-written final line | JSON parsing; missing trailing newline |
| Missing or unexpected fields; invalid values | schema checks |
| Events from another run | `run_id` consistency (and `--run-id`) |
| Altered or deleted evidence files | re-hash against each `{path, sha256, bytes}` (with `--evidence-root`) |
| Tail truncation; complete rewrite | **only** with an external checkpoint (see §5) |

Timestamps that go backwards are reported as **warnings**, not errors. Wall clocks can be adjusted, and order is already guaranteed by `seq` and the chain.

## 5. Limitations — read this

### 5.1 Tamper-evident, not tamper-proof
A hash chain proves that the ledger is **internally consistent**. It does not prove that it is the **original** ledger. Anyone who can write the file can:
- **rewrite everything**, recomputing every hash from the first event onwards, to produce a different but perfectly consistent chain;
- **truncate the tail** cleanly, removing the last events, leaving a shorter consistent chain.

The tests demonstrate both: such ledgers pass structural verification and fail only against a checkpoint.

### 5.2 Writer-side trust
The ledger is only as honest as the process that writes it. If the orchestrator itself is compromised or buggy, it can record false events with valid hashes. The protections are architectural (W§0.1):
- agents never run code in the orchestrator's process;
- agents never receive filesystem, process or git access;
- agents only return structured actions that the orchestrator validates and executes.

`OrchestratorAuthority` is a guardrail against accidental misuse inside the factory's own code. It is not a security boundary: Python code in the same process could construct one.

### 5.3 Other limits
- Evidence files live beside the ledger. Their hashes are chained, so a change to an evidence file is detected, but evidence can be deleted together with the ledger.
- `fsync` protects against process crashes. It cannot protect against storage-hardware failure.
- Locking uses `flock`, which is advisory and local. It does not protect against writers on other machines or on network filesystems.

## 6. Checkpointing the head hash

A **checkpoint** is the pair `(seq, head_hash)` from `LedgerWriter.checkpoint()`. Its value comes from being stored **somewhere the ledger writer cannot later change**. Verifying against an older checkpoint still works after the ledger has grown: the verifier checks that the event at `seq` still has exactly that hash.

**When to checkpoint** (orchestrator, automatically):
1. right after the `reveal` event;
2. after every gate verdict (`gate` event);
3. at `delivery`, whether Delivered or Blocked;
4. before and after any escalation or suspension.

**Where to store checkpoints** (at least one independent of the factory's own machine):
1. **Git:** commit the ledger and evidence at each checkpoint. The commit SHA covers the ledger bytes. Pushing to a remote the factory cannot force-push to makes this external.
2. **Reports:** write the checkpoint into the gate report (`reviews/`) and into the Delivery or Blocked Report, so the delivered artifact names the ledger state it was based on.
3. **An external, append-only location** chosen by the operators. Examples: the submission system, a separate append-only store, or a message posted outside the run. **This is an operator decision.** The factory does not assume any such service exists, and none is configured yet.

**To audit**, run the verifier with `--checkpoint-seq` and `--checkpoint-hash` for every checkpoint you hold. A mismatch means the history was rewritten after that checkpoint. A ledger shorter than a checkpoint's `seq` means events were removed.

## 7. Running the tests

```bash
python3 -m unittest discover -v
```

Run from the repository root.

## 8. Not yet built
This component deliberately does **not** include:
- the orchestrator itself;
- the model gateway (it will call `record_model_call()`);
- git commit automation for checkpoints;
- an external checkpoint store.

No model provider or credential is configured.
