# FastAPI SaaS Modules - Agent Guidance

## Package identity

Contains the domain-specific business logic of the SaaS platform. There are 21 feature modules, each self-contained with a standardized structure.

## Module structure

```
src/app/modules/{module_name}/
├── __init__.py          # Package root facade; lazy-exports services, routers, models, crud
├── models.py            # SQLAlchemy models (only if the module owns tables)
├── schemas.py           # Pydantic data models
├── service.py           # Business logic layer
├── router.py            # API endpoint definitions
└── crud.py              # Optional custom CRUD when FastCRUD isn't enough
```

`models.py` is required only when the module owns database tables. Facade/worker/read-only modules omit it (today: `app_configuration`, `dashboard`, `health`, `security`, `tasks`). The module generator scaffolds all six files; delete `models.py` if the module owns no tables.

## Base pattern

Most modules inherit from standardized base classes in `src/app/modules/_base/`:

- `BaseService` and `fetch_page_with_total` (`src/app/modules/_base/service.py`) — standard CRUD orchestration, single-round-trip `COUNT(*) OVER()` paging with automatic SQLAlchemy `Table` primary-key fallback ordering and `validate_offset_limit` (`MAX_OFFSET`) enforcement
- `BaseCreate`, `BaseRead`, `BaseReadUUID`, `BaseUpdate`, `BaseList`, `BaseKeysetPage` (`src/app/modules/_base/schemas.py`) — Pydantic request/response and offset/keyset pagination envelopes
- All `GET` list endpoints must use `Depends(get_pagination_params)` / `Depends(pagination_dependency(...))`, `Depends(cursor_pagination_dependency(...))`, or `Query(..., le=MAX_OFFSET)` / `Query(..., le=MAX_PER_PAGE)` (enforced statically across `src/app/modules/` and `src/app/api/` by `tests/unit/core/test_pagination_domain_error.py`; see `docs/user-guide/api/pagination.md`)

```python
from src.app.modules._base.service import BaseService
from src.app.modules.users.models import User

class UserService(BaseService[User]):
    def __init__(self, db: AsyncSession):
        super().__init__(User, db)
```

## Service layer

Use the service layer for business logic, validation, and error handling. Keep routers thin.

```python
async def create_user(self, user: UserCreate) -> UserRead:
    if await self.crud.exists(email=user.email):
        raise DuplicateError("Email is already registered")
    user_dict = user.model_dump()
    user_dict["hashed_password"] = get_password_hash(password=user_dict["password"])
    return await self.crud.create(object=UserCreateInternal(**user_dict))
```

Never put validation or hashing in the router.

## Cross-module communication

Call the other module directly when you need the result back; publish an event only for cross-cutting fan-out with no caller.

```python
# Request-scoped read — direct call
from src.app.modules.users import UserDirectory
user = await get_user_directory(db).by_id(user_id)

# Cross-cutting fan-out — event bus
from src.app.core.events import event_bus
await event_bus.publish("user.created", {"user_id": str(user.id)})
```

Do not turn a lookup into an event to "decouple" it — an event has no return path. This is enforced by `scripts/checks/cross_module_seams.py`.

## Module imports

Import cross-module services via the package root, never deep paths:

```python
# Right
from src.app.modules.users import UserService
from src.app.modules.tenants import TenantService, get_tenant_service

# Wrong — ruff TID251 flags this
from src.app.modules.users.service import UserService
```

Every module facade lazy-exports its symbols via `__getattr__`, with an `if TYPE_CHECKING:` block so mypy still sees the real classes.

Sanctioned seams: auth → `users.UserService`; rbac + billing webhooks → `users.UserService`; `api/deps` → `users.UserService`; user_preferences → storage service + users crud/cache; dashboard → audit/billing/users models; security → `auth.services.passkey`; tenants ↔ rate_limits models (TYPE_CHECKING backrefs only).

## Redis acquisition

Use the `CacheClient` interface for module caching — never `get_redis`, globals, or direct construction:

```python
from src.app.core.cache.client import cache_client
await cache_client.set(cache_client.tenant_key("feature:flag", tenant_id), "on", ttl=30)
value = await cache_client.get_json(cache_key)
acquired = await cache_client.set_nx(lock_key, "1", ttl=60)
```

In a router, use the FastAPI dependency:

```python
from src.app.core.utils.cache import async_get_redis
redis: Annotated[Redis, Depends(async_get_redis)]
```

Do not `from redis.asyncio import Redis` to construct a client. Importing the `Redis` type for annotations is fine.

## CRUD pattern

Use FastCRUD with minimal wrapper (handled by `BaseService`):

```python
from fastcrud import FastCRUD
from src.app.modules.users.models import User
from src.app.modules.users.schemas import (
    UserCreateInternal, UserUpdate, UserUpdateInternal, UserDelete, UserRead,
)

CRUDUser = FastCRUD[
    User, UserCreateInternal, UserUpdate, UserUpdateInternal, UserDelete, UserRead
]
crud_users = CRUDUser(User)
```

## Async / error handling

All database operations must be async. Raise plain domain exceptions — HTTP mapping is central:

```python
from src.app.shared.exceptions import DuplicateError, ModelNotFoundError
raise DuplicateError("email", values.email)
```

Every domain exception derives from `AppException` (`src/app/shared/exceptions.py`). The old `modules/_base/exceptions.py` shim is deleted — never import it. HTTP translation lives in one place: `src/app/core/errors.py`. Do not hand-roll `HTTPException(409, …)` in a service.

## Common gotchas

- Use absolute imports starting with `src.app.`, never relative
- Pass the model class to `BaseService`
- Strict typing: type every function signature
- UTC: use `datetime.now(UTC)`, never `datetime.utcnow()`

## Pre-PR checks

```bash
uv run pytest tests/modules/test_users.py -v
uv run mypy src/app/modules/users/
uv run ruff check src/app/modules/users/
uv run alembic revision --autogenerate -m "Update users module"
```
