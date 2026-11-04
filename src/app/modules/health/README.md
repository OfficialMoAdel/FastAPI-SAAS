# health

## Overview
Component package containing __init__.py, router.py.

## Interface
- router.py:health
- router.py:ready
- router.py:health [router.get('/health', response_model=HealthCheck)]
- router.py:ready [router.get('/ready', response_model=ReadyCheck)]

## Invariants
- router.py:STATUS_HEALTHY = 'healthy'
- router.py:STATUS_UNHEALTHY = 'unhealthy'
- router.py:LOGGER = logging.getLogger(__name__)

## Side Effects
- router.py: imports fastapi - FastAPI routing/middleware/response handling
- router.py: imports redis - Redis access
- router.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session

## Verification
- Run: `uv run pytest`
