# app_configuration

## Overview
Component package containing __init__.py, router.py, schemas.py, service.py.

## Interface
- router.py:get_app_configuration
- router.py:get_app_configuration [router.get('', response_model=AppConfigurationResponse)]
- schemas.py:ThemeConfig
- schemas.py:FeaturesConfig
- schemas.py:APIConfig
- schemas.py:AppConfigurationResponse
- service.py:AppConfigurationService

## Invariants
- None

## Side Effects
- router.py: imports fastapi - FastAPI routing/middleware/response handling

## Verification
- Run: `uv run pytest`
