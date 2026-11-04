# App Configuration Module - Agent Guidance

## Package identity

Provides frontend application configuration data including theme settings, feature flags, and API details. Exposes a public endpoint that returns configuration data needed by the frontend to initialize properly — theme settings, enabled features, API version information, and system status.

## Endpoint

**`GET /api/v1/app_configuration`**

Get frontend application configuration. Not required (public endpoint). Tenant header not required (exempt from tenant middleware). Response: `AppConfigurationResponse`.

Example response:

```json
{
  "app_name": "FastAPI SaaS",
  "app_version": "1.0.0",
  "environment": "production",
  "theme": {
    "primary_color": "#3B82F6",
    "secondary_color": "#10B981",
    "dark_mode_enabled": true,
    "default_theme": "light"
  },
  "features": {
    "sso_enabled": true,
    "passkey_enabled": true,
    "magic_link_enabled": true,
    "billing_enabled": true,
    "ai_enabled": true,
    "webhooks_enabled": true,
    "storage_enabled": true,
    "audit_logs_enabled": true,
    "multi_tenancy_enabled": true
  },
  "api": {
    "version": "1.0.0",
    "base_url": "/api/v1",
    "websocket_url": null
  },
  "maintenance_mode": false
}
```

## Module structure

```
src/app/modules/app_configuration/
├── __init__.py         # Module exports
├── router.py           # API routes
├── schemas.py          # Pydantic models
└── service.py          # Business logic
```

## Schemas

**ThemeConfig** — frontend theme configuration: `primary_color` (hex), `secondary_color` (hex), `dark_mode_enabled` (bool), `default_theme` ("light" or "dark").

**FeaturesConfig** — feature flags indicating which modules are enabled: `sso_enabled`, `passkey_enabled`, `magic_link_enabled`, `billing_enabled`, `ai_enabled`, `webhooks_enabled`, `storage_enabled`, `audit_logs_enabled`, `multi_tenancy_enabled`.

**APIConfig** — API configuration: `version`, `base_url`, `websocket_url`.

**AppConfigurationResponse** — combines all configs plus `app_name`, `app_version`, `environment`, `maintenance_mode`.

## Implementation notes

This endpoint is exempt from authentication and tenant requirements because the frontend needs configuration before user login, no sensitive data is exposed, and it is added to `TENANT_EXEMPT_PATHS` in the tenant middleware.

Configuration is pulled from multiple sources — settings from environment variables (`settings.app.APP_NAME`, `settings.env.ENVIRONMENT`), and module detection (hardcoded based on installed modules). Theme values and `maintenance_mode` are emitted from schema defaults, not environment variables — `THEME_*` and `MAINTENANCE_MODE` have no effect here.

## Service layer

`AppConfigurationService.get_configuration() -> AppConfigurationResponse` reads settings from environment variables, detects which feature modules are installed, builds theme configuration, constructs API metadata, and returns the combined configuration.

```python
from src.app.modules.app_configuration.service import app_configuration_service
config = await app_configuration_service.get_configuration()
```

## Testing

```bash
uv run pytest tests/unit/modules/app_configuration/test_app_configuration.py -v
```

Test coverage: public endpoint accessibility (no auth required), response structure validation, theme configuration format, feature flags presence and types, API configuration structure, OpenAPI documentation, service layer logic.

App configuration is included in the frontend compatibility test suite:

```bash
uv run pytest tests/integration/test_frontend_compatibility.py::TestFrontendCompatibility::test_app_configuration_endpoint_exists -v
```

## Environment variables

```bash
APP_NAME="My SaaS App"
APP_VERSION="2.0.0"
ENVIRONMENT=production
```

`APP_NAME` and `APP_VERSION` come from `settings.app`; `ENVIRONMENT` comes from `settings.env`.

## Security considerations

Safe to expose: application name and version, environment type, theme colors, feature availability flags, API version.

Not safe: database connection strings, API keys or secrets, internal service URLs, user data, rate limit values.

`maintenance_mode` is currently hardcoded to `False`. The field exists in the response so clients can render maintenance UI against a stable contract, but the backend does not enforce maintenance mode. Adding real enforcement requires an explicit configuration source.

## Pre-PR checks

```bash
uv run mypy src/app/modules/app_configuration/ && \
uv run ruff check src/app/modules/app_configuration/ && \
uv run pytest tests/unit/modules/app_configuration/ -v
```
