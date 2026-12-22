# SaveBox — instructions for AI agents

> Внутренние документы (`Project_Master.md`, `PROGRESS.md`, `docs/product`, `docs/business`, `docs/process`, `docs/archive`, `AUDIT.md`) хранятся у владельца и в публичный репозиторий не выкладываются.

Read before any work, in this order:
1. `PROJECT_RULES.md` — mandatory rules: skills (§3), model roles and orchestration (§4), honesty, security, definition of done.
2. `Project_Master.md` — product decisions (§36), hypotheses (§31), invariants (§35).
3. `docs/product/TZ.md` — requirements and acceptance.
4. `skills/README.md` — load every skill that fits the task; create a skill if a repeating task has none.
5. `PROGRESS.md` — current status and blockers.

Commands:
- tests: `pytest -q` (all green) and `python -m pyflakes savebox tests scripts` (no output)
- run locally: `python -m savebox` with a `.env` (see `.env.example`)

Hard rules (details in PROJECT_RULES.md):
- Plan with roles before any task of 3+ steps (lead / Sonnet / Haiku); second-agent review for money, quotas, security.
- Never bypass DRM, logins, paywalls or anti-bot protection; no proxies to avoid bans; no user cookies.
- Secrets never in chat, repository or logs.
- Do not claim a site is supported without a dated row in `docs/engineering/SOURCES.md`.
- Every feature: `.env` switch + metric in `/stats` + rollback threshold in `Project_Master.md` §31.
- Answer the owner in Russian; code, commands and UI identifiers in English.
