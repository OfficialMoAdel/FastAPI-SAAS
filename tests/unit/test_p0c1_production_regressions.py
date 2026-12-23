"""Regression tests for P0-C1 critical production fixes (10.1, 7.1, 8.1, 23.1, 1.1)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from io import BytesIO
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpcore
import httpx
import pytest
from boto3.s3.transfer import TransferConfig

from src.app.clients.billing.stripe import (
    StripeGateway,
    _stripe_api_key_cache,
    _stripe_api_key_l1_seam,
    invalidate_stripe_api_key_cache,
    invalidate_stripe_api_key_cache_distributed,
)
from src.app.clients.storage.s3_storage import S3Storage
from src.app.modules.billing.lifecycle import (
    extract_invoice_payment_intent_id,
    extract_invoice_subscription_id,
)
from src.app.modules.billing.webhook.handlers.invoices import (
    handle_invoice_payment_failed,
    handle_invoice_payment_succeeded,
)
from src.app.modules.billing.webhook.handlers.refunds import handle_charge_refunded
from src.app.modules.webhooks.delivery import _record_delivery_outcome
from src.app.modules.webhooks.http_client import (
    _PINNED_HOST_IP,
    SSRFSafePoolTransport,
    _PinnedIPNetworkBackend,
)
from src.app.modules.webhooks.models import WebhookDeliveryStatus

# ---------------------------------------------------------------------------
# 10.1: S3Storage.upload imports TransferConfig from boto3.s3.transfer
# ---------------------------------------------------------------------------


class TestP0C1101S3TransferConfigImport:
    @pytest.mark.asyncio
    async def test_s3_upload_succeeds_with_real_boto3_transfer_config(self) -> None:
        mock_client = MagicMock()
        storage = S3Storage(s3_client=mock_client, bucket="prod-bucket", region="us-east-1")
        buf = BytesIO(b"hello-s3")

        result = await storage.upload(file=buf, path="tenants/t1/files/a.txt", mime_type="text/plain")

        assert result.success is True
        assert result.size == 8
        mock_client.upload_fileobj.assert_called_once()
        cfg = mock_client.upload_fileobj.call_args.kwargs["Config"]
        assert isinstance(cfg, TransferConfig)


# ---------------------------------------------------------------------------
# 7.1: Stripe 2025-03-31.basil+ / 2026-11-18.endive invoice payload extraction
# ---------------------------------------------------------------------------


class TestP0C171StripeInvoiceExtraction:
    def test_extract_subscription_id_all_shapes(self) -> None:
        # Legacy top-level
        assert extract_invoice_subscription_id({"subscription": "sub_legacy"}) == "sub_legacy"
        assert extract_invoice_subscription_id({"subscription": {"id": "sub_exp"}}) == "sub_exp"
        # Clover / Endive parent.subscription_details.subscription
        assert (
            extract_invoice_subscription_id(
                {"parent": {"subscription_details": {"subscription": "sub_clover"}}}
            )
            == "sub_clover"
        )
        # Line-item parent fallback
        assert (
            extract_invoice_subscription_id(
                {
                    "parent": None,
                    "lines": {
                        "data": [
                            {"parent": {"subscription_item_details": {"subscription": "sub_line"}}}
                        ]
                    },
                }
            )
            == "sub_line"
        )
        assert extract_invoice_subscription_id({"id": "in_one_off"}) is None

    def test_extract_payment_intent_id_all_shapes(self) -> None:
        # Legacy top-level
        assert extract_invoice_payment_intent_id({"payment_intent": "pi_legacy"}) == "pi_legacy"
        assert extract_invoice_payment_intent_id({"payment_intent": {"id": "pi_exp"}}) == "pi_exp"
        # Clover / Endive payments.data[*].payment.payment_intent (prefers paid/default)
        assert (
            extract_invoice_payment_intent_id(
                {
                    "payments": {
                        "data": [
                            {"status": "open", "payment": {"payment_intent": "pi_open"}},
                            {"status": "paid", "payment": {"payment_intent": "pi_paid"}},
                        ]
                    }
                }
            )
            == "pi_paid"
        )
        assert (
            extract_invoice_payment_intent_id(
                {
                    "payments": {
                        "data": [
                            {"status": "open", "payment": {"payment_intent": {"id": "pi_fallback"}}},
                        ]
                    }
                }
            )
            == "pi_fallback"
        )
        assert extract_invoice_payment_intent_id({"id": "in_unpaid"}) is None

    @pytest.mark.asyncio
    async def test_invoice_succeeded_and_failed_handle_modern_parent_and_payments_payloads(self) -> None:
        tenant_id = uuid4()
        sub_ref = SimpleNamespace(tenant_id=tenant_id, user_id=12, subscription_id=34)
        locked_sub = SimpleNamespace(status="active")

        modern_invoice = {
            "id": "in_modern_1",
            "parent": {"subscription_details": {"subscription": "sub_modern_1"}},
            "payments": {
                "data": [{"status": "paid", "is_default": True, "payment": {"payment_intent": "pi_modern_1"}}]
            },
            "amount_paid": 4900,
            "amount_due": 4900,
            "currency": "usd",
        }

        @asynccontextmanager
        async def _fake_job_tenant_ctx(_tid: Any):
            yield AsyncMock()

        created_records: list[Any] = []

        async def _capture_create(*, db: Any, object: Any, commit: bool = True) -> None:
            created_records.append(object)

        with (
            patch(
                "src.app.modules.billing.webhook.handlers.invoices.find_subscription_by_stripe_id",
                AsyncMock(return_value=sub_ref),
            ) as find_spy,
            patch(
                "src.app.modules.billing.webhook.handlers.invoices.lock_subscription_by_id",
                AsyncMock(return_value=locked_sub),
            ),
            patch("src.app.modules.billing.webhook.job_tenant_context", _fake_job_tenant_ctx),
            patch("src.app.modules.billing.webhook.crud_billing_records.get", AsyncMock(return_value=None)),
            patch("src.app.modules.billing.webhook.crud_billing_records.exists", AsyncMock(return_value=False)),
            patch("src.app.modules.billing.webhook.crud_billing_records.create", side_effect=_capture_create),
            patch("src.app.modules.billing.webhook.crud_user_subscriptions.update", AsyncMock()),
        ):
            await handle_invoice_payment_succeeded(cast(Any, {"data": {"object": modern_invoice}}))
            await handle_invoice_payment_failed(cast(Any, {"data": {"object": modern_invoice}}))

        assert find_spy.await_count == 2
        assert find_spy.await_args_list[0].args == ("sub_modern_1",)
        assert find_spy.await_args_list[1].args == ("sub_modern_1",)
        assert len(created_records) == 2
        assert created_records[0].stripe_payment_intent_id == "pi_modern_1"
        assert created_records[0].status == "succeeded"
        assert created_records[1].stripe_payment_intent_id == "pi_modern_1"
        assert created_records[1].status == "failed"

    @pytest.mark.asyncio
    async def test_charge_refunded_resolves_modern_parent_subscription(self) -> None:
        tenant_id = uuid4()
        sub_ref = SimpleNamespace(tenant_id=tenant_id, user_id=12, subscription_id=34)
        fake_gateway = MagicMock()
        fake_gateway.retrieve_invoice = AsyncMock(
            return_value={
                "id": "in_modern_ref",
                "parent": {"subscription_details": {"subscription": "sub_modern_ref"}},
            }
        )

        @asynccontextmanager
        async def _fake_job_tenant_ctx(_tid: Any):
            yield AsyncMock()

        sum_res = MagicMock()
        sum_res.scalar_one.return_value = 0

        with (
            patch("src.app.clients.billing.stripe.get_payment_gateway", return_value=fake_gateway),
            patch(
                "src.app.modules.billing.webhook.handlers.refunds.find_subscription_by_stripe_id",
                AsyncMock(return_value=sub_ref),
            ) as find_spy,
            patch("src.app.modules.billing.webhook.job_tenant_context", _fake_job_tenant_ctx),
            patch(
                "src.app.modules.billing.webhook.handlers.refunds.execute_scoped",
                AsyncMock(return_value=sum_res),
            ),
            patch("src.app.modules.billing.webhook.crud_billing_records.create", AsyncMock()) as create_spy,
        ):
            event = {
                "data": {
                    "object": {
                        "id": "ch_1",
                        "invoice": "in_modern_ref",
                        "payment_intent": "pi_modern_ref",
                        "amount_refunded": 1500,
                        "currency": "usd",
                        "refunds": {"data": []},
                    }
                }
            }
            await handle_charge_refunded(cast(Any, event))

        find_spy.assert_awaited_once_with("sub_modern_ref")
        create_spy.assert_awaited_once()


# ---------------------------------------------------------------------------
# 8.1: SSOService.process_callback binds rls_context on open DB session
# ---------------------------------------------------------------------------


class TestP0C181SsoCallbackRlsContext:
    @pytest.mark.asyncio
    async def test_process_callback_wraps_tenant_db_queries_in_rls_context(self) -> None:
        from src.app.modules.auth.schemas import SSOProvider
        from src.app.modules.auth.services.sso import SSOService

        tenant_id = uuid4()
        tenant_obj = SimpleNamespace(id=tenant_id, slug="acme", name="Acme", is_active=True)
        events: list[tuple[str, str]] = []

        @asynccontextmanager
        async def _tracking_rls_context(session: Any, tid: str):
            events.append(("rls_enter", tid))
            try:
                yield session
            finally:
                events.append(("rls_exit", tid))

        async def _fake_get_conn(**kwargs: Any):
            events.append(("sso_conn_lookup", str(kwargs["tenant_id"])))
            return SimpleNamespace(id=5, user_id=10)

        mock_manager = AsyncMock()
        mock_manager.consume.return_value = {
            "provider": SSOProvider.GOOGLE.value,
            "redirect_uri": "http://localhost/callback",
            "extra_data": {"tenant_id": str(tenant_id)},
        }

        mock_provider = AsyncMock()
        mock_provider.exchange_code_for_token.return_value = {"access_token": "tok"}
        mock_provider.get_user_info.return_value = SimpleNamespace(
            provider_user_id="google-123",
            email="alice@acme.local",
            email_verified=True,
            name="Alice",
        )

        user_dict = {
            "id": 10,
            "email": "alice@acme.local",
            "username": "alice",
            "tenant_id": str(tenant_id),
            "is_active": True,
            "is_deleted": False,
            "token_version": 1,
        }
        user_model = MagicMock()
        user_model.model_dump.return_value = user_dict
        user_model.email = "alice@acme.local"
        user_model.is_active = True
        user_model.is_deleted = False

        mock_user_dir = MagicMock()
        mock_user_dir.by_id = AsyncMock(return_value=user_model)
        mock_user_dir.auth_info = AsyncMock(return_value=user_model)

        mock_mfa = MagicMock()
        mock_mfa.challenge_if_required = AsyncMock(return_value=None)

        issued = SimpleNamespace(access_token="jwt-access", expires_in=900)

        request = MagicMock()
        request.client = SimpleNamespace(host="127.0.0.1")
        request.headers = {"user-agent": "pytest"}

        svc = SSOService()
        with (
            patch("src.app.core.redis_provider.get_redis", return_value=MagicMock()),
            patch("src.app.modules.auth.services.sso.get_sso_state_manager", return_value=mock_manager),
            patch("src.app.modules.tenants.crud_tenants.get", AsyncMock(return_value=tenant_obj)),
            patch(
                "src.app.modules.auth.services.sso_settings.sso_settings_service.get_decrypted_settings",
                AsyncMock(return_value={"is_enabled": True}),
            ),
            patch.object(SSOService, "_get_provider_instance", return_value=mock_provider),
            patch("src.app.core.db.rls.rls_context", _tracking_rls_context),
            patch(
                "src.app.modules.auth.services.sso.crud_user_sso_connections.get_by_provider_user_id",
                side_effect=_fake_get_conn,
            ),
            patch("src.app.modules.auth.services.sso.crud_user_sso_connections.update", AsyncMock()),
            patch("src.app.modules.auth.services.sso.UserDirectory", return_value=mock_user_dir),
            patch("src.app.modules.auth.services.mfa.get_mfa_service", return_value=mock_mfa),
            patch(
                "src.app.modules.auth.services.sso.TokenIssuer.issue_session",
                AsyncMock(return_value=issued),
            ),
        ):
            res = await svc.process_callback(AsyncMock(), request, SSOProvider.GOOGLE.value, "code", "state")

        assert res.access_token == "jwt-access"
        assert events == [
            ("rls_enter", str(tenant_id)),
            ("sso_conn_lookup", str(tenant_id)),
            ("rls_exit", str(tenant_id)),
        ]


# ---------------------------------------------------------------------------
# 23.1: StripeGateway ExplicitTenant scoping + distributed L1 cache invalidation
# ---------------------------------------------------------------------------


class TestP0C1231StripeGatewayScopedAndDistributedInvalidation:
    @pytest.mark.asyncio
    async def test_webhook_path_without_ambient_tenant_scopes_query_by_tenant_id(self) -> None:
        from src.app.core.tenancy.context import NO_TENANT
        from src.app.core.tenancy.lifecycle import bound_tenant

        invalidate_stripe_api_key_cache()
        tenant_id = uuid4()
        orm_row = SimpleNamespace(tenant_id=tenant_id, encrypted_secret_key="enc-secret")
        res_mock = MagicMock()
        res_mock.scalar_one_or_none.return_value = orm_row

        with (
            bound_tenant(NO_TENANT),
            patch("src.app.core.db.scoped.execute_scoped", AsyncMock(return_value=res_mock)) as exec_spy,
            patch("src.app.core.security.encryption.CredentialEncryption") as enc_cls,
        ):
            enc_cls.return_value.decrypt_column.return_value = "sk_live_tenant_only"
            key = await StripeGateway(db=AsyncMock()).get_api_key(str(tenant_id))

        assert key == "sk_live_tenant_only"
        exec_spy.assert_awaited_once()
        scope = exec_spy.await_args.kwargs["scope"]
        assert scope.tenant_id == tenant_id
        assert scope.reason == "stripe:resolve_api_key"
        assert _stripe_api_key_cache[str(tenant_id)] == "sk_live_tenant_only"

    @pytest.mark.asyncio
    async def test_distributed_invalidation_drops_local_and_publishes_to_peers(self) -> None:
        tenant_id = str(uuid4())
        _stripe_api_key_cache[tenant_id] = "sk_old"

        with patch.object(_stripe_api_key_l1_seam, "publish", AsyncMock()) as pub_spy:
            await invalidate_stripe_api_key_cache_distributed(tenant_id)

        assert tenant_id not in _stripe_api_key_cache
        pub_spy.assert_awaited_once_with(tenant_id)

        # Simulate peer worker receiving the Pub/Sub message.
        _stripe_api_key_cache[tenant_id] = "sk_stale_on_peer"
        _stripe_api_key_l1_seam.handle(tenant_id)
        assert tenant_id not in _stripe_api_key_cache


# ---------------------------------------------------------------------------
# 1.1: SSRFSafePoolTransport AsyncNetworkBackend IP pinning + 421 retry
# ---------------------------------------------------------------------------


class TestP0C111WebhookTlsPoolPinningAnd421Retry:
    @pytest.mark.asyncio
    async def test_pinned_network_backend_routes_tcp_to_resolved_ip_without_rewriting_url(self) -> None:
        wrapped = AsyncMock(spec=httpcore.AsyncNetworkBackend)
        wrapped.connect_tcp = AsyncMock(return_value=MagicMock(spec=httpcore.AsyncNetworkStream))
        backend = _PinnedIPNetworkBackend(wrapped)

        token = _PINNED_HOST_IP.set(("tenant-a.internal", "203.0.113.50"))
        try:
            await backend.connect_tcp(host="tenant-a.internal", port=443, timeout=5.0)
            # Different hostname must NOT be hijacked to tenant-a's pinned IP.
            await backend.connect_tcp(host="tenant-b.internal", port=443, timeout=5.0)
        finally:
            _PINNED_HOST_IP.reset(token)

        assert wrapped.connect_tcp.await_args_list[0].kwargs["host"] == "203.0.113.50"
        assert wrapped.connect_tcp.await_args_list[1].kwargs["host"] == "tenant-b.internal"

    @pytest.mark.asyncio
    async def test_transport_preserves_original_hostname_origin_and_sets_sni(self) -> None:
        transport = SSRFSafePoolTransport()
        assert isinstance(transport._pool._network_backend, _PinnedIPNetworkBackend)

        observed: list[tuple[str, str | None, tuple[str, str] | None]] = []

        async def _fake_super(self: Any, request: httpx.Request) -> httpx.Response:
            observed.append(
                (
                    request.url.host,
                    request.extensions.get("sni_hostname"),
                    _PINNED_HOST_IP.get(),
                )
            )
            return httpx.Response(200, request=request)

        try:
            with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", _fake_super):
                url_a = httpx.URL(scheme="https", host="domain-a.internal", path="/hook")
                url_b = httpx.URL(scheme="https", host="domain-b.internal", path="/hook")
                req_a = httpx.Request("POST", url_a, extensions={"resolved_ip": "198.51.100.10"})
                req_b = httpx.Request("POST", url_b, extensions={"resolved_ip": "198.51.100.10"})
                await transport.handle_async_request(req_a)
                await transport.handle_async_request(req_b)
        finally:
            await transport.aclose()

        # Pool origins stay distinct per real hostname (no TLS/SNI pool aliasing),
        # while the ContextVar carries the pinned IP only during the call.
        assert observed == [
            ("domain-a.internal", "domain-a.internal", ("domain-a.internal", "198.51.100.10")),
            ("domain-b.internal", "domain-b.internal", ("domain-b.internal", "198.51.100.10")),
        ]
        assert _PINNED_HOST_IP.get() is None

    @pytest.mark.asyncio
    async def test_http_421_is_retried_not_marked_permanently_failed(self) -> None:
        delivery = SimpleNamespace(
            id=uuid4(),
            tenant_id=uuid4(),
            attempt_count=0,
            max_attempts=5,
            status=WebhookDeliveryStatus.PENDING,
            response_status=None,
            response_status_code=None,
            response_body=None,
            error_message=None,
            next_retry_at=None,
            delivered_at=None,
        )
        breaker = MagicMock()
        breaker.record_failure = AsyncMock()
        response = SimpleNamespace(status_code=421, content=b"Misdirected Request")

        retry_tuple = await _record_delivery_outcome(
            db=AsyncMock(),
            delivery=cast(Any, delivery),
            breaker=breaker,
            probe_claimed=None,
            response=response,
            circuit_error=None,
            http_error=None,
        )

        assert delivery.status == WebhookDeliveryStatus.PENDING
        assert retry_tuple is not None
        assert retry_tuple[0] == delivery.id
