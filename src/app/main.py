"""FastAPI SaaS application entry point.

Thin composition root (P3-#15): the app factory, the lifespan, and the
middleware stack. All startup/shutdown orchestration lives in
``src.app.composition`` (``lifespan_with_admin`` + phases); nothing is
wired here.
"""

from dotenv import load_dotenv

load_dotenv()

from fastapi.responses import ORJSONResponse

from src.app.api import get_router
from src.app.composition import create_application, lifespan_with_admin
from src.app.core.config import settings
from src.app.core.guard import resolve_guard_order

app = create_application(
    router=get_router(),
    settings=settings,
    lifespan=lifespan_with_admin,
    default_response_class=ORJSONResponse,
)


# Middleware stack: single wiring point is core/guard/ordering.py
# (GUARD_ORDER, innermost → outermost registration; LIFO execution).
# Production request flow (6 layers):
#   CORS → RequestID → BodyLimit → SecurityHeaders → RateLimit → Tenant → Handler
# (QueryProfiler is mounted inside RequestID only in LOCAL when enabled).
# Pinned by tests/unit/test_middleware_order.py (R1-16 / Phase 2).
for _mw_cls, _mw_kwargs in resolve_guard_order(settings):
    app.add_middleware(_mw_cls, **_mw_kwargs)

# Admin mounting moved to lifespan


# OpenAPI custom schema (single wiring point in api/openapi.py)
from src.app.api.openapi import setup_custom_openapi

setup_custom_openapi(app)
