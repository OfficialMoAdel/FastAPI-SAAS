"""Microsoft SSO: legacy Graph object ids are upgraded to the OIDC subject (hardened P0-B 8.2)."""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.app.modules.auth.services import sso as sso_module
from src.app.modules.auth.services.sso import SSOService

_LEGACY_GRAPH_UUID = "11111111-2222-3333-4444-555555555555"


async def _relink(
    legacy: object | None,
    conflict: object | None = None,
    *,
    email_verified: bool | None = True,
    oid: str | None = None,
):
    db = AsyncMock()
    user_info = MagicMock()
    user_info.provider_user_id = "oidc-sub"
    user_info.email = "user@contoso.com"
    user_info.email_verified = email_verified
    user_info.oid = oid

    with (
        patch.object(
            sso_module.crud_user_sso_connections,
            "get_by_provider_email",
            AsyncMock(return_value=legacy),
        ),
        patch.object(
            sso_module.crud_user_sso_connections,
            "get_by_provider_user_id",
            AsyncMock(return_value=conflict),
        ),
    ):
        result = await SSOService()._relink_microsoft_connection(
            db, "microsoft", user_info, uuid4()
        )
    return result, db, user_info


@pytest.mark.asyncio
async def test_legacy_graph_id_is_upgraded_to_the_oidc_sub() -> None:
    legacy = MagicMock()
    legacy.provider_user_id = _LEGACY_GRAPH_UUID
    legacy.provider_email = "user@contoso.com"

    result, db, user_info = await _relink(legacy, email_verified=True, oid=_LEGACY_GRAPH_UUID.upper())

    assert result is legacy
    assert legacy.provider_user_id == user_info.provider_user_id
    assert legacy.provider_email == user_info.email
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_an_unknown_email_does_not_relink() -> None:
    result, db, _ = await _relink(None)

    assert result is None
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_existing_sub_owner_wins_over_the_legacy_row() -> None:
    legacy = MagicMock()
    legacy.provider_user_id = _LEGACY_GRAPH_UUID
    conflict = MagicMock()

    result, db, _ = await _relink(legacy, conflict)

    assert result is conflict
    assert legacy.provider_user_id != "oidc-sub"
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("email_verified", [False, None])
async def test_unverified_or_unknown_email_cannot_relink(email_verified: bool | None) -> None:
    """P0-B (8.2): failed id_token verification (email_verified=False) or absent claim must never relink."""
    legacy = MagicMock()
    legacy.provider_user_id = _LEGACY_GRAPH_UUID
    legacy.provider_email = "victim@contoso.com"

    result, db, _ = await _relink(legacy, email_verified=email_verified)

    assert result is None
    assert legacy.provider_user_id == _LEGACY_GRAPH_UUID
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_modern_oidc_sub_row_cannot_be_overwritten() -> None:
    """P0-B (8.2): only legacy Graph UUID rows are eligible for relinking."""
    existing_oidc = MagicMock()
    existing_oidc.provider_user_id = "AAAAAAAAAAAAAAAAAAAAAIkzqFVrSaSaFHy782bbtaQ"
    existing_oidc.provider_email = "victim@contoso.com"

    result, db, _ = await _relink(existing_oidc, email_verified=True)

    assert result is None
    assert existing_oidc.provider_user_id == "AAAAAAAAAAAAAAAAAAAAAIkzqFVrSaSaFHy782bbtaQ"
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_mismatched_verified_oid_blocks_relink() -> None:
    """P0-B (8.2): when id_token carries an oid, it must match the legacy Graph object id."""
    legacy = MagicMock()
    legacy.provider_user_id = _LEGACY_GRAPH_UUID
    legacy.provider_email = "victim@contoso.com"

    result, db, _ = await _relink(
        legacy,
        email_verified=True,
        oid="99999999-8888-7777-6666-555555555555",
    )

    assert result is None
    assert legacy.provider_user_id == _LEGACY_GRAPH_UUID
    db.commit.assert_not_awaited()
