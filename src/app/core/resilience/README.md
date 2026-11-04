# resilience

## Overview
Component package containing __init__.py, breakers.py, db_circuit_breaker.py, registry.py.

## Interface
- breakers.py:DefaultBreaker
- breakers.py:reset_all_circuit_breakers
- breakers.py:default_breakers
- db_circuit_breaker.py:db_circuit_guard
- registry.py:ServiceType
- registry.py:CircuitBreakerSpec
- registry.py:CircuitBreakerRegistry
- registry.py:get_registry
- registry.py:reset_registry
- registry.py:_register_defaults
- registry.py:get_circuit_breaker
- registry.py:create_circuit_breaker
- registry.py:auto_register
- registry.py:get_webhook_breaker

## Invariants
- db_circuit_breaker.py:DB_INFRASTRUCTURE_ERRORS = (OperationalError, SQLAlchemyTimeoutError, DisconnectionErro
- db_circuit_breaker.py: raise ServiceUnavailableError(
- db_circuit_breaker.py: raise ServiceUnavailableError("Database service temporarily degraded. Probing recovery.")
- registry.py:_WEBHOOK_BREAKER_MAX_SCOPES = 1024
- registry.py: raise ValueError(f"Circuit breaker '{name}' already registered")

## Side Effects
- db_circuit_breaker.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session

## Verification
- Run: `uv run pytest`
