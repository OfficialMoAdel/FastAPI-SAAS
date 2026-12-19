"""Unit tests for Candidate 12: Deepen Feature Flag Evaluation."""

from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from src.app.modules.feature_flags.models import FeatureFlag, FeatureFlagOverride
from src.app.modules.feature_flags.service import FeatureFlagService
from src.app.modules.tenants.models import Tenant


def test_tenant_model_retired_legacy_jsonb_feature_flags():
    """P3.2.3: Tenant.feature_flags JSONB column and mutator helpers are removed."""
    assert "feature_flags" not in Tenant.__table__.c
    assert not hasattr(Tenant, "set_feature_flag")
    assert not hasattr(Tenant, "remove_feature_flag")
    assert not hasattr(Tenant, "update_feature_flags")


@pytest.mark.asyncio
async def test_is_enabled_precedence_override_wins():
    """Verify tenant override takes precedence over flag default."""
    mock_db = AsyncMock()
    service = FeatureFlagService(mock_db)

    t_id = uuid4()
    flag = FeatureFlag(id=1, key="dark_mode", default_value=False, description="Dark mode toggle")
    override = FeatureFlagOverride(id=1, feature_flag_id=1, tenant_id=t_id, custom_value=True, reason="Pilot program")

    with (
        patch.object(service, "get_flag_by_key_or_none", new=AsyncMock(return_value=flag)),
        patch.object(service, "get_override", new=AsyncMock(return_value=override)),
        patch("src.app.core.redis_provider.get_redis", return_value=None),
    ):
        result = await service.is_enabled(t_id, "dark_mode")

    assert result is True
