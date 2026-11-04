# config

## Overview
Component package containing __init__.py, app.py, auth.py, cache.py, crypt.py, database.py, environment.py, integrations.py, performance.py, security.py, services.py.

## Interface
- __init__.py:Settings
- app.py:AppSettings
- auth.py:FirstUserSettings
- auth.py:AuthSettings
- cache.py:TestSettings
- cache.py:RedisCacheSettings
- cache.py:ClientSideCacheSettings
- crypt.py:CryptSettings
- database.py:DatabaseConfigMixin
- database.py:SQLiteSettings
- database.py:MySQLSettings
- database.py:PostgresSettings
- environment.py:EnvironmentOption
- environment.py:EnvironmentSettings
- environment.py:StorageSettings
- environment.py:CORSSettings
- integrations.py:ArqSettings
- integrations.py:BillingSettings
- integrations.py:AISettings
- performance.py:EventSettings
- performance.py:R1UnifiedSettings
- performance.py:PerformanceSettings
- performance.py:TelemetrySettings
- performance.py:QueryProfilerSettings
- security.py:SecuritySettings
- security.py:AttackDetectionSettings
- services.py:RedisQueueSettings
- services.py:DefaultRateLimitSettings
- services.py:CRUDAdminSettings
- services.py:EmailSettings
- services.py:WebhookSettings

## Invariants
- __init__.py:_RAW_ENV_KEYS
- __init__.py:_RAW_ENV_KEYS = _RAW_ENV_KEYS | frozenset(os.environ.keys())
- __init__.py:_FLAT_ACCESSOR_WARNED
- __init__.py: raise ValueError(
- __init__.py: raise AttributeError(f"'{self.__class__.__name__}' object has no attribute '{name}'")
- app.py:_DEFAULT_LOG_DIR = Path(__file__).resolve().parents[4] / 'logs'
- auth.py:KNOWN_LEAKED_ADMIN_PASSWORDS
- auth.py: raise ValueError("ADMIN_PASSWORD matches a value that leaked into git history. Generate a new one.")
- auth.py: raise ValueError("Password must contain at least one lowercase letter")
- auth.py: raise ValueError("Password must contain at least one uppercase letter")
- auth.py: raise ValueError("Password must contain at least one digit")
- auth.py: raise ValueError("Password must contain at least one special character (@$!%*?&)")
- crypt.py:KNOWN_LEAKED_SECRET_KEYS
- crypt.py: raise ValueError("SECRET_KEY must be set and non-empty")
- crypt.py: raise ValueError(
- database.py:KNOWN_LEAKED_POSTGRES_PASSWORDS
- database.py: raise ValueError(
- services.py: raise ValueError(

## Side Effects
- __init__.py: uses os.environ - reads/writes process environment variables
- __init__.py: uses load_dotenv - loads .env file into environment
- performance.py: uses publish( - publishes events/messages
- performance.py: uses enqueue - enqueues background jobs

## Verification
- Run: `uv run pytest`
