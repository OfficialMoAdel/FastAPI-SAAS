# FastAPI SaaS Boilerplate - Agent Guidance

## Project snapshot

FastAPI SaaS boilerplate with modular architecture, async/await patterns, and comprehensive auth/rate limiting. Uses SQLAlchemy 2.0 + Pydantic v2 + Redis + PostgreSQL. Each feature module has its own AGENTS.md.

## Setup commands

```bash
uv sync
uv run uvicorn src.app.main:app --reload
uv run mypy src/
uv run ruff check
uv run pytest
uv run alembic upgrade head
uv run python scripts/checks/module_structure.py
uv run python scripts/checks/log_templates.py
uv run python scripts/checks/comment_grease.py
uv run python scripts/checks/mutation_response_models.py
uv run python scripts/checks/doc_paths.py
uv run python scripts/checks/migration_safety.py
```

## Module generator

```bash
uv run python -m src.scripts.create_module products --fields 'name:str,price:Decimal,quantity:int'
uv run python -m src.scripts.create_module products --dry-run
uv run python -m src.scripts.create_module tags --fields 'name:str,color:str' --no-tenant
uv run python -m src.scripts.create_module products --force
```

Field types: `str`, `int`, `bool`, `float`, `Decimal`, `datetime`, `text`, `json`, `uuid`. Add `?` for optional fields (e.g., `description:text?`).

## Conventions

- Code style: ruff formatting, mypy strict type checking
- Async/await: all endpoints and database operations are async
- Imports: use `src.app.` absolute imports, never relative
- Config: all config via Pydantic Settings, never hardcoded values
- Commits: conventional commits (`feat:`, `fix:`, `docs:`, etc.)
- PRs: must pass type check, lint, and tests

## Security

- Never commit tokens or API keys
- Use `.env.local` for local secrets
- Secrets use the `SECRET_` environment prefix
- PII: Pydantic validators for sensitive data
- JWT: refresh token pattern, access tokens stored in Redis

## Directory map

- `src/app/modules/` — 21 feature modules (see `src/app/modules/AGENTS.md`)
- `src/app/core/` — infrastructure (see `src/app/core/AGENTS.md`)
  - `src/app/core/config/` — grouped Pydantic settings package, not a flat `config.py`
  - `src/app/core/events/` — event bus package (`bus.py` holds `EventBus`)
  - `src/app/core/security/` — security layer (see `src/app/core/security/AGENTS.md`)
  - `src/app/core/db/` — database layer (see `src/app/core/db/AGENTS.md`)
- `src/app/api/` — API versioning and deps (see `src/app/api/AGENTS.md`)
  - `src/app/api/v1/core.py`, `v1/billing.py`, `v1/admin_group.py` — v1 router aggregators
- `src/app/clients/` — outbound adapters (billing, notifications, storage)
- `src/app/composition.py` — `create_application()` (line 431) and `lifespan_with_admin`
- `src/app/main.py` — thin composition root; imports from `composition.py`, adds middleware stack, registers exception handlers
- `src/app/core/setup.py` — lifecycle building blocks (`create_redis_cache_pool`, `resolve_create_tables_on_start`, …); does not define the app factory
- `src/app/shared/exceptions.py` — domain exceptions (`AppException`); translated to HTTP in `src/app/core/errors.py`
- `src/app/admin/` — CRUDAdmin mount (see `src/app/admin/AGENTS.md`)
- `src/app/middleware/` — middleware stack (see `src/app/middleware/AGENTS.md`)
- `tests/` — test suite (see `tests/AGENTS.md`)
- `src/migrations/` — Alembic migrations (see `src/migrations/AGENTS.md`)
- `scripts/` — ops/perf scripts; `scripts/checks/` — CI gates; `src/scripts/` — setup scripts; `src/benchmarks/` — perf harnesses

## Doc pointer integrity

Every rooted path (`src/…`, `tests/…`, `scripts/…`, `docs/…`, `.github/…`) in any AGENTS.md or ARCHITECTURE.md is a claim the path exists, enforced by:

```bash
uv run python scripts/checks/doc_paths.py
```

Fix a failing pointer or add a reasoned `ALLOWLIST` entry. The gate is mandatory — `.github/workflows/tests.yml` runs it on every push and PR, and `tests/unit/scripts/test_doc_gate_wiring.py` fails if a paths filter is reintroduced.

## Architecture

- Modular monolith. `main.py` imports `create_application` and `lifespan_with_admin` from `composition.py`, adds the middleware stack (registration order in `src/app/core/guard/ordering.py::GUARD_ORDER`, LIFO execution), and registers exception handlers. Do not add setup logic to `main.py` — extend `composition.py` or `core/setup.py`.
- Outbound integrations (Stripe, SMTP, storage) live behind adapters in `src/app/clients/`; services never import vendor SDKs directly. Only `clients/billing/stripe.py` and `billing/webhook/client.py` may `import stripe` (enforced by `tests/core/test_stripe_adapter_boundary.py`).
- AI providers are deliberately NOT in `src/app/clients/` (see ADR-0007). They use plain `httpx`; `openai`/`anthropic` are declared dependencies but imported nowhere.
- Errors: domain exceptions derive from `AppException` and are translated to HTTP centrally in `src/app/core/errors.py`. Services stay HTTP-free.

## Definition of done

- `uv run mypy src/` passes
- `uv run ruff check` passes
- `uv run pytest` passes
- Migrations created if needed
- Documentation updated for new endpoints
- Every touched module's AGENTS.md updated in the same change (or a note why it is still accurate)
- `uv run python scripts/checks/doc_paths.py` exits 0
- Error handling with proper HTTP status codes
- Pydantic schemas validate all input/output

## Core dependencies

FastAPI, SQLAlchemy 2.0, Pydantic v2, FastCRUD, Redis, ARQ, Alembic, CRUDAdmin

## Development workflow

1. Create feature branch from `main`
2. Implement module following existing patterns
3. Add tests with pytest
4. Run type checking and linting
5. Test database migrations
6. Create PR with conventional commit message
7. Ensure CI passes before merge

## Coding standards

- Use service classes for business logic; functions only for small pure utilities
- Type hints on all function signatures
- Pydantic v2 models over raw dicts
- Module structure: `router.py`, `service.py`, `models.py`, `schemas.py`, `crud.py`
- Lowercase with underscores for files and directories
- Receive an Object, Return an Object (RORO) pattern where applicable
- `def` for sync, `async def` for async
- Guard clauses and early returns for error handling
- `HTTPException` for expected errors; custom error factories for consistency

## Restrictions

- No Docker execution: do not run `docker run`, `docker-compose up`, or `docker build`
- You may edit `Dockerfile` or `docker-compose.yml` only
- Local dev via `uvicorn` or `python`, not Docker
# Beads workflow integration

This project uses **bd (beads)** for issue tracking. Run `bd prime` for full workflow context and commands.

Issues live in `.beads/` as a local Dolt DB. `bv` (beads_viewer) is a graph-aware triage tool that auto-discovers JSONL exports like `.beads/issues.jsonl`.

Rules:
- Use `bd remember` for persistent knowledge, not ad hoc files like MEMORY.md.
- The tracker CLI is `bd`. Do not run multiple trackers on the same workspace.
- Do not infer the tracker from the JSONL filename alone.
- No temporary markdown lists or plans in context; use beads for tracking.
- Check `.agents/skills/beads/SKILL.md` if installed for detailed guidance.

## Quick start

### Start of session

```bash
bd ready --json
bd list --status in_progress --json
bv --robot-triage
```

### During work

```bash
bd update <id> --claim --json
bd create "Bug description" -t bug -d "Details" --json
bd dep add <child-id> <parent-id>
```

### End of session

```bash
bd close <id> --json
bd export -o .beads/issues.jsonl
```

After closing work: run quality gates if code changed, summarize changes and closed issues, wait for user approval before git commit/push.

## Session management

One issue per session to avoid context window exhaustion:

1. `bd ready` then pick one task.
2. `bd update <id> --claim`.
3. Implement only that task.
4. `bd close <id>`.
5. Exit with fresh context.

## Using bv for triage

`bv` is a graph-aware triage engine with precomputed metrics (PageRank, betweenness, critical path, cycles, HITS, eigenvector, k-core).

`bv` handles what to work on (triage, priority, planning). The tracker CLI (`bd`) handles creating, claiming, modifying, and closing beads.

Only use `--robot-*` flags. Bare `bv` launches an interactive TUI that blocks the session.

### Robot commands

| Command | Purpose |
|---------|---------|
| `bv --robot-triage` | Start here: quick_ref, recommendations, quick_wins, blockers, project_health, commands |
| `bv --robot-next` | Single top pick plus claim command |
| `bv --robot-plan` | Parallel execution tracks with unblocks lists |
| `bv --robot-priority` | Priority misalignment detection with confidence |
| `bv --robot-insights` | Full metrics: PageRank, betweenness, HITS, eigenvector, critical path, cycles, k-core |
| `bv --robot-alerts` | Stale issues, blocking cascades, priority mismatches |
| `bv --robot-suggest` | Hygiene: duplicates, missing deps, label suggestions, cycle breaks |
| `bv --robot-diff --diff-since <ref>` | Changes since ref: new/closed/modified issues |
| `bv --robot-graph [--graph-format=json\|dot\|mermaid]` | Dependency graph export |

### Scoping and filtering

```bash
bv --robot-plan --label backend
bv --robot-insights --as-of HEAD~30
bv --recipe actionable --robot-plan
bv --recipe high-impact --robot-triage
```

### TOON output format

```bash
bv --robot-graph --format toon
bv --robot-triage --format toon --stats
```

TOON is 7% smaller than JSON for `--robot-graph` but 9 to 15% larger for nested payloads.

Recommendations may include blocked or assigned work. `triage.quick_ref.top_picks` reflects snapshot readiness. Inspect tracker state before execution since analysis does not reserve work.

## Command reference

### Discovery

```bash
bd ready --json
bd list --json
bd list --assignee @me --json
bd list --status in_progress --json
bd show <id> --json
bd blocked
bd dep tree <id>
```

### Create

```bash
bd create "Title" -t <type> -p <priority> -d "Details" --json
bd create "Task" --parent bd-<epic-id>
bd create "Bug" --discovered-from bd-5
```

### Update

```bash
bd update <id> --claim --json
bd update <id> --status <status> --json
bd update <id> --assignee @me --json
```

### Dependencies

```bash
bd dep add <issue> <depends-on>
bd dep add bd-123 --blocks bd-456
```

### Close

```bash
bd close <id> --json
bd close <id1> <id2> --json
```

### Sync

```bash
bd sync
bd export -o .beads/issues.jsonl
```

Always sync before `git pull`/`git push`, switching machines, multi-agent coordination, or starting a new session.

## ID hierarchy

- `<EPIC_ID>` (epic) e.g. `bd-a3f8`
- `<EPIC_ID>.1` (task) e.g. `bd-a3f8.1`
- `<EPIC_ID>.1.1` (sub-task) e.g. `bd-a3f8.1.1`

```bash
bd create "Feature X" -t epic
bd create "Sub-task" --parent bd-<epic-id>
```

## Status, priority, and types

Status flow: `open` → `in_progress` → `closed`, with `blocked` as a branch.

Priority levels (use numbers, not words):
- P0 = critical
- P1 = high
- P2 = medium
- P3 = low
- P4 = backlog

```bash
bd create "Task" -p 0
bd update bd-123 --status blocked --reason "Waiting for API"
```

Issue types: task, bug, feature, epic, chore, docs, question.

## Multi-agent and automation

```bash
bd update bd-123 --status in_progress --assignee @me
bd list --status in_progress
bd ready --json | jq -r '.[0].id'
```

## Sync and git policy

Issues live in a local Dolt DB. Sync uses `refs/dolt/data` on the git remote. `.beads/issues.jsonl` is a passive export.

### Agent context profiles

Conservative/Minimal (default): use `bd` for task tracking. Do not run git commits, pushes, or Dolt remote sync unless asked. Report changed files and suggest next commands at handoff.

Team-maintainer (opt-in only): quality gates, commit, and push allowed only if the repository opts in.

Explicit user or orchestrator instructions override these profiles.

Tracker commands do not grant permission to commit or push application code. Follow this repository's own git and tracker instructions. If it says "commit only when asked," that overrides generic workflow advice.

## Workflow pattern summary

1. Triage: `bv --robot-triage` to find actionable work.
2. Verify: check the tracker's `show`/`ready` output before claiming.
3. Claim: `bd update <id> --claim --json`.
4. Work: implement one issue per session.
5. Complete: `bd close <id> --json`.
6. Sync: `bd export -o .beads/issues.jsonl`.
7. Exit: fresh context for next session.

## Concepts

- Dependencies: issues can block other issues. `bd ready --json` shows unblocked work.
- Priority: use numbers 0 to 4 (P0 to P4).
- Types: task, bug, feature, epic, chore, docs, question.
- Blocking: `bd dep add <issue> <depends-on>`.
- Session management: one issue per session.
- Sync: always sync before git operations or switching contexts.