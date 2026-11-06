# FastAPI SaaS Source Root - Agent Guidance

## Package identity

Source code root containing the FastAPI application, database migrations, and utility scripts for the complete SaaS platform.

## Setup & run

```bash
uv sync
uv run uvicorn src.app.main:app --reload
uv run alembic upgrade head
uv run python src/scripts/create_first_superuser.py
uv run pytest
uv run mypy src/
uv run ruff check src/
```

## Project structure

```
src/
├── app/           # Main FastAPI application (see src/app/AGENTS.md)
├── benchmarks/    # Operator-run perf harnesses (tracked; NOT imported by app/)
├── migrations/    # Database migration files (see src/migrations/AGENTS.md)
├── scripts/       # Setup and utility scripts
└── __init__.py    # Package initialization
```

## Benchmark harnesses

Keep perf measurement harnesses in `src/benchmarks/`. They are operator-run, never imported by `src/app/`, and `__main__`-guarded so they cannot be imported into a test session.

Key rules:

- A `__main__`-guarded harness must never live on an import path a test imports.
- Do not compute percentiles inline — `sorted(v)[int(len(v) * q)]` truncates, so p95 and p99 both return the maximum on small samples.
- Do not measure a per-call cost through your own instrument; the meter becomes the dominant cost. `command_count` subtracts exactly the instrument's own `INFO` call per snapshot pair, so an `INFO` issued by the operation remains visible in the delta.
- Do not assert a mechanism you have not executed. Run the API before describing it.
- Do not retune a declared ceiling to fit a fresh measurement — a `Ceiling` is a specification chosen in advance.
- Do not publish a curated report whose figures cannot be re-derived from the instrument that produced it.
- Do not substantiate a non-duration claim with a duration measurement.

## Script organization

Use async patterns for all database scripts:

```python
from src.app.core.db.database import local_session

async def main():
    async with local_session() as session:
        await create_first_user(session)
```

## Absolute import pattern

Use absolute imports from the project root, never relative:

```python
from src.app.core.config import settings
from src.app.core.db.database import AsyncSession
from src.app.modules.users.models import User
```

## Touch points / key files

- Main app: `src/app/main.py` — FastAPI application factory
- App package: `src/app/__init__.py` — application package initialization
- Migrations: `src/migrations/` — Alembic migration files and configuration
- Migration env: `src/migrations/env.py` — migration environment setup
- Superuser script: `src/scripts/create_first_superuser.py` — create initial admin user
- Tier script: `src/scripts/create_first_tier.py` — create initial subscription tiers
- Project config: `pyproject.toml` — Python project configuration
- Alembic config: `alembic.ini` — database migration configuration
- Environment: `.env.local` — local development secrets

## JIT index hints

```bash
find src/ -name "*.py" -type f
ls src/ src/app/ src/app/modules/ src/app/core/
find src/scripts/ -name "*.py" -type f
find src/migrations/ -name "*.py" -type f
rg -n "from src\." src/scripts/ src/app/
rg -n "from.*config import.*settings" src/
```

## Pre-PR checks

```bash
uv sync
uv run mypy src/
uv run ruff check src/
uv run pytest
uv run alembic upgrade head
uv run python -c "from src.app.main import app; print('App started successfully')"
```

## Development workflow

```bash
uv sync                                    # Install dependencies
uv run alembic upgrade head                   # Run migrations
uv run python src/scripts/create_first_superuser.py  # Create admin
uv run uvicorn src.app.main:app --reload      # Start development server
```
