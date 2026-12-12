# software-factory

An autonomous software factory. Give it a repository and a problem statement, and four roles — **Manager, Builder, Tester, Reviewer** — take it from analysis to tested, pushed software, with no hands on the keyboard.

- **Deterministic control:** a plain-code orchestrator owns every state change, quality gate, retry, commit and push. Models only write content, through validated JSON actions.
- **Evidence, not claims:** every command, test run and model call (prompt and response) goes into a hash-chained ledger. Test counts are read from real output.
- **Independent checks:** the Tester verifies the Builder's work with its own runs, and can't be overridden. A fresh, read-only Reviewer must quote evidence. Gates block delivery.
- **Any free or open-weight model:** any OpenAI-compatible endpoint works, and switching is one environment variable.
- **Honest reporting:** live status to a dashboard, plus `FACTORY.md` and a full trail committed with the work.

**Start here:** [INSTRUCTION.md](INSTRUCTION.md).

Design documents:
- [FACTORY_CONSTITUTION.md](FACTORY_CONSTITUTION.md) and [FACTORY_WORKFLOW.md](FACTORY_WORKFLOW.md), the governing documents;
- `docs/`, one page per component.

Python 3.9+, standard library only. MIT licence.
