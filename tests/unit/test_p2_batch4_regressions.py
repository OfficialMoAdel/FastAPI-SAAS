"""Regression tests for Priority 2 Batch 4 (items 7.4, 9.4, 21.4, 22.4, 23.4)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import Response
from sqlalchemy.exc import IntegrityError

# =============================================================================
# [7.4] Billing webhook idempotency: no job_bypass_context, IntegrityError on
#       vanished-row re-insert -> IN_FLIGHT, and 409 JSON media_type
# =============================================================================


class TestP2Batch4BillingIdempotency:
    @pytest.mark.asyncio
    async def test_vanished_row_second_insert_integrity_error_returns_in_flight(self) -> None:
        from src.app.modules.billing.webhook import idempotency as idem

        db = AsyncMock()
        db.commit = AsyncMock(
            side_effect=[
                IntegrityError("dup1", "dup1", "dup1"),
                None,
                IntegrityError("dup2", "dup2", "dup2"),
            ]
        )
        db.rollback = AsyncMock()
        db.add = MagicMock()
        update_result = MagicMock(rowcount=0)
        select_result = MagicMock()
        select_result.scalar_one_or_none.return_value = None
        db.execute = AsyncMock(side_effect=[update_result, select_result])

        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=db)
        ctx.__aexit__ = AsyncMock(return_value=False)

        with (
            patch.object(idem._pkg, "local_session", return_value=ctx),
            patch.object(
                idem._pkg,
                "job_bypass_context",
                side_effect=AssertionError("global webhook_events must not call job_bypass_context"),
            ),
        ):
            res = await idem._db_idempotency_check("evt_race", "tok-1")

        assert res is idem.EventLockResult.IN_FLIGHT
        assert db.rollback.await_count == 2

    @pytest.mark.asyncio
    async def test_stripe_webhook_409_response_sets_json_media_type(self) -> None:
        from src.app.modules.billing.router import stripe_webhook
        from src.app.modules.billing.webhook.ingest import WebhookInFlight

        req = MagicMock()
        req.body = AsyncMock(return_value=b"{}")
        req.headers = {"Stripe-Signature": "sig"}

        with (
            patch("src.app.modules.billing.router.get_client_ip", return_value="1.2.3.4"),
            patch(
                "src.app.modules.billing.router.ingest_webhook",
                new=AsyncMock(side_effect=WebhookInFlight(event_id="evt_busy")),
            ),
        ):
            resp = await stripe_webhook(req)

        assert resp.status_code == 409
        assert resp.media_type == "application/json"


# =============================================================================
# [9.4] AI /chat/stream rate-limit headers & user-scoped locked session quota
# =============================================================================


class TestP2Batch4AiRouterAndSessions:
    @pytest.mark.asyncio
    async def test_chat_completion_stream_forwards_rate_limit_headers(self) -> None:
        from src.app.modules.ai.router import chat_completion_stream
        from src.app.modules.ai.schemas import ChatCompletionRequest

        resp = Response()
        resp.headers["X-RateLimit-Limit"] = "60"
        resp.headers["X-RateLimit-Remaining"] = "59"
        resp.headers["X-RateLimit-Period"] = "60"
        resp.headers["X-RateLimit-Reset"] = "45"

        mock_service = MagicMock()

        async def _fake_stream(*_args: Any, **_kwargs: Any) -> Any:
            yield {"content": "hi", "done": True}

        mock_service.complete_stream = _fake_stream
        user = SimpleNamespace(id=7)

        with patch("src.app.modules.ai.router.get_chat_completion_service", return_value=mock_service):
            stream_resp = await chat_completion_stream(
                session_id=1,
                request=ChatCompletionRequest(message="hello"),
                response=resp,
                current_user=user,  # type: ignore[arg-type]
                db=AsyncMock(),
            )

        assert stream_resp.headers["x-ratelimit-limit"] == "60"
        assert stream_resp.headers["x-ratelimit-remaining"] == "59"
        assert stream_resp.headers["x-ratelimit-reset"] == "45"
        assert stream_resp.headers["cache-control"] == "no-cache"

    @pytest.mark.asyncio
    async def test_create_session_counts_per_user_within_tenant(self) -> None:
        from src.app.modules.ai.schemas import ChatSessionCreate
        from src.app.modules.ai.sessions import ChatSessionService

        tenant = SimpleNamespace(id=uuid4())
        svc = ChatSessionService(AsyncMock())

        with (
            patch("src.app.modules.ai.service.get_current_tenant", return_value=tenant),
            patch("src.app.modules.ai.service.crud_chat_sessions") as mock_crud,
        ):
            mock_crud.count = AsyncMock(return_value=1)
            mock_crud.create = AsyncMock(return_value={"id": 12})
            mock_crud.get = AsyncMock(
                return_value={"id": 12, "tenant_id": tenant.id, "user_id": 42, "title": "t", "model": "gemma3"}
            )
            created = await svc.create_session(42, ChatSessionCreate(title="t", model="gemma3"), tier_name="free")

        assert created["id"] == 12
        mock_crud.count.assert_awaited_once_with(db=svc.db, tenant_id=tenant.id, user_id=42)


# =============================================================================
# [21.4] Feature flag pipelined per-key UNLINK & cached/guarded resolve_path_limit
# =============================================================================


class TestP2Batch4FeatureFlagsAndTiers:
    @pytest.mark.asyncio
    async def test_purge_registry_caches_uses_per_key_pipelined_unlink(self) -> None:
        from src.app.modules.feature_flags.service import FeatureFlagService

        svc = FeatureFlagService(AsyncMock())
        pipe = MagicMock()
        pipe.unlink = MagicMock()
        pipe.delete = MagicMock()
        pipe.execute = AsyncMock(return_value=[])
        pipe.__aenter__ = AsyncMock(return_value=pipe)
        pipe.__aexit__ = AsyncMock(return_value=False)

        fake_client = MagicMock()
        fake_client.scan = AsyncMock(
            side_effect=[
                (0, ["tenant:a:feature:beta", "tenant:b:feature:beta"]),
                (0, ["tenant:a:feature_value:beta"]),
                (0, []),
            ]
        )
        fake_client.pipeline = MagicMock(return_value=pipe)

        with patch("src.app.modules.feature_flags.service.cache_client") as mock_cc:
            mock_cc.client = fake_client
            await svc._purge_registry_caches("beta")

        pipe.delete.assert_not_called()
        unlinked = [c.args[0] for c in pipe.unlink.call_args_list]
        assert unlinked == [
            "tenant:a:feature:beta",
            "tenant:b:feature:beta",
            "tenant:a:feature_value:beta",
        ]
        pipe.execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_resolve_path_limit_uses_tier_cache_before_db(self) -> None:
        from src.app.modules.tiers.entitlement import resolve_path_limit

        db = AsyncMock()
        cached_payload = {
            "data": [
                {"path": "/api/v1/webhooks/{endpoint_id}/test", "limit": 25, "period": 120},
            ]
        }

        with patch("src.app.core.cache.client.cache_client") as mock_cc:
            mock_cc.client = object()
            mock_cc.get_json = AsyncMock(return_value=cached_payload)
            limit, period = await resolve_path_limit(db, 3, "/api/v1/webhooks/{endpoint_id}/test")

        assert (limit, period) == (25, 120)
        db.execute.assert_not_awaited()


# =============================================================================
# [22.4] Unscoped UserService.create predicate & tenant_id=None in batch_ids
# =============================================================================


class TestP2Batch4UsersUnscopedAndBatchIds:
    @pytest.mark.asyncio
    async def test_unscoped_user_create_filters_email_and_username_and_tenant_null(self) -> None:
        from src.app.modules.users.models import User
        from src.app.modules.users.schemas import UserCreate
        from src.app.modules.users.service import UserService

        db = AsyncMock()
        svc = UserService(db)
        captured: list[Any] = []

        created_user = MagicMock(spec=User)
        created_user.id = 77
        created_user.email = "root@example.com"
        created_user.username = "rootadmin"
        created_user.tenant_id = None

        async def _fake_exec_scoped(stmt: Any, **_kwargs: Any) -> Any:
            captured.append(stmt)
            res = MagicMock()
            if len(captured) == 1:
                res.scalar.return_value = None  # duplicate check
            else:
                res.scalar_one_or_none.return_value = created_user
            return res

        user_in = UserCreate(
            name="Root Admin",
            username="rootadmin",
            email="root@example.com",
            password="StrongPassword1!",
        )
        with (
            patch("src.app.modules.users.service.get_current_tenant", return_value=None),
            patch("src.app.modules.users.service.execute_scoped", new=AsyncMock(side_effect=_fake_exec_scoped)),
            patch.object(svc.crud, "create", new=AsyncMock()),
            patch("src.app.core.utils.background_task.create_safe_task"),
        ):
            out = await svc.create(user=user_in, hashed_password_override="hash")

        assert out is created_user
        assert len(captured) == 2
        read_sql = str(captured[1].compile(compile_kwargs={"literal_binds": True}))
        assert "user.email = 'root@example.com' AND" in read_sql or "users.email = 'root@example.com' AND" in read_sql
        assert "username = 'rootadmin'" in read_sql
        # P1 (R1-74): User.tenant_id is NOT NULL, so unscoped read-back must never emit tenant_id IS NULL.
        assert "tenant_id IS NULL" not in read_sql

    @pytest.mark.asyncio
    async def test_invalidate_user_cache_batch_includes_none_tenant_users_in_batch_ids(self) -> None:
        from src.app.modules.users.cache import UserCacheInvalidator

        pipe = MagicMock()
        pipe.delete = MagicMock()
        pipe.set = MagicMock()
        pipe.execute = AsyncMock(return_value=[])
        pipe.__aenter__ = AsyncMock(return_value=pipe)
        pipe.__aexit__ = AsyncMock(return_value=False)
        fake_redis = MagicMock()
        fake_redis.pipeline = MagicMock(return_value=pipe)

        captured_log_ctx: dict[str, Any] = {}

        async def _fake_exhaustion(fn: Any, *, log_context: dict[str, Any], **_kwargs: Any) -> None:
            captured_log_ctx.update(log_context)
            await fn()

        users = [{"id": 501, "email": "su@example.com", "username": "superuser", "tenant_id": None}]
        with (
            patch("src.app.modules.users.cache.get_redis", return_value=fake_redis),
            patch("src.app.modules.users.cache.get_current_tenant", return_value=None),
            patch("src.app.modules.users.cache.invalidate_with_exhaustion", side_effect=_fake_exhaustion),
            patch("src.app.modules.users.cache._auth_info_l1_seam.publish_many", new=AsyncMock()),
        ):
            await UserCacheInvalidator.invalidate_user_cache_batch(users)

        assert captured_log_ctx["user_ids"] == ["501"]


# =============================================================================
# [23.4] Admin audits, Pub/Sub circuit-breaker reset, monitoring timeout
# =============================================================================


class TestP2Batch4AdminAuditPubSubAndTimeout:
    @pytest.mark.asyncio
    async def test_circuit_breaker_reset_broadcasts_over_pubsub_and_handler_resets_local(self) -> None:
        from src.app.core.resilience import registry as reg_mod
        from src.app.core.utils.circuit_breaker import CircuitBreaker, CircuitState

        reg = reg_mod.get_registry()
        breaker = CircuitBreaker(name="pubsub_test_cb", failure_threshold=1)
        await breaker.record_failure(RuntimeError("trip"))
        assert breaker.state == CircuitState.OPEN
        reg.register("pubsub_test_cb", breaker)
        try:
            with patch.object(reg_mod._circuit_breaker_reset_channel, "publish", new=AsyncMock()) as pub:
                assert await reg.reset("pubsub_test_cb") is True
                pub.assert_awaited_once_with("pubsub_test_cb")

            # Re-open and verify incoming Pub/Sub message resets locally
            await breaker.record_failure(RuntimeError("trip again"))
            assert breaker.state == CircuitState.OPEN
            reg_mod._on_circuit_breaker_reset_message("pubsub_test_cb")
            assert breaker.state == CircuitState.CLOSED
        finally:
            reg.unregister("pubsub_test_cb")

    @pytest.mark.asyncio
    async def test_admin_endpoints_emit_audit_events(self) -> None:
        from src.app.api.v1.admin.circuit_breakers import reset_all_circuit_breakers, reset_circuit_breaker
        from src.app.api.v1.admin.jobs import clear_dlq

        req = MagicMock()
        actor = {"id": 99}

        with (
            patch("src.app.api.v1.admin.jobs.get_job_monitor") as mock_mon,
            patch("src.app.api.v1.admin.jobs.get_client_ip", return_value="127.0.0.1"),
            patch("src.app.api.v1.admin.jobs.audit", new=AsyncMock()) as jobs_audit,
        ):
            mock_mon.return_value.clear_dlq = AsyncMock(return_value=True)
            await clear_dlq(request=req, current_user=actor)
        assert jobs_audit.await_args.kwargs["action"] == "admin.dlq_cleared"
        assert jobs_audit.await_args.kwargs["user_id"] == 99

        with (
            patch("src.app.api.v1.admin.circuit_breakers.get_registry") as mock_reg,
            patch("src.app.api.v1.admin.circuit_breakers.get_client_ip", return_value="127.0.0.1"),
            patch("src.app.api.v1.admin.circuit_breakers.audit", new=AsyncMock()) as cb_audit,
        ):
            mock_reg.return_value.reset = AsyncMock(return_value=True)
            mock_reg.return_value.reset_all = AsyncMock(return_value=3)
            await reset_circuit_breaker("db", request=req, current_user=actor)
            await reset_all_circuit_breakers(request=req, current_user=actor)
        actions = [c.kwargs["action"] for c in cb_audit.await_args_list]
        assert actions == ["admin.circuit_breaker_reset", "admin.circuit_breakers_reset_all"]

    @pytest.mark.asyncio
    async def test_check_worker_queue_enforces_timeout_on_hung_queue_size(self) -> None:
        from src.app.api.monitoring import check_worker_queue

        async def _hang() -> int:
            await asyncio.sleep(60)
            return 0

        with (
            patch("src.app.core.utils.queue.pool", object()),
            patch("src.app.core.utils.queue.get_queue_size", side_effect=_hang),
            patch("src.app.api.monitoring.asyncio.wait_for", side_effect=TimeoutError("timed out")) as wf,
        ):
            res = await check_worker_queue()

        assert res["status"] == "unhealthy"
        assert res["error"] == "TimeoutError"
        wf.assert_awaited_once()
        assert wf.await_args.kwargs["timeout"] == 5.0
