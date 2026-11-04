# admin

## Overview
Component package containing __init__.py, initialize.py, views.py.

## Interface
- initialize.py:_get_db_session
- initialize.py:create_admin_interface
- views.py:_sync_hash_password
- views.py:PostCreateAdmin
- views.py:register_admin_views

## Invariants
- None

## Side Effects
- initialize.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session

## Verification
- Run: `uv run pytest`
