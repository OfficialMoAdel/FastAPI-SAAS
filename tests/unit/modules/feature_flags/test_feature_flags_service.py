from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.app.modules._base import ModelNotFoundError
from src.app.modules.feature_flags.schemas import (
    FeatureFlagCreate,
    FeatureFlagOverrideCreate,
    FeatureFlagOverrideUpdate,
    FeatureFlagUpdate,
)
from src.app.modules.feature_flags.service import FeatureFlagService, warm_feature_flags


@pytest.fixture
def service(mock_db):
    return FeatureFlagService(db=mock_db)


@pytest.fixture
def mock_db():
    return AsyncMock()


def make_mock_flag(id=1, key="test", default_value=False, desc="desc", is_system=False):
    m = MagicMock()
    m.id = id
    m.key = key
    m.default_value = default_value
    m.description = desc
    m.value_type = "boolean"
    m.flag_metadata = {}
    m.is_system = is_system
    return m


def make_mock_override(id=1, custom_value=None):
    m = MagicMock()
    m.id = id
    m.custom_value = custom_value
    return m


def make_mock_tenant(id, feature_flags={}):
    m = MagicMock()
    m.id = id
    m.feature_flags = feature_flags
    return m


@pytest.mark.asyncio
async def test_get_flag_by_key(service, mock_db):
    mock_flag = make_mock_flag(key="test_flag")
    with patch.object(service.crud, "get", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = mock_flag
        result = await service.get_flag_by_key("test_flag")
        assert result.id == 1
        mock_get.assert_awaited_once_with(db=mock_db, key="test_flag")


@pytest.mark.asyncio
async def test_get_flag_by_key_not_found(service, mock_db):
    with patch.object(service.crud, "get", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = None
        with pytest.raises(ModelNotFoundError):
            await service.get_flag_by_key("test_flag")


@pytest.mark.asyncio
async def test_create_flag(service, mock_db):
    data = FeatureFlagCreate(key="test", description="desc", default_value=True, value_type="boolean")
    mock_flag = make_mock_flag()
    with (
        patch.object(service, "create", new_callable=AsyncMock) as mock_create,
        patch.object(service.crud, "get", new_callable=AsyncMock, return_value=mock_flag) as mock_get,
    ):
        result = await service.create_flag(data)
        assert result.id == 1
        mock_get.assert_awaited_once_with(db=mock_db, key="test")
        mock_create.assert_awaited_once()


@pytest.mark.asyncio
async def test_update_flag(service, mock_db):
    data = FeatureFlagUpdate(description="new desc")
    mock_flag = make_mock_flag(desc="new desc")
    with (
        patch.object(service.crud, "update", new_callable=AsyncMock) as mock_update,
        patch.object(service.crud, "get", new_callable=AsyncMock, return_value=mock_flag) as mock_get,
    ):
        result = await service.update_flag(1, data)
        assert result.description == "new desc"
        mock_get.assert_awaited_once_with(db=mock_db, id=1)
        mock_update.assert_awaited_once()


@pytest.mark.asyncio
async def test_update_flag_not_found(service, mock_db):
    """B8 regression: update always 'succeeds' at the crud layer (None
    return); the 404 decision must come from the post-write re-read."""
    data = FeatureFlagUpdate(description="new desc")
    with (
        patch.object(service.crud, "update", new_callable=AsyncMock),
        patch.object(service.crud, "get", new_callable=AsyncMock, return_value=None),
    ):
        with pytest.raises(ModelNotFoundError):
            await service.update_flag(1, data)


@pytest.mark.asyncio
async def test_override_crud_operations(service, mock_db):
    t_id = uuid4()
    mock_override = make_mock_override(custom_value={"enabled": True})

    original_crud = service.override_crud

    mock_crud = MagicMock()
    # get_override x2, update_override x2 (which re-reads via get(), because
    # update() only returns the row when return_columns is requested), then
    # delete_override x1 — all three source their entity from get(). See
    # test_update_override_contract.py for the real-CRUD version.
    mock_crud.get = AsyncMock(side_effect=[mock_override, None, mock_override, None, mock_override])
    mock_crud.create = AsyncMock(return_value=mock_override)
    # The write never yields a row; the follow-up get() is the source.
    mock_crud.update = AsyncMock(side_effect=[None, None])
    mock_crud.delete = AsyncMock()

    try:
        service.override_crud = mock_crud

        # Test get_override (returns mock first, then None)
        result = await service.get_override(1, t_id)
        assert result.id == 1

        result = await service.get_override(1, t_id)
        assert result is None

        # Test create_override
        create_data = FeatureFlagOverrideCreate(feature_flag_id=1, tenant_id=t_id, custom_value={"enabled": True})
        result = await service.create_override(create_data)
        assert result.id == 1

        # Test update_override (returns mock first, then None)
        update_data = FeatureFlagOverrideUpdate(custom_value={"enabled": False})

        result = await service.update_override(1, update_data)
        assert result.id == 1

        result = await service.update_override(1, update_data)
        assert result is None

        # Test delete_override
        await service.delete_override(1)
        mock_crud.delete.assert_awaited_once_with(db=mock_db, id=1)

    finally:
        service.override_crud = original_crud


@pytest.mark.asyncio
@patch("src.app.core.utils.cache.client")
async def test_get_tenant_flags_cache_hit(mock_redis, service, mock_db):
    mock_redis.get = AsyncMock(return_value=b'{"test_flag": true}')
    t_id = uuid4()
    result = await service.get_tenant_flags(t_id)
    assert result == {"test_flag": True}
    mock_redis.get.assert_awaited_once()


@pytest.mark.asyncio
@patch("src.app.core.utils.cache.client")
async def test_get_tenant_flags_db_fallback(mock_redis, service, mock_db):
    mock_redis.get = AsyncMock(return_value=None)
    mock_redis.set = AsyncMock()
    t_id = uuid4()

    scoped_result = MagicMock()
    scoped_result.all.return_value = [("db_flag", {"value": False})]

    with patch("src.app.modules.feature_flags.service.execute_scoped", AsyncMock(return_value=scoped_result)):
        result = await service.get_tenant_flags(t_id)

    assert result == {"db_flag": False}
    mock_redis.set.assert_awaited_once()


@pytest.mark.asyncio
@patch("src.app.core.utils.cache.client")
async def test_is_enabled_cache_hit(mock_redis, service, mock_db):
    mock_redis.get = AsyncMock(return_value=b"true")
    t_id = uuid4()

    result = await service.is_enabled(t_id, "test_flag")
    assert result is True


@pytest.mark.asyncio
@patch("src.app.core.utils.cache.client")
async def test_is_enabled_uses_override(mock_redis, service, mock_db):
    mock_redis.get = AsyncMock(return_value=None)
    t_id = uuid4()

    mock_flag = make_mock_flag(key="test_flag", default_value=False)
    mock_override = make_mock_override(custom_value={"enabled": True})

    with patch.object(service, "get_flag_by_key_or_none", new_callable=AsyncMock) as mock_get_flag:
        mock_get_flag.return_value = mock_flag
        with patch.object(service, "get_override", new_callable=AsyncMock) as mock_get_override:
            mock_get_override.return_value = mock_override
            mock_redis.setex = AsyncMock()

            result = await service.is_enabled(t_id, "test_flag")
            assert result is True


@pytest.mark.asyncio
@patch("src.app.core.utils.cache.client")
async def test_is_enabled_uses_flag_default(mock_redis, service, mock_db):
    mock_redis.get = AsyncMock(return_value=None)
    t_id = uuid4()

    mock_flag = make_mock_flag(key="test_flag", default_value=True)

    with patch.object(service, "get_flag_by_key_or_none", new_callable=AsyncMock) as mock_get_flag:
        mock_get_flag.return_value = mock_flag
        with patch.object(service, "get_override", new_callable=AsyncMock) as mock_get_override:
            mock_get_override.return_value = None
            mock_redis.setex = AsyncMock()

            result = await service.is_enabled(t_id, "test_flag")
            assert result is True


@pytest.mark.asyncio
@patch("src.app.core.utils.cache.client")
async def test_is_enabled_unregistered_returns_caller_default(mock_redis, service, mock_db):
    """P3.2.3: Without legacy JSONB, unregistered flags return the caller default."""
    mock_redis.get = AsyncMock(return_value=None)
    t_id = uuid4()

    with patch.object(service, "get_flag_by_key_or_none", new_callable=AsyncMock, return_value=None):
        assert await service.is_enabled(t_id, "test_flag", default=False) is False
        assert await service.is_enabled(t_id, "test_flag", default=True) is True


@pytest.mark.asyncio
async def test_get_flag_value_returns_typed_override(service):
    """R6-1: non-boolean override values pass through uncoerced."""
    t_id = uuid4()
    mock_flag = make_mock_flag(key="theme", default_value=False)
    mock_override = make_mock_override(custom_value={"value": "dark"})

    with (
        patch.object(service, "get_flag_by_key_or_none", new_callable=AsyncMock) as mock_get_flag,
        patch.object(service, "get_override", new_callable=AsyncMock) as mock_get_override,
    ):
        mock_get_flag.return_value = mock_flag
        mock_get_override.return_value = mock_override
        assert await service.get_flag_value(t_id, "theme") == "dark"


@pytest.mark.asyncio
async def test_get_flag_value_unregistered_returns_default(service):
    """P3.2.3: unregistered flags fall through directly to caller default."""
    t_id = uuid4()

    with (
        patch.object(service, "get_flag_by_key_or_none", new_callable=AsyncMock, return_value=None),
        patch("src.app.core.redis_provider.get_redis", return_value=None),
    ):
        assert await service.get_flag_value(t_id, "page_size") is None
        assert await service.get_flag_value(t_id, "missing", default="fallback") == "fallback"


@pytest.mark.asyncio
@patch("src.app.core.utils.cache.client")
async def test_update_tenant_flag(mock_redis, service, mock_db):
    t_id = uuid4()
    mock_db.commit = AsyncMock()
    mock_redis.delete = AsyncMock()

    with patch.object(service, "_upsert_tenant_override", AsyncMock()) as upsert_spy:
        result = await service.update_tenant_flag(t_id, "test_flag", True)

    assert result == {"test_flag": True}
    upsert_spy.assert_awaited_once_with(t_id, "test_flag", True)
    mock_db.commit.assert_awaited_once()
    mock_redis.delete.assert_awaited()


@pytest.mark.asyncio
async def test_delete_tenant_flag_missing_registry_raises(service, mock_db):
    missing = MagicMock()
    missing.scalar_one_or_none.return_value = None
    mock_db.execute = AsyncMock(return_value=missing)
    with pytest.raises(ModelNotFoundError):
        await service.delete_tenant_flag(uuid4(), "test_flag")


@pytest.mark.asyncio
@patch("src.app.core.utils.cache.client")
async def test_delete_tenant_flag(mock_redis, service, mock_db):
    t_id = uuid4()
    flag_res = MagicMock()
    flag_res.scalar_one_or_none.return_value = 9
    mock_db.execute = AsyncMock(return_value=flag_res)
    mock_override = MagicMock()
    scoped_res = MagicMock()
    scoped_res.scalar_one_or_none.return_value = mock_override
    mock_db.delete = AsyncMock()
    mock_db.commit = AsyncMock()
    mock_redis.delete = AsyncMock()

    with patch("src.app.modules.feature_flags.service.execute_scoped", AsyncMock(return_value=scoped_res)):
        await service.delete_tenant_flag(t_id, "test_flag")

    mock_db.delete.assert_awaited_once_with(mock_override)
    mock_db.commit.assert_awaited_once()
    mock_redis.delete.assert_awaited()


@pytest.mark.asyncio
async def test_delete_tenant_flag_not_found(service, mock_db):
    t_id = uuid4()
    flag_res = MagicMock()
    flag_res.scalar_one_or_none.return_value = 9
    mock_db.execute = AsyncMock(return_value=flag_res)
    scoped_res = MagicMock()
    scoped_res.scalar_one_or_none.return_value = None
    with (
        patch("src.app.modules.feature_flags.service.execute_scoped", AsyncMock(return_value=scoped_res)),
        pytest.raises(ModelNotFoundError),
    ):
        await service.delete_tenant_flag(t_id, "test_flag")


@pytest.mark.asyncio
@patch("src.app.core.utils.cache.client")
async def test_bulk_update_tenant_flags(mock_redis, service, mock_db):
    t_id = uuid4()
    mock_db.commit = AsyncMock()
    mock_redis.delete = AsyncMock()

    with patch.object(service, "_upsert_tenant_override", AsyncMock()) as upsert_spy:
        result = await service.bulk_update_tenant_flags(t_id, {"new": False, "old": False})

    assert result == {"new": False, "old": False}
    assert upsert_spy.await_count == 2
    mock_db.commit.assert_awaited_once()
    mock_redis.delete.assert_awaited()


@pytest.mark.asyncio
@patch("src.app.core.utils.cache.client")
async def test_warm_feature_flags(mock_redis, mock_db):
    mock_flag = make_mock_flag(key="warm_test")
    mock_result = MagicMock()
    mock_result.scalars().all.return_value = [mock_flag]
    mock_db.execute = AsyncMock(return_value=mock_result)
    mock_pipe = MagicMock()
    mock_pipe.execute = AsyncMock()
    mock_redis.pipeline = MagicMock(return_value=mock_pipe)

    count = await warm_feature_flags(mock_db)
    assert count == 1
    mock_pipe.setex.assert_called_once()
    mock_pipe.execute.assert_awaited_once()


@pytest.mark.asyncio
@patch("src.app.core.utils.cache.client")
async def test_warm_feature_flags_exception(mock_redis, mock_db):
    mock_flag = make_mock_flag(key="warm_test")
    mock_result = MagicMock()
    mock_result.scalars().all.return_value = [mock_flag]
    mock_db.execute = AsyncMock(return_value=mock_result)
    mock_pipe = MagicMock()
    mock_pipe.execute = AsyncMock(side_effect=Exception("Redis error"))
    mock_redis.pipeline = MagicMock(return_value=mock_pipe)

    count = await warm_feature_flags(mock_db)
    assert count == 0
