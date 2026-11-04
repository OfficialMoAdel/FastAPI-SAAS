# Tests Module - Agent Guidance

## Overview

The `tests/` directory contains the test suite organized by type and scope. Run all tests with:

```bash
uv run pytest
uv run pytest --cov=src/app --cov-report=html
```

## Directory structure

```
tests/
├── unit/              # Unit tests — isolated component testing
├── e2e/               # End-to-end tests — full flow validation
├── integration/       # Integration tests — module interaction
├── contract/          # Contract tests — API contract validation
├── performance/       # Performance tests — benchmarks and profiling
├── benchmarks/        # Micro-benchmarks — fine-grained metrics
├── benchmark/         # Benchmark scenarios (pytest-benchmark based)
├── load_testing/      # Load testing — stress and capacity
├── core/              # Core infrastructure tests
├── fixtures/          # Shared test fixtures
├── factories/         # Test data factories
└── helpers/           # Test utility functions
```

Root-level support files: `conftest.py` (global fixtures), `pytest_plugin.py` (custom pytest plugin), `perf_baseline_r1_opus.json` (performance baseline).

## Unit tests (`tests/unit/`)

Isolated tests verifying individual components, functions, and classes in complete isolation from external dependencies.

```bash
uv run pytest tests/unit/ -v
```

Key patterns: mock all external dependencies, use `@pytest.fixture` for isolated test data, test both success and failure paths, focus on business logic validation.

## End-to-end tests (`tests/e2e/`)

Full-stack tests validating complete user workflows from request to response, including all integrations.

```bash
uv run pytest tests/e2e/ -v
```

Key patterns: use real database and Redis connections, test complete user journeys, validate external service integrations, include security and isolation tests.

## Integration tests (`tests/integration/`)

Tests verifying interaction between multiple components/modules, focusing on data flow, API contracts, and module-to-module communication.

```bash
uv run pytest tests/integration/ -v
```

## Contract tests (`tests/contract/`)

Tests validating API contracts and external service integrations, ensuring backward compatibility.

```bash
uv run pytest tests/contract/ -v
```

## Performance tests (`tests/performance/`)

Performance testing including benchmarks, load testing, and performance regression detection.

```bash
uv run pytest tests/performance/ -v
uv run pytest tests/performance/ -v --benchmark-only
```

## Benchmarks (`tests/benchmarks/`)

Micro-benchmarks for fine-grained performance measurement of individual functions and components.

```bash
uv run pytest tests/benchmarks/ --benchmark-only
```

## Load testing (`tests/load_testing/`)

Stress testing and capacity planning using Locust.

```bash
uv run locust -f tests/load_testing/locustfile.py --host=http://localhost:8000
```

## Core tests (`tests/core/`)

Tests for core application infrastructure and configuration.

```bash
uv run pytest tests/core/ -v
```

## Fixtures (`tests/fixtures/`)

Shared pytest fixtures for test data and common test utilities, used automatically via `conftest.py`.

## Factories (`tests/factories/`)

Factory classes for generating test data with consistent attributes:

```python
from tests.factories import UserFactory
user = await UserFactory.create_async()
```

## Helpers (`tests/helpers/`)

Utility functions and mock objects for test support.

## Quick reference

| Test type | Command | Purpose |
|-----------|---------|---------|
| All | `uv run pytest` | Full suite |
| Unit | `uv run pytest tests/unit/ -v` | Component isolation |
| E2E | `uv run pytest tests/e2e/ -v` | Full flow validation |
| Integration | `uv run pytest tests/integration/ -v` | Module interaction |
| Contract | `uv run pytest tests/contract/ -v` | API contracts |
| Performance | `uv run pytest tests/performance/ -v` | Performance validation |
| Benchmarks | `uv run pytest tests/benchmarks/ --benchmark-only` | Micro-benchmarks |
| Load | `uv run locust -f tests/load_testing/locustfile.py` | Load testing |

## Best practices

- Name test files with `test_*.py` prefix
- Use descriptive test class names: `TestUserCreation`, `TestAuthLogin`
- Group related tests in classes
- Use descriptive test function names: `test_create_user_success`
- Use `async def` for all database and API tests; always `await` async operations
- Use `AsyncSession` for database operations
- Create reusable fixtures in `conftest.py`; clean up resources in fixtures
- Assert status codes, response shapes, critical fields; test both success and error cases
- Set performance baselines before changes; track regressions with CI/CD
