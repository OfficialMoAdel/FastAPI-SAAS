"""Canonical rate-limiting package (P3.1).

Single public entry point unifying the GCRA engine, tier/path policy
resolution, identity-keyed security budgets, and request admission.

New callers MUST import from ``src.app.core.rate_limit`` instead of reaching
into ``core.security.budgets``, ``core.security.rate_policy``, or
``core.utils.gcra_rate_limit`` separately.
"""

from __future__ import annotations

from src.app.core.security.budgets import (
    BUDGETS,
    BudgetDef,
    Identity,
    SecurityAction,
    check,
    probe,
)
from src.app.core.security.rate_policy import (
    RateLimitVerdict,
    build_rate_limit_key,
    build_verdict,
    consume,
    resolve_rate_limits,
    uses_gcra,
    window_reset_seconds,
)
from src.app.core.security.request_admission import (
    AdmissionOutcome,
    RequestAdmission,
    RequestAdmissionService,
)
from src.app.core.utils.gcra_rate_limit import (
    GCRARateLimiter,
    GCRARateLimitResult,
    get_gcra_rate_limiter,
    init_gcra_rate_limiter,
    reset_gcra_rate_limiter,
)

__all__ = [
    # GCRA Engine
    "GCRARateLimiter",
    "GCRARateLimitResult",
    "get_gcra_rate_limiter",
    "init_gcra_rate_limiter",
    "reset_gcra_rate_limiter",
    # Policy & Verdict
    "RateLimitVerdict",
    "build_rate_limit_key",
    "build_verdict",
    "consume",
    "resolve_rate_limits",
    "uses_gcra",
    "window_reset_seconds",
    # Security Budgets
    "BUDGETS",
    "BudgetDef",
    "Identity",
    "SecurityAction",
    "check",
    "probe",
    # Edge Admission
    "AdmissionOutcome",
    "RequestAdmission",
    "RequestAdmissionService",
]
