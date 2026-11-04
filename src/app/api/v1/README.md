# v1

## Overview
Component package containing __init__.py, admin_group.py, billing.py, core.py. Child subdirectories: admin.

## Interface
- __init__.py:get_v1_router
- [admin](./admin/README.md)

## Invariants
- None

## Side Effects
- __init__.py: imports fastapi - FastAPI routing/middleware/response handling

## Verification
- Run: `uv run pytest`
