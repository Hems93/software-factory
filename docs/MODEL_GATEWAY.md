# Model gateway

**Component:** `factory/gateway.py` · **Tests:** `tests/test_gateway.py` (local fake server, no real credentials)
**Rules implemented:**
- only free or open-weight models after the reveal, never Claude or Opus (OR1);
- any OpenAI-compatible URL and key, so switching is one line;
- prompts and logs kept in `factory-logs/`;
- usage recorded honestly (C§8.2).

**Runtime:** Python 3 standard library only.

## Configure (one-line switch)
Set environment variables; `.env.example` lists them all. The minimum is:
```bash
export FACTORY_LLM_BASE_URL=http://localhost:11434/v1   # any OpenAI-compatible endpoint
export FACTORY_LLM_MODEL=your-open-weight-or-free-model
export FACTORY_LLM_API_KEY=...                          # only if the endpoint needs one; never commit it
```
To switch models, change `FACTORY_LLM_MODEL`. Optional settings:
- fallback models;
- per-role models;
- an explicit allowlist;
- timeout and retries;
- a minimum interval between calls, for the shared network;
- JSON mode and a maximum token count.

## What it guarantees
| Guarantee | How |
|-----------|-----|
| No Claude or Opus | A forbidden name can't be configured. It's refused again at call time, before any request is sent. A provider that *answers* with such a model is refused too. Every refusal is recorded as a `failure` event. |
| Allowlist only | Every primary and fallback model must be on the allowlist (by default, the models you configured). |
| Honest usage | `prompt_tokens` and `completion_tokens` are recorded exactly as reported; missing values are recorded as `unavailable`. Cost is `unavailable` unless a price table is supplied. Nothing is estimated. |
| Every call recorded | Success: a `model_call` event in the ledger. Refusal, retries running out or a bad response: a `failure` event listing every attempt. |
| Prompts and responses kept | The full request and response for each call is saved in `evidence/model_calls/`, hashed in the ledger. |
| Readable log | `agent-log.txt`, one line per call: time, ledger number, role, task, model, outcome, latency, tokens, evidence file. |
| Secrets never stored | The API key is redacted everywhere and hidden from the config's printed form. Token-like strings (`Bearer …`, `sk-…`, `ghp_…`, `github_pat_…`, `npm_…`, `_authToken=…`) are redacted from logs and evidence. |
| Rate limits | Retries on 429, 5xx, timeouts and network errors, honouring `Retry-After`, with exponential backoff up to `max_retries`. 4xx errors and malformed answers aren't retried. Optional minimum interval between calls. |
| Validated actions | `request_action()` sends the frozen role brief and output contract, validates the reply against the role contract, retries once with the errors attached, then tries each fallback model. If nothing valid comes back, it records a failure and raises. |
| Restart-safe totals | `usage_totals()` / `usage_from_ledger()` rebuild per-model running totals from the ledger, ready for Factory Floor reporting. |

## In a real run
Create the run workspace **inside the challenge repo** as `factory-logs/`, so the ledger, evidence, prompts and `agent-log.txt` are committed with the work:
```python
o = Orchestrator.create("<challenge-repo>/factory-logs", run_id=..., project_root="<challenge-repo>")
gateway = o.model_gateway(GatewayConfig.from_env())
```

## Not yet built
- The agent loop that calls `request_action` per turn.
- The Factory Floor reporter that sends these totals.
- A price table: cost is reported as unavailable, and the organisers compute it from the model's price.
