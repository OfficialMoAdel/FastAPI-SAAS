"""P1-2 + P0-C1 (23.1): StripeGateway scopes DB lookups via ExplicitTenant and verifies ownership.

On tenant-less webhook paths (no active tenant context), ``get_api_key(tenant_id)``
queries ``StripeSettings`` through ``execute_scoped(..., scope=ExplicitTenant(...))``
so the SQL ``WHERE tenant_id = :tenant_id`` clause is always applied, and still
verifies record ownership before decrypting (fail closed to the global key).
"""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.app.clients.billing.stripe import StripeGateway, invalidate_stripe_api_key_cache

TENANT_A = uuid4()
TENANT_B = uuid4()


@pytest.fixture(autouse=True)
def _clear_stripe_key_cache() -> None:
    invalidate_stripe_api_key_cache()


def _gateway(db: MagicMock | None = None) -> StripeGateway:
    return StripeGateway(db=db if db is not None else MagicMock())


def _scoped_result(row: object) -> MagicMock:
    res = MagicMock()
    res.scalar_one_or_none.return_value = row
    return res


@pytest.mark.asyncio
async def test_matching_tenant_uses_record_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Record owned by the requesting tenant is decrypted and returned."""
    from src.app.core.config import settings

    monkeypatch.setattr(settings.billing, "STRIPE_SECRET_KEY", None)
    record = {"tenant_id": TENANT_A, "encrypted_secret_key": "enc-blob"}
    with (
        patch("src.app.core.db.scoped.execute_scoped", new_callable=AsyncMock) as mock_exec,
        patch("src.app.core.security.encryption.CredentialEncryption") as mock_enc,
    ):
        mock_exec.return_value = _scoped_result(record)
        mock_enc.return_value.decrypt_column.return_value = "sk_test_tenant_a"
        assert await _gateway().get_api_key(TENANT_A) == "sk_test_tenant_a"
        mock_enc.return_value.decrypt_column.assert_called_once_with("enc-blob")
        assert mock_exec.await_args.kwargs["scope"].tenant_id == TENANT_A


@pytest.mark.asyncio
async def test_mismatched_tenant_never_uses_foreign_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defense-in-depth: record belongs to another tenant -> global fallback, no decrypt."""
    from src.app.core.config import settings

    monkeypatch.setattr(settings.billing, "STRIPE_SECRET_KEY", None)
    record = {"tenant_id": TENANT_B, "encrypted_secret_key": "enc-blob"}
    with (
        patch("src.app.core.db.scoped.execute_scoped", new_callable=AsyncMock) as mock_exec,
        patch("src.app.core.security.encryption.CredentialEncryption") as mock_enc,
    ):
        mock_exec.return_value = _scoped_result(record)
        assert await _gateway().get_api_key(TENANT_A) is None
        mock_enc.return_value.decrypt_column.assert_not_called()


@pytest.mark.asyncio
async def test_uuid_str_drift_still_matches(monkeypatch: pytest.MonkeyPatch) -> None:
    """UUID-vs-str drift between row value and caller arg must not false-positive."""
    from src.app.core.config import settings

    monkeypatch.setattr(settings.billing, "STRIPE_SECRET_KEY", None)
    record = {"tenant_id": str(TENANT_A), "encrypted_secret_key": "enc-blob"}
    with (
        patch("src.app.core.db.scoped.execute_scoped", new_callable=AsyncMock) as mock_exec,
        patch("src.app.core.security.encryption.CredentialEncryption") as mock_enc,
    ):
        mock_exec.return_value = _scoped_result(record)
        mock_enc.return_value.decrypt_column.return_value = "sk_test_tenant_a"
        assert await _gateway().get_api_key(TENANT_A) == "sk_test_tenant_a"


@pytest.mark.asyncio
async def test_missing_record_tenant_id_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unverifiable ownership -> fail closed, never decrypt."""
    from src.app.core.config import settings

    monkeypatch.setattr(settings.billing, "STRIPE_SECRET_KEY", None)
    record = {"encrypted_secret_key": "enc-blob"}
    with (
        patch("src.app.core.db.scoped.execute_scoped", new_callable=AsyncMock) as mock_exec,
        patch("src.app.core.security.encryption.CredentialEncryption") as mock_enc,
    ):
        mock_exec.return_value = _scoped_result(record)
        assert await _gateway().get_api_key(TENANT_A) is None
        mock_enc.return_value.decrypt_column.assert_not_called()


def test_record_belongs_to_tenant_matrix() -> None:
    assert StripeGateway._record_belongs_to_tenant({"tenant_id": TENANT_A}, TENANT_A) is True
    assert StripeGateway._record_belongs_to_tenant({"tenant_id": str(TENANT_A)}, TENANT_A) is True
    assert StripeGateway._record_belongs_to_tenant({"tenant_id": TENANT_B}, TENANT_A) is False
    assert StripeGateway._record_belongs_to_tenant({}, TENANT_A) is False
    assert StripeGateway._record_belongs_to_tenant({"tenant_id": TENANT_A}, None) is False
