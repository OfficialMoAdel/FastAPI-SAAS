"""Regression tests for P0-C2 critical fixes (13.1, 18.1, 18.2, 19.1, 12.1, 12.2)."""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from pydantic import SecretStr
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import src.app.models  # noqa: F401
from src.app.clients.notifications.smtp import SMTPProvider, _SMTPConnectionPool
from src.app.core.db.database import Base
from src.app.core.events.bus import EventBus
from src.app.core.events.outbox import (
    OutboxEvent,
    OutboxStatus,
    drain_outbox_batch,
    enqueue_outbox_event,
)
from src.app.core.events.priority import EventPriority
from src.app.modules.api_keys.models import APIKey
from src.app.modules.audit_logs import AuditLog
from src.app.modules.audit_logs import service as audit_service
from src.app.modules.auth.models import TenantSSOProvider
from src.app.modules.notifications.models import NotificationStatus
from src.app.modules.notifications.recovery import (
    NOTIFICATION_RECOVERY_MIN_AGE_MINUTES,
    recover_stuck_notifications,
)
from src.app.modules.rbac.models import Role, UserRole
from src.app.modules.storage.models import File
from src.app.modules.tenants.gdpr_service import GDPRService, _redact_audit_details
from src.app.modules.tenants.models import Tenant, TenantMembership
from src.app.modules.users.models import User
from src.app.modules.webhooks.models import WebhookEndpoint

# ---------------------------------------------------------------------------
# 13.1 (+ 13.2): Outbox strict publish & batch-enqueue return propagation
# ---------------------------------------------------------------------------


class TestP0C2131OutboxStrictPublish:
    @pytest.mark.asyncio
    async def test_drain_outbox_retries_when_critical_handler_fails(self) -> None:
        """P0-C2 (13.1): a failing CRITICAL handler must trigger outbox retry, never PUBLISHED."""
        engine = create_async_engine(
            "sqlite+aiosqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        bus = EventBus()

        async def _failing_handler(data: dict[str, Any]) -> None:
            raise RuntimeError("downstream webhook consumer crashed")

        bus.register_handler("tenant.offboarded", _failing_handler)

        try:
            async with maker() as session:
                tenant = Tenant(name="Outbox Strict", slug="outbox-strict", is_active=True)
                session.add(tenant)
                await session.commit()
                await session.refresh(tenant)

                row = await enqueue_outbox_event(
                    session,
                    event_name="tenant.offboarded",
                    payload={"slug": "outbox-strict"},
                    tenant_id=tenant.id,
                    priority=EventPriority.CRITICAL,
                    max_attempts=3,
                )
                await session.commit()

                with patch("src.app.core.events.event_bus", bus):
                    res = await drain_outbox_batch(session)

                assert (res.claimed, res.published, res.retried, res.dead_lettered) == (1, 0, 1, 0)
                await session.refresh(row)
                assert row.status == OutboxStatus.PENDING.value
                assert row.attempts == 1
                assert row.last_error is not None
        finally:
            await engine.dispose()

    @pytest.mark.asyncio
    async def test_publish_async_propagates_false_from_batch_sync_fallback(self) -> None:
        """P0-C2 (13.2): _publish_async must return False when _publish_async_batch returns False."""
        bus = EventBus()
        bus._arq_queue = MagicMock()

        async def _h1(data: dict[str, Any]) -> None:
            raise RuntimeError("h1 boom")

        async def _h2(data: dict[str, Any]) -> None:
            return None

        bus.register_handler("demo.evt", _h1)
        bus.register_handler("demo.evt", _h2)

        with (
            patch("src.app.core.events.settings.r1_unified.EVENT_BUS_USE_BATCH_ENQUEUE", True),
            patch.object(bus, "_publish_async_batch", AsyncMock(return_value=False)),
        ):
            with pytest.raises(RuntimeError, match="failed delivery or enqueue"):
                await bus.publish_strict("demo.evt", {"k": "v"}, priority=EventPriority.NORMAL)


# ---------------------------------------------------------------------------
# 18.1: _SMTPConnectionPool TLS/AUTH handshake, timeout, semaphore & idle NOOP
# ---------------------------------------------------------------------------


class TestP0C2181SmtpConnectionPool:
    @pytest.mark.asyncio
    async def test_implicit_tls_port_465_sets_use_tls_true_and_start_tls_false(self) -> None:
        provider = SMTPProvider(
            host="smtp.internal",
            port=465,
            username="mailer",
            password=SecretStr("pw"),
            use_tls=True,
        )
        with patch("aiosmtplib.SMTP") as smtp_cls:
            inst = smtp_cls.return_value
            inst.is_connected = True
            inst.connect = AsyncMock()
            inst.starttls = AsyncMock()
            inst.quit = AsyncMock()

            conn = await provider._pool.acquire(provider)
            await provider._pool.release(conn)

        kwargs = smtp_cls.call_args.kwargs
        assert kwargs["use_tls"] is True
        assert kwargs["start_tls"] is False
        assert kwargs["timeout"] == 15.0
        inst.connect.assert_awaited_once()
        inst.starttls.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_pool_enforces_max_connections_concurrency_limit(self) -> None:
        pool = _SMTPConnectionPool(max_idle=2, max_connections=1)
        provider = SMTPProvider(host="smtp.internal", port=587, use_tls=True)

        with patch("aiosmtplib.SMTP") as smtp_cls:
            inst = smtp_cls.return_value
            inst.is_connected = True
            inst.connect = AsyncMock()
            inst.noop = AsyncMock()
            inst.quit = AsyncMock()

            c1 = await pool.acquire(provider)
            second_acquired = asyncio.Event()

            async def _acquire_second() -> Any:
                c2 = await pool.acquire(provider)
                second_acquired.set()
                return c2

            waiter = asyncio.create_task(_acquire_second())
            await asyncio.sleep(0.02)
            assert not second_acquired.is_set()

            await pool.release(c1)
            c2 = await asyncio.wait_for(waiter, timeout=1.0)
            assert second_acquired.is_set()
            await pool.release(c2)

    @pytest.mark.asyncio
    async def test_idle_connection_runs_noop_and_replaces_dead_socket(self) -> None:
        pool = _SMTPConnectionPool(max_idle=2, max_connections=2, max_idle_age=60.0, noop_after_idle=10.0)
        provider = SMTPProvider(host="smtp.internal", port=587, use_tls=True)

        dead_conn = MagicMock()
        dead_conn.is_connected = True
        dead_conn.noop = AsyncMock(side_effect=OSError("peer closed"))
        dead_conn.quit = AsyncMock()

        fresh_conn = MagicMock()
        fresh_conn.is_connected = True
        fresh_conn.connect = AsyncMock()
        fresh_conn.quit = AsyncMock()

        pool._loop = asyncio.get_running_loop()
        pool._semaphore = asyncio.Semaphore(2)
        pool._idle.append((dead_conn, time.monotonic() - 20.0))

        with patch("aiosmtplib.SMTP", return_value=fresh_conn):
            acquired = await pool.acquire(provider)
            await pool.release(acquired)

        dead_conn.noop.assert_awaited_once()
        assert acquired is fresh_conn
        fresh_conn.connect.assert_awaited_once()


# ---------------------------------------------------------------------------
# 18.2: recover_stuck_notifications _job_id, None check, transient continue, 10m cutoff
# ---------------------------------------------------------------------------


class TestP0C2182NotificationRecovery:
    @pytest.mark.asyncio
    async def test_uses_retry_scoped_job_id_and_skips_when_arq_returns_none(self) -> None:
        notif = SimpleNamespace(
            id=uuid4(),
            tenant_id=uuid4(),
            to_email="alice@acme.local",
            subject="Verify",
            body="<p>code</p>",
            status=NotificationStatus.PENDING,
            retry_count=0,
            created_at=datetime.now(UTC) - timedelta(minutes=NOTIFICATION_RECOVERY_MIN_AGE_MINUTES + 5),
        )
        db = AsyncMock()
        res = MagicMock()
        res.scalars.return_value.all.return_value = [notif]
        db.execute = AsyncMock(return_value=res)
        db_ctx = AsyncMock()
        db_ctx.__aenter__.return_value = db
        bypass = AsyncMock()
        bypass.__aenter__.return_value = db

        pool = MagicMock()
        pool.enqueue_job = AsyncMock(return_value=None)

        with (
            patch("src.app.core.db.database.get_db_context", return_value=db_ctx),
            patch("src.app.core.db.rls.bypass_rls", return_value=bypass),
            patch(
                "src.app.modules.notifications.service._notifications_jobs_live",
                AsyncMock(return_value={notif.id: False}),
            ),
            patch("src.app.core.utils.queue.pool", pool),
        ):
            recovered = await recover_stuck_notifications({})

        assert recovered == 0
        assert notif.retry_count == 0
        assert notif.status == NotificationStatus.PENDING
        assert pool.enqueue_job.await_args.kwargs["_job_id"] == f"{notif.id}:recovery:1"

    @pytest.mark.asyncio
    async def test_transient_redis_error_does_not_mark_notification_failed(self) -> None:
        notif = SimpleNamespace(
            id=uuid4(),
            tenant_id=uuid4(),
            to_email="bob@acme.local",
            subject="Reset",
            body="<p>reset</p>",
            status=NotificationStatus.PENDING,
            retry_count=0,
            created_at=datetime.now(UTC) - timedelta(minutes=15),
        )
        db = AsyncMock()
        res = MagicMock()
        res.scalars.return_value.all.return_value = [notif]
        db.execute = AsyncMock(return_value=res)
        db_ctx = AsyncMock()
        db_ctx.__aenter__.return_value = db
        bypass = AsyncMock()
        bypass.__aenter__.return_value = db

        pool = MagicMock()
        pool.enqueue_job = AsyncMock(side_effect=RedisError("redis blip"))

        with (
            patch("src.app.core.db.database.get_db_context", return_value=db_ctx),
            patch("src.app.core.db.rls.bypass_rls", return_value=bypass),
            patch(
                "src.app.modules.notifications.service._notifications_jobs_live",
                AsyncMock(return_value={notif.id: False}),
            ),
            patch("src.app.core.utils.queue.pool", pool),
        ):
            recovered = await recover_stuck_notifications({})

        assert recovered == 0
        assert notif.status == NotificationStatus.PENDING
        assert notif.retry_count == 0
        db.commit.assert_not_awaited()


# ---------------------------------------------------------------------------
# 19.1: Audit flush poison-row isolation vs transient DB outage repush
# ---------------------------------------------------------------------------


class TestP0C2191AuditPoisonRowIsolation:
    @pytest.mark.asyncio
    async def test_single_poison_row_quarantined_while_valid_rows_flush(self) -> None:
        tenant_id = str(uuid4())
        good_1 = json.dumps({"tenant_id": tenant_id, "action": "good.1", "entity_type": "x"})
        poison = json.dumps({"tenant_id": tenant_id, "action": "poison.row", "entity_type": "x"})
        good_2 = json.dumps({"tenant_id": tenant_id, "action": "good.2", "entity_type": "x"})

        class _FakePipe:
            def __init__(self, r: Any) -> None:
                self._r = r
                self._ops: list[tuple[str, tuple[Any, ...]]] = []

            async def __aenter__(self) -> _FakePipe:
                return self

            async def __aexit__(self, *exc: object) -> bool:
                return False

            def lrange(self, key: str, start: int, stop: int) -> None:
                self._ops.append(("lrange", (key, start, stop)))

            def ltrim(self, key: str, start: int, stop: int) -> None:
                self._ops.append(("ltrim", (key, start, stop)))

            def lpush(self, key: str, *vals: str) -> None:
                self._ops.append(("lpush", (key, vals)))

            async def execute(self) -> list[Any]:
                out = []
                for op, args in self._ops:
                    if op == "lrange":
                        out.append(list(self._r.buf))
                    elif op == "ltrim":
                        self._r.buf = []
                        out.append(True)
                    elif op == "lpush":
                        self._r.buf[:0] = list(args[1])
                        out.append(len(self._r.buf))
                return out

        class _FakeRedis:
            def __init__(self, items: list[str]) -> None:
                self.buf = list(items)
                self.dlq: list[str] = []

            def pipeline(self, transaction: bool = True) -> _FakePipe:
                return _FakePipe(self)

            async def rpush(self, key: str, *vals: str) -> int:
                self.dlq.extend(vals)
                return len(self.dlq)

            async def ltrim(self, key: str, start: int, stop: int) -> bool:
                return True

            async def llen(self, key: str) -> int:
                return len(self.buf)

        redis_double = _FakeRedis([good_1, poison, good_2])
        committed_actions: list[str] = []

        @asynccontextmanager
        async def _savepoint():
            yield

        async def _fake_execute(stmt: Any) -> None:
            params = stmt.compile().params
            actions = [v for k, v in params.items() if k.startswith("action")]
            if "poison.row" in actions:
                raise IntegrityError("INSERT", {}, Exception("FK violation"))
            committed_actions.extend(actions)

        db = AsyncMock()
        db.execute = AsyncMock(side_effect=_fake_execute)
        db.begin_nested = MagicMock(side_effect=lambda: _savepoint())
        db.commit = AsyncMock()
        db.rollback = AsyncMock()

        with patch.object(audit_service, "redis_cache", MagicMock(client=redis_double)):
            flushed = await audit_service.flush_audit_log_buffer(max_flush_per_run=10, db=db)

        assert flushed == 2
        assert sorted(committed_actions) == ["good.1", "good.2"]
        assert redis_double.dlq == [poison]
        assert redis_double.buf == []

    @pytest.mark.asyncio
    async def test_transient_db_outage_repushes_batch_without_quarantine(self) -> None:
        tenant_id = str(uuid4())
        row_1 = json.dumps({"tenant_id": tenant_id, "action": "good.1", "entity_type": "x"})

        class _Pipe:
            def __init__(self, r: Any) -> None:
                self._r = r
                self._ops: list[tuple[str, tuple[Any, ...]]] = []

            async def __aenter__(self) -> _Pipe:
                return self

            async def __aexit__(self, *exc: object) -> bool:
                return False

            def lrange(self, key: str, start: int, stop: int) -> None:
                self._ops.append(("lrange", ()))

            def ltrim(self, key: str, start: int, stop: int) -> None:
                self._ops.append(("ltrim", ()))

            def lpush(self, key: str, *vals: str) -> None:
                self._ops.append(("lpush", vals))

            async def execute(self) -> list[Any]:
                out = []
                for op, args in self._ops:
                    if op == "lrange":
                        out.append(list(self._r.buf))
                    elif op == "ltrim":
                        self._r.buf = []
                        out.append(True)
                    elif op == "lpush":
                        self._r.buf[:0] = list(args)
                        out.append(len(self._r.buf))
                return out

        class _Redis:
            def __init__(self) -> None:
                self.buf = [row_1]
                self.dlq: list[str] = []

            def pipeline(self, transaction: bool = True) -> _Pipe:
                return _Pipe(self)

            async def rpush(self, key: str, *vals: str) -> int:
                self.dlq.extend(vals)
                return len(self.dlq)

        redis_double = _Redis()
        db = AsyncMock()
        db.execute = AsyncMock(side_effect=OperationalError("INSERT", {}, Exception("db down")))
        db.rollback = AsyncMock()

        with patch.object(audit_service, "redis_cache", MagicMock(client=redis_double)):
            flushed = await audit_service.flush_audit_log_buffer(max_flush_per_run=10, db=db)

        assert flushed == 0
        assert redis_double.dlq == []
        assert redis_double.buf == [row_1]


# ---------------------------------------------------------------------------
# 12.1 & 12.2: GDPR File deletion, storage purge, cross-tenant cleanup, webhooks, SSO & Audit PII
# ---------------------------------------------------------------------------


class TestP0C2121And122GdprErasureAndOffboarding:
    def test_redact_audit_details_scrubs_pii_keys_and_known_identifiers(self) -> None:
        raw = {
            "email": "alice@acme.local",
            "nested": {"invitee_email": "alice@acme.local", "note": "invited alice@acme.local"},
            "safe_count": 3,
        }
        redacted, changed = _redact_audit_details(raw, known_pii=frozenset({"alice@acme.local", "alice"}))
        assert changed is True
        assert redacted["email"] == "[REDACTED]"
        assert redacted["nested"]["invitee_email"] == "[REDACTED]"
        assert redacted["nested"]["note"] == "invited [REDACTED]"
        assert redacted["safe_count"] == 3

    @pytest.mark.asyncio
    async def test_anonymize_user_deletes_files_cross_tenant_memberships_and_scrubs_audit_details(self) -> None:
        engine = create_async_engine(
            "sqlite+aiosqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        try:
            async with maker() as session:
                t1 = Tenant(name="Home Org", slug="home-org", is_active=True, file_count=1, storage_usage_bytes=512)
                t2 = Tenant(name="Other Org", slug="other-org", is_active=True)
                session.add_all([t1, t2])
                await session.commit()
                await session.refresh(t1)
                await session.refresh(t2)

                u = User(
                    name="Alice",
                    username="alice_gdpr",
                    email="alice@home.local",
                    hashed_password="pw",
                    tenant_id=t1.id,
                    is_active=True,
                )
                session.add(u)
                await session.commit()
                await session.refresh(u)

                role_t2 = Role(tenant_id=t2.id, name="Viewer", description=None)
                session.add(role_t2)
                await session.commit()
                await session.refresh(role_t2)

                f1 = File(
                    tenant_id=t1.id,
                    user_id=u.id,
                    original_name="passport.pdf",
                    storage_path=f"tenants/{t1.id}/files/passport.pdf",
                    mime_type="application/pdf",
                    size_bytes=512,
                )
                m2 = TenantMembership(tenant_id=t2.id, user_id=u.id, role_id=role_t2.id, status="active")
                ur2 = UserRole(tenant_id=t2.id, user_id=u.id, role_id=role_t2.id)
                k2 = APIKey(
                    tenant_id=t2.id,
                    user_id=u.id,
                    name="cross-key",
                    key_prefix="cross123",
                    hashed_key="cross-hash-1",
                )
                audit_row = AuditLog(
                    tenant_id=t1.id,
                    user_id=u.id,
                    action="tenant.invitation.created",
                    entity_type="user",
                    entity_id=str(u.id),
                    ip_address="198.51.100.5",
                    user_agent="Browser/1.0",
                    details={"email": "alice@home.local", "username": "alice_gdpr", "role_id": 1},
                )
                session.add_all([f1, m2, ur2, k2, audit_row])
                await session.commit()

                fake_provider = MagicMock()
                fake_provider.delete = AsyncMock(return_value=SimpleNamespace(success=True))
                fake_resolved = SimpleNamespace(provider=fake_provider)

                svc = GDPRService(session)
                with (
                    patch("src.app.modules.tenants.gdpr_service.audit", new_callable=AsyncMock),
                    patch("src.app.modules.tenants.gdpr_service.invalidate_user_sessions", new_callable=AsyncMock),
                    patch(
                        "src.app.modules.tenants.gdpr_service.invalidate_user_permissions_cache",
                        new_callable=AsyncMock,
                    ) as perm_inv_spy,
                    patch(
                        "src.app.modules.storage.admin.StorageAdminService.resolve",
                        AsyncMock(return_value=fake_resolved),
                    ),
                ):
                    summary = await svc.anonymize_user(user_id=u.id, tenant_id=t1.id, actor_user_id=u.id)

                assert summary["files_deleted"] == 1
                assert (await session.execute(select(File))).scalars().all() == []
                fake_provider.delete.assert_awaited_once_with(f"tenants/{t1.id}/files/passport.pdf")

                await session.refresh(t1)
                assert t1.file_count == 0
                assert t1.storage_usage_bytes == 0

                # Cross-tenant membership, role, and API key all purged.
                assert (await session.execute(select(TenantMembership))).scalars().all() == []
                assert (await session.execute(select(UserRole))).scalars().all() == []
                assert (await session.execute(select(APIKey))).scalars().all() == []
                invalidated_tids = {c.args[1] for c in perm_inv_spy.await_args_list}
                assert invalidated_tids == {t1.id, t2.id}

                # AuditLog.details PII redacted while preserving non-PII fields.
                audits = list((await session.execute(select(AuditLog))).scalars().all())
                assert len(audits) == 1
                assert audits[0].ip_address is None
                assert audits[0].user_agent is None
                assert audits[0].details == {"email": "[REDACTED]", "username": "[REDACTED]", "role_id": 1}
        finally:
            await engine.dispose()

    @pytest.mark.asyncio
    async def test_offboard_tenant_cleans_external_members_files_webhooks_and_sso_providers(self) -> None:
        engine = create_async_engine(
            "sqlite+aiosqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        try:
            async with maker() as session:
                t_off = Tenant(
                    name="Offboard Me", slug="offboard-me", is_active=True, file_count=1, storage_usage_bytes=99
                )
                t_ext = Tenant(name="External Home", slug="ext-home", is_active=True)
                session.add_all([t_off, t_ext])
                await session.commit()
                await session.refresh(t_off)
                await session.refresh(t_ext)

                ext_user = User(
                    name="External Bob",
                    username="ext_bob",
                    email="bob@ext.local",
                    hashed_password="pw",
                    tenant_id=t_ext.id,
                    is_active=True,
                )
                session.add(ext_user)
                await session.commit()
                await session.refresh(ext_user)

                role_off = Role(tenant_id=t_off.id, name="Member", description=None)
                session.add(role_off)
                await session.commit()
                await session.refresh(role_off)

                ext_mem = TenantMembership(
                    tenant_id=t_off.id, user_id=ext_user.id, role_id=role_off.id, status="active"
                )
                ext_role = UserRole(tenant_id=t_off.id, user_id=ext_user.id, role_id=role_off.id)
                ext_key = APIKey(
                    tenant_id=t_off.id,
                    user_id=ext_user.id,
                    name="ext-member-key",
                    key_prefix="extkey12",
                    hashed_key="ext-hash-1",
                )
                orphan_file = File(
                    tenant_id=t_off.id,
                    user_id=ext_user.id,
                    original_name="shared.png",
                    storage_path=f"tenants/{t_off.id}/files/shared.png",
                    mime_type="image/png",
                    size_bytes=99,
                )
                webhook = WebhookEndpoint(
                    tenant_id=t_off.id,
                    url="http://localhost/hook",
                    event_type="*",
                    secret="whsec_123",
                    is_active=True,
                )
                sso_prov = TenantSSOProvider(
                    tenant_id=t_off.id,
                    protocol="oidc",
                    display_name="Okta",
                    email_domain="offboard-me.local",
                    is_enabled=True,
                )
                session.add_all([ext_mem, ext_role, ext_key, orphan_file, webhook, sso_prov])
                await session.commit()

                fake_provider = MagicMock()
                fake_provider.delete = AsyncMock(return_value=SimpleNamespace(success=True))
                fake_resolved = SimpleNamespace(provider=fake_provider)

                svc = GDPRService(session)
                with (
                    patch("src.app.modules.tenants.gdpr_service.audit", new_callable=AsyncMock),
                    patch(
                        "src.app.modules.tenants.gdpr_service.invalidate_user_permissions_cache",
                        new_callable=AsyncMock,
                    ) as perm_spy,
                    patch(
                        "src.app.modules.tenants.service.TenantService._invalidate_tenant_cache",
                        new_callable=AsyncMock,
                    ),
                    patch(
                        "src.app.modules.storage.admin.StorageAdminService.resolve",
                        AsyncMock(return_value=fake_resolved),
                    ),
                ):
                    await svc.offboard_tenant(tenant_id=t_off.id, actor_user_id=ext_user.id)

                await session.refresh(t_off)
                await session.refresh(webhook)
                assert t_off.is_active is False
                assert t_off.file_count == 0
                assert t_off.storage_usage_bytes == 0
                assert webhook.is_active is False
                assert (await session.execute(select(File))).scalars().all() == []
                assert (await session.execute(select(TenantMembership))).scalars().all() == []
                assert (await session.execute(select(UserRole))).scalars().all() == []
                assert (await session.execute(select(APIKey))).scalars().all() == []
                assert (await session.execute(select(TenantSSOProvider))).scalars().all() == []
                fake_provider.delete.assert_awaited_once_with(f"tenants/{t_off.id}/files/shared.png")
                perm_spy.assert_awaited_once_with(ext_user.id, t_off.id)
                # Outbox event still staged cleanly.
                outbox_rows = list((await session.execute(select(OutboxEvent))).scalars().all())
                assert len(outbox_rows) == 1
        finally:
            await engine.dispose()
