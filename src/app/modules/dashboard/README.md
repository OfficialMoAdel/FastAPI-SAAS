# dashboard

## Overview
Component package containing __init__.py, router.py, schemas.py, service.py.

## Interface
- router.py:get_dashboard_metrics
- router.py:get_dashboard_metrics [router.get('', response_model=DashboardMetricsResponse)]
- schemas.py:TimeRange
- schemas.py:UserMetrics
- schemas.py:RevenueMetrics
- schemas.py:ActivityMetrics
- schemas.py:DashboardMetricsResponse
- service.py:DashboardService

## Invariants
- None

## Side Effects
- router.py: imports fastapi - FastAPI routing/middleware/response handling
- service.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session

## Verification
- Run: `uv run pytest`
