# INSTRUCTION.md — running the software factory

A command-line tool. You start a job by giving it a repository and a problem statement. It then works on its own, hands off. You follow it with `status`, on the big screen, or in the trail it commits.

## 1. Requirements
- Python 3.9+ (standard library only; nothing to `pip install`)
- Git, Node 22+, pnpm 10, Docker (for the app's database), Playwright Chromium (`npx playwright install chromium`)
- A GitHub token with access to the challenge repository (`gh auth login`, or `GITHUB_TOKEN`)
- An OpenAI-compatible model endpoint serving a **free or open-weight model**

## 2. Configure (environment variables)
Copy the names from `.env.example`, then set them in your shell. **Never commit real values.**

```bash
export FACTORY_LLM_BASE_URL=http://localhost:11434/v1   # any OpenAI-compatible endpoint
export FACTORY_LLM_MODEL=<model name>                   # switching model = changing this line
export FACTORY_LLM_API_KEY=<key, if the endpoint needs one>
export FACTORY_FLOOR_URL=<big-screen server address>     # optional live reporting
export FACTORY_FLOOR_TOKEN=<team token>
export FACTORY_FORBIDDEN_NAMES=<names that must never appear in public output>
```

Optional settings:
- **Commands:** `FACTORY_CMD_<STEP>` overrides any command the factory discovered. Steps: `INSTALL`, `DB_UP`, `DB_RESET`, `TEST`, `TYPECHECK`, `BUILD`, `E2E`, `DEV`.
- **Agents:** `FACTORY_MAX_TURNS` limits turns per role invocation, and `FACTORY_ALLOWED_EXECUTABLES` lists the programs agents may run.
- **Models:** `FACTORY_LLM_FALLBACK_MODELS` adds backup models, and `FACTORY_LLM_MIN_INTERVAL_S` sets a minimum gap between calls for shared networks.

Models whose names contain "claude" or "opus" are refused.

## 3. Check the machine
```bash
python3 -m factory check
```
Every line must say `ok`. The check never prints a secret. Then prove the live connections:
```bash
python3 -m factory ping-model     # one real call to your free/open model
python3 -m factory report-test    # stages + heartbeat to the big screen (add --with-done only if told to)
```

## 4. Start a job

**Easiest: the Hems Factory app.** Run it, then open http://127.0.0.1:8770:
```bash
python3 -m factory app
```
- **Overview:** readiness, with each fix to do.
- **Start a job:** paste the repo URL and the problem statement.
- **Jobs:** every job and its state.
- **Job view:** live agents, tasks, gates, tests and usage. Questions from the factory appear here with an answer box.

It runs on your computer only. The model and big-screen settings must be exported in the same terminal before you run `python3 -m factory app`.

**Or from the command line:**
```bash
python3 -m factory run --repo https://github.com/<owner>/<repo>.git --problem problem.md --workdir ~/jobs/job-1
```
- `problem.md` holds the problem statement exactly as given.
- `--workdir` must be an empty folder. The repository is cloned into `<workdir>/repo`.
- If the factory has a question, it appears in **this terminal**. Type an answer, or press Enter to let it decide. It records either way. A person never edits files or commits.

## 5. Follow the job
```bash
python3 -m factory status --workdir ~/jobs/job-1
```
This shows the stage, gate results, every task with its owner and status, model usage, ledger integrity, and the last agent actions.

For a live view in your browser, run this in a second terminal and open http://127.0.0.1:8765:
```bash
python3 -m factory dashboard --workdir ~/jobs/job-1
```
It shows the stages, what each agent (Manager, Builder, Tester, Reviewer) is doing right now, the task board, gates, tests, model usage, human interventions and a live activity feed. It's read-only and only reachable from your own computer.

The stages, which are also shown on the big screen:

| Stage | What happens | Gate |
|-------|--------------|------|
| received | Clone, then a baseline of install, database, existing tests, types and build | G1 |
| analysing | Manager writes `factory-logs/PROBLEM_BRIEF.md` (users, needs, success criteria) and records the chosen approach | G2 (a reviewer checks it), G3 |
| planning | Manager writes `PLAN.md` and creates Builder tasks (each verified by the Tester) plus browser-test tasks | G4 |
| test_planning | Tester writes `TEST_PLAN.md` from the brief and plan, not from code | G5 |
| building | Builder implements one task at a time; the Tester verifies it independently; each verified task is committed and pushed to `main`; new GitHub issues become new stories | — |
| verifying | Browser tests are written; database reset, tests, types, build and end-to-end tests are re-run | — |
| reviewing | A Reviewer in a fresh, read-only context answers evidence-backed questions | G6 |
| ready_to_deliver | `FACTORY.md` is written; `main` is checked from a fresh clone | G7, then `done` |
| recovering | After a failed gate: a decision is recorded and fix tasks are planned; the limits stop endless loops | — |

## 6. If you need to restart
Stop it (Ctrl+C) and continue with:
```bash
python3 -m factory resume --workdir ~/jobs/job-1
```
State is saved after every step. Interrupted work is retried within its limits, and `done` is only sent when the run has really finished.

## 7. The trail (what judges and you can read)
Everything is in `factory-logs/` inside the challenge repository, committed with the work:
- `ledger.jsonl` — a hash-chained record of every step, model call, command, test run, commit and gate;
- `evidence/model_calls/` — every prompt and response, with secrets redacted;
- `agent-log.txt` — one readable line per model call;
- `PROBLEM_BRIEF.md`, `PLAN.md`, `TEST_PLAN.md`, `BASELINE.md`;
- `FACTORY.md` (at the repo root) — how the factory worked, tested itself, decided, got stuck, and what it cost.

To verify the ledger yourself:
```bash
python3 -m factory.ledger verify <workdir>/repo/factory-logs/ledger.jsonl --evidence-root <workdir>/repo/factory-logs/evidence
```

## 8. Developing the factory
```bash
python3 -m unittest discover -v
```
The suite needs no network, model or credentials. To include the real-browser test, set `FACTORY_RUN_BROWSER_TESTS=1`.
