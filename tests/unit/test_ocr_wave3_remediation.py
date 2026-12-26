"""Regression tests for Unified OCR Remediation Plan — Wave 3 (P3-1 through P3-15)."""

from __future__ import annotations

import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from src.app.clients.storage.azure_storage import AzureBlobStorage
from src.app.core.env_validator import EnvironmentValidator, ValidationSeverity
from src.app.core.guard.ip_rules import _EpochTrackingIPTTLCache
from src.app.core.observability.metrics import ApplicationMetrics, _normalize_breaker_label
from src.app.core.runtime import StartupPhase, compose_phases
from src.app.core.security.api_key_identity import api_key_revocation_tombstone_payload
from src.app.core.security.session_manager import SessionManager
from src.app.core.tenancy.cache import publish_tenant_l1_invalidation
from src.app.core.utils.rate_limit import RateLimiter
from src.app.core.utils.retry import with_fallback
from src.app.modules.ai.sessions import _SESSION_CREATE_LOCKS, _session_quota_lock, _SessionLockEntry
from src.app.modules.audit_logs.trail import _coerce_user_id
from src.app.modules.billing.router import PortalSessionRequest
from src.app.modules.notifications.recovery import _accepts_kwarg
from src.app.modules.tenants.invitations_service import _is_duplicate_invitation_integrity_error
from src.app.modules.tiers.entitlement import resolve_path_limit
from src.app.modules.webhooks.delivery import _record_delivery_outcome
from src.app.modules.webhooks.http_client import SSRFPinningUnavailableError
from src.app.modules.webhooks.models import WebhookDeliveryStatus


def test_wave3_p3_2_azure_blob_path_allows_dot_prefixed_segment_and_rejects_traversal() -> None:
    assert AzureBlobStorage._validate_blob_path("..cache/x.bin") == "..cache/x.bin"
    with pytest.raises(ValueError, match="Invalid blob path"):
        AzureBlobStorage._validate_blob_path("../escape.bin")
    with pytest.raises(ValueError, match="Invalid blob path"):
        AzureBlobStorage._validate_blob_path("a/../escape.bin")


@pytest.mark.asyncio
async def test_wave3_p3_4_session_refresh_rejects_unexpected_status_and_coerce_user_id_bounded() -> None:
    fake_redis = AsyncMock()
    fake_redis.evalsha = AsyncMock(return_value=[b"unknown_reply", b"0"])
    mgr = SessionManager(redis_client=fake_redis, session_ttl_seconds=3600)
    res = await mgr.refresh_session(user_id=7, session_id="sid-1", device_info="{}")
    assert res == {"registered": False, "reason": "lua_error"}

    # Cyclic dict and MagicMock must NOT cause RecursionError
    cyclic: dict = {}
    cyclic["id"] = cyclic
    assert _coerce_user_id(cyclic) is None
    assert _coerce_user_id(MagicMock()) is None
    assert _coerce_user_id({"id": 42}) == "42"
    assert _coerce_user_id(SimpleNamespace(id=99)) == "99"


def test_wave3_p3_5_and_p3_6_kwarg_detection_and_ip_cache_pop_kwargs() -> None:
    def _with_kw(nid, *, retry_count=0):
        return (nid, retry_count)

    def _without_kw(nid):
        return nid

    assert _accepts_kwarg(_with_kw, "retry_count") is True
    assert _accepts_kwarg(_without_kw, "retry_count") is False

    c = _EpochTrackingIPTTLCache(maxsize=10, ttl=60)
    assert c.pop("missing", default=None) is None


def test_wave3_p3_7_invitation_integrity_error_ignores_token_hash_collision() -> None:
    class _Orig(Exception):
        pgcode = "23505"

    tok_collision = IntegrityError(
        "INSERT INTO tenant_invitations ...",
        {},
        _Orig('duplicate key value violates unique constraint "ix_tenant_invitations_token_hash"'),
    )
    email_collision = IntegrityError(
        "INSERT INTO tenant_invitations ...",
        {},
        _Orig('duplicate key value violates unique constraint "uq_tenant_invitations_pending_tenant_email"'),
    )
    assert _is_duplicate_invitation_integrity_error(tok_collision) is False
    assert _is_duplicate_invitation_integrity_error(email_collision) is True


@pytest.mark.asyncio
async def test_wave3_p3_8_corrupt_tier_cache_evicted_and_gcra_degraded_bool() -> None:
    del_spy = AsyncMock()
    with (
        patch(
            "src.app.core.cache.client.cache_client.get_json",
            AsyncMock(return_value={"data": [{"path": "/x", "limit": "bad", "period": 60}]}),
        ),
        patch("src.app.core.cache.client.cache_client.delete", del_spy),
        patch("src.app.core.redis_provider.get_redis", return_value=MagicMock()),
    ):
        fake_db = AsyncMock()
        res_obj = MagicMock()
        res_obj.scalar_one_or_none.return_value = None
        fake_db.execute = AsyncMock(return_value=res_obj)
        limit, period = await resolve_path_limit(fake_db, tier_id=3, path="/x", default=(5, 60))
    assert (limit, period) == (5, 60)
    del_spy.assert_awaited_once_with("rate_limits:tier:3")

    # MagicMock `degraded` attribute must NOT be treated as degraded=True
    fake_gcra = MagicMock()
    fake_gcra.check_rate_limit = AsyncMock(
        return_value=MagicMock(is_limited=False, remaining=9, retry_after=0)
    )
    with patch("src.app.core.utils.gcra_rate_limit.get_gcra_rate_limiter", return_value=fake_gcra):
        is_lim, rem, retry, degraded = await RateLimiter().check_rate_limit_algorithm_with_status("k", 10, 60)
    assert (is_lim, rem, retry, degraded) == (False, 9, 0, False)

    # Dynamic bool reraise_on_fallback_failure works with with_fallback
    dynamic_flag: bool = False
    out = await with_fallback(
        AsyncMock(side_effect=RuntimeError("p")),
        AsyncMock(side_effect=RuntimeError("f")),
        reraise_on_fallback_failure=dynamic_flag,
    )
    assert out is None


@pytest.mark.asyncio
async def test_wave3_p3_9_and_p3_10_session_lock_typed_and_ssrf_pinning_non_retryable() -> None:
    _SESSION_CREATE_LOCKS.clear()
    tid = uuid4()
    fake_cache = MagicMock()
    fake_cache.client = None
    with patch("src.app.core.cache.client.cache_client", fake_cache):
        async with _session_quota_lock(tid, 5):
            assert isinstance(_SESSION_CREATE_LOCKS[(str(tid), 5)], _SessionLockEntry)

    # Non-str slug in publish_tenant_l1_invalidation does not escape
    fake_redis = AsyncMock()
    with patch("src.app.core.tenancy.cache.get_redis", return_value=fake_redis):
        await publish_tenant_l1_invalidation(uuid4())  # type: ignore[arg-type]

    # SSRFPinningUnavailableError marks delivery FAILED without scheduling retry
    delivery = SimpleNamespace(
        id=uuid4(),
        attempt_count=0,
        status=WebhookDeliveryStatus.PENDING,
        response_body=None,
        error_message=None,
    )
    breaker = MagicMock(record_failure=AsyncMock())
    pending = await _record_delivery_outcome(
        db=AsyncMock(),
        delivery=delivery,  # type: ignore[arg-type]
        breaker=breaker,
        probe_claimed=None,
        response=None,
        circuit_error=None,
        http_error=SSRFPinningUnavailableError("pinning inactive"),
    )
    assert pending is None
    assert delivery.status == WebhookDeliveryStatus.FAILED
    breaker.record_failure.assert_not_awaited()


@pytest.mark.asyncio
async def test_wave3_p3_12_to_p3_15_tombstone_env_runtime_metrics_and_portal_url() -> None:
    # P3-12: shared tombstone payload
    assert json.loads(api_key_revocation_tombstone_payload()) == {"is_active": False, "revoked": True}

    # P3-13: env_validator accepts Pydantic bool tokens ('on'/'off')
    with patch.dict(
        os.environ,
        {
            "ENVIRONMENT": "production",
            "DB_WORKERS": "4",
            "CRUD_ADMIN_ENABLED": "off",
            "CRUD_ADMIN_REDIS_ENABLED": "off",
            "FRONTEND_URL": "https://app.example.com",
        },
        clear=False,
    ):
        errs = [
            r
            for r in EnvironmentValidator._check_production_settings()
            if r.key == "CRUD_ADMIN_REDIS_ENABLED" and r.severity == ValidationSeverity.ERROR
        ]
        assert errs == []

    # P3-13: runtime startup_failure preserves original boot exception even if teardown cancels
    async def _good_start() -> None:
        pass

    async def _cancel_teardown() -> None:
        raise asyncio.CancelledError("teardown interrupted")

    async def _bad_start() -> None:
        raise ValueError("db connection refused")

    phases = [
        StartupPhase(name="ok", startup=_good_start, teardown=_cancel_teardown),
        StartupPhase(name="boom", startup=_bad_start),
    ]
    with pytest.raises(ValueError, match="db connection refused"):
        async with compose_phases(phases, teardown_on_startup_failure=True):
            pass

    # P3-14: generalized breaker label cardinality bound & escaped JSON labels
    assert _normalize_breaker_label("webhook:ep-123") == "webhook"
    assert _normalize_breaker_label("tenant:abc-123") == "tenant"
    m = ApplicationMetrics()
    m.set_labeled_gauge("r1_circuit_breaker_state", {"breaker": "webhook"}, 1.0)
    all_m = m.get_all_metrics()
    assert '{breaker="webhook"}' in all_m["labeled_gauges"]["r1_circuit_breaker_state"]

    # P3-15: PortalSessionRequest delegates cleanly to validate_portal_return_url
    from src.app.core.config import settings

    with patch.object(settings.app, "FRONTEND_URL", ""):
        assert PortalSessionRequest(return_url="/billing").return_url == "/billing"
        with pytest.raises(ValueError):
            PortalSessionRequest(return_url="/\\evil.com")
