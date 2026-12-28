"""Unit tests for UserService business logic.

Tests cover:
- User creation with duplicate validation
- User retrieval by username
- User update with permission checks
- User deletion (soft and hard)
- Rate limit and tier retrieval
"""

import uuid
from datetime import UTC
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import sqlalchemy.event

from src.app.core.principal import AuthenticatedUser
from src.app.modules.users.directory import UserDirectory
from src.app.modules.users.schemas import (
    UserAuthInfo,
    UserCreate,
    UserTierUpdate,
    UserUpdate,
)
from src.app.modules.users.service import UserService
from src.app.modules.users.session_invalidation import InvalidationReason
from src.app.shared.exceptions import DuplicateError, ModelNotFoundError


@pytest.fixture(autouse=True)
def mock_sqlalchemy_event_listen():
    """Mock sqlalchemy.event.listen to execute immediately for mocked test sessions."""
    original_listen = sqlalchemy.event.listen

    def side_effect(target, identifier, fn, *args, **kwargs):
        from unittest.mock import AsyncMock, MagicMock

        if hasattr(target, "_mock_name") or isinstance(target, AsyncMock | MagicMock):
            fn(target)
        else:
            original_listen(target, identifier, fn, *args, **kwargs)

    with patch("sqlalchemy.event.listen", side_effect=side_effect):
        yield


@pytest.fixture
def mock_db():
    """Mock async database session with FastCRUD support."""
    db = AsyncMock()

    # Configure execute for count queries (FastCRUD validate_update_delete_operation)
    mock_result = MagicMock()
    mock_result.scalar.return_value = 1  # Return 1 for count queries (record exists)
    mock_result.scalars.return_value = MagicMock()
    mock_result.scalars.return_value.first.return_value = None
    mock_result.scalars.return_value.all.return_value = []
    db.execute.return_value = mock_result

    # Configure scalar as a proper async mock returning 1 (simulating count>0)
    db.scalar = AsyncMock(return_value=1)

    db.add = MagicMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.rollback = AsyncMock()
    db.flush = AsyncMock()
    db.delete = AsyncMock()

    # For session context manager
    db.__aenter__ = AsyncMock(return_value=db)
    db.__aexit__ = AsyncMock(return_value=None)

    return db


@pytest.fixture
def user_service(mock_db):
    """Create UserService instance with mocked db."""
    return UserService(mock_db)


@pytest.fixture
def mock_user_create():
    """Sample user creation data."""
    return UserCreate(
        username="testuser",
        email="test@example.com",
        password="SecurePass123!",
        name="Test User",
    )


@pytest.fixture
def mock_user_update():
    """Sample user update data."""
    return UserUpdate(name="Updated Name")


@pytest.fixture
def mock_existing_user():
    """Mock existing user object."""
    from datetime import datetime

    user = MagicMock()
    user.id = 1
    user.username = "testuser"
    user.email = "test@example.com"
    user.name = "Test User"
    user.profile_image_url = "https://example.com/profile.jpg"
    user.is_deleted = False
    user.is_superuser = False
    import uuid

    user.tenant_id = uuid.uuid4()
    user.tier_id = 1
    user.created_at = datetime.now(UTC)
    user.updated_at = datetime.now(UTC)

    # Configure __table__.columns for get_with_rate_limits
    # This mock needs to be robust enough for getattr(user, col.name)
    class MockColumn:
        def __init__(self, name):
            self.name = name

    # We set up a custom __table__ mock that behaves as expected
    mock_table = MagicMock()
    mock_table.columns = [MockColumn("username"), MockColumn("email"), MockColumn("id"), MockColumn("tier_id")]
    user.__table__ = mock_table

    return user


@pytest.fixture
def mock_current_user():
    """Mock current authenticated user."""
    user = MagicMock()
    user.id = 1
    user.username = "testuser"
    user.is_superuser = False
    user.tenant_id = 1
    # Allow dict-like access for service checks
    user.__getitem__ = lambda self, key: getattr(self, key)
    return user


@pytest.fixture
def mock_superuser():
    """Mock superuser."""
    user = MagicMock()
    user.id = 2
    user.username = "admin"
    user.is_superuser = True
    user.tenant_id = 1
    # Allow dict-like access
    user.__getitem__ = lambda self, key: getattr(self, key)
    return user


class TestUserServiceCreate:
    """Tests for user creation logic."""

    @pytest.mark.asyncio
    async def test_create_success(self, user_service, mock_db, mock_user_create):
        """Test successful user creation.

        B8: crud.create returns None (FastCRUD without schema_to_select),
        so create() commits then re-reads the row — mock the re-read.
        """
        # Mock: no existing user found (dup-check flows via execute_scoped -> db.execute)
        mock_dup_check = MagicMock()
        mock_dup_check.scalar.return_value = None

        # Mock the post-commit re-read to return the created user
        created_user = MagicMock()
        created_user.id = 1
        created_user.username = mock_user_create.username
        created_user.email = mock_user_create.email
        mock_reread = MagicMock()
        mock_reread.scalar_one_or_none.return_value = created_user
        mock_db.execute = AsyncMock(side_effect=[mock_dup_check, mock_reread])

        with patch.object(user_service.crud, "create", new_callable=AsyncMock) as mock_create:
            mock_create.return_value = None  # honest FastCRUD contract

            with patch("src.app.modules.users.service.get_current_tenant") as mock_tenant:
                mock_tenant.return_value = MagicMock(id=uuid.uuid4())

                with patch("src.app.modules.users.service.get_password_hash", new_callable=AsyncMock) as mock_hash:
                    mock_hash.return_value = "hashed_password"

                    result = await user_service.create(mock_user_create)

                    assert result.username == mock_user_create.username
                    assert result.email == mock_user_create.email
                    mock_create.assert_called_once()

    @pytest.mark.asyncio
    async def test_create_duplicate_email(self, user_service, mock_db, mock_user_create, mock_existing_user):
        """Test creation fails for duplicate email (uniform S-M2 response)."""
        # Mock: existing user with same email found
        mock_existing_user.email = mock_user_create.email
        mock_db.scalar.return_value = mock_existing_user

        with pytest.raises(DuplicateError) as exc_info:
            await user_service.create(mock_user_create)

        # S-M2: uniform generic message — the colliding field must NOT be disclosed
        assert "credentials" in str(exc_info.value)
        assert "email" not in str(exc_info.value).replace("credentials", "")

    @pytest.mark.asyncio
    async def test_create_duplicate_username(self, user_service, mock_db, mock_user_create, mock_existing_user):
        """Test creation fails for duplicate username (uniform S-M2 response)."""
        # Mock: existing user with same username (but different email)
        mock_existing_user.email = "other@example.com"
        mock_existing_user.username = mock_user_create.username
        mock_db.scalar.return_value = mock_existing_user

        with pytest.raises(DuplicateError) as exc_info:
            await user_service.create(mock_user_create)

        # S-M2: identical generic message for username collisions — no oracle
        assert "credentials" in str(exc_info.value)
        assert "username" not in str(exc_info.value).replace("credentials", "")

    @pytest.mark.asyncio
    async def test_create_duplicate_check_before_password_hash(
        self, user_service, mock_db, mock_user_create, mock_existing_user
    ):
        """SECURITY TEST: Verify duplicate check happens BEFORE expensive password hash.

        This test verifies the DoS vulnerability fix (Issue #1 from security plan):
        - When a duplicate user is found, get_password_hash should NOT be called
        - This prevents attackers from forcing expensive bcrypt operations (~50-100ms each)
        - Without this fix, 10 requests/second could consume 100% CPU
        """
        # Mock: existing user with same email found
        mock_existing_user.email = mock_user_create.email
        mock_db.scalar.return_value = mock_existing_user

        with patch("src.app.modules.users.service.get_password_hash", new_callable=AsyncMock) as mock_hash:
            # Configure mock to raise exception if called (should never happen for duplicate)
            mock_hash.side_effect = Exception("SECURITY VIOLATION: get_password_hash called for duplicate user!")

            # Attempt to create duplicate user - should fail with DuplicateError
            with pytest.raises(DuplicateError) as exc_info:
                await user_service.create(mock_user_create)

            # S-M2: uniform generic duplicate message
            assert "credentials" in str(exc_info.value)

            # CRITICAL: Password hash should NOT have been called for duplicate
            mock_hash.assert_not_called()

    @pytest.mark.asyncio
    async def test_create_no_password_hash_for_duplicate_username(
        self, user_service, mock_db, mock_user_create, mock_existing_user
    ):
        """SECURITY TEST: Verify duplicate username check also prevents password hashing.

        Tests that the DoS protection works for username duplicates as well as email duplicates.
        """
        # Mock: existing user with same username (but different email)
        mock_existing_user.email = "other@example.com"
        mock_existing_user.username = mock_user_create.username
        mock_db.scalar.return_value = mock_existing_user

        with patch("src.app.modules.users.service.get_password_hash", new_callable=AsyncMock) as mock_hash:
            mock_hash.side_effect = Exception("SECURITY VIOLATION: get_password_hash called for duplicate user!")

            with pytest.raises(DuplicateError) as exc_info:
                await user_service.create(mock_user_create)
            # S-M2: uniform generic duplicate message
            assert "credentials" in str(exc_info.value)

            # Password hash should NOT have been called
            mock_hash.assert_not_called()

    @pytest.mark.asyncio
    async def test_create_stages_user_created_outbox_before_commit_and_verifies_after(
        self, user_service, mock_db, mock_user_create
    ):
        """user.created is staged inside the same transaction before commit and email verification runs post-commit."""
        from src.app.core.events import EventPriority

        tenant_id = uuid.uuid4()
        order: list[str] = []

        mock_dup_check = MagicMock()
        mock_dup_check.scalar.return_value = None

        created_user = MagicMock()
        created_user.id = 101
        created_user.username = mock_user_create.username
        created_user.email = mock_user_create.email
        created_user.tenant_id = tenant_id
        mock_reread = MagicMock()
        mock_reread.scalar_one_or_none.return_value = created_user
        mock_db.execute = AsyncMock(side_effect=[mock_dup_check, mock_reread])

        async def _flush() -> None:
            order.append("flush")

        async def _commit() -> None:
            order.append("commit")

        async def _enqueue(db, **kwargs) -> None:
            assert db is mock_db
            assert kwargs["event_name"] == "user.created"
            assert kwargs["tenant_id"] == tenant_id
            assert kwargs["priority"] == EventPriority.NORMAL
            assert kwargs["payload"] == {
                "user_id": 101,
                "email": mock_user_create.email,
                "username": mock_user_create.username,
                "tenant_id": str(tenant_id),
            }
            order.append("enqueue")

        async def _verify(email: str) -> None:
            assert email == mock_user_create.email
            order.append("verify")

        mock_db.flush = AsyncMock(side_effect=_flush)
        mock_db.commit = AsyncMock(side_effect=_commit)

        with (
            patch.object(user_service.crud, "create", new_callable=AsyncMock, return_value=None),
            patch("src.app.modules.users.service.get_current_tenant", return_value=MagicMock(id=tenant_id)),
            patch("src.app.modules.users.service.get_password_hash", new_callable=AsyncMock, return_value="hash"),
            patch(
                "src.app.modules.users.service.enqueue_outbox_event",
                new_callable=AsyncMock,
                side_effect=_enqueue,
            ) as mock_enqueue,
        ):
            result = await user_service.create(mock_user_create, email_verifier=_verify)

        assert result is created_user
        mock_enqueue.assert_awaited_once()
        assert order == ["flush", "enqueue", "commit", "verify"]

    @pytest.mark.asyncio
    async def test_create_integrity_error_rolls_back_without_staging_outbox(
        self, user_service, mock_db, mock_user_create
    ):
        """A unique-constraint race during create rolls back without staging user.created in outbox."""
        from sqlalchemy.exc import IntegrityError

        mock_dup_check = MagicMock()
        mock_dup_check.scalar.return_value = None
        mock_db.execute = AsyncMock(return_value=mock_dup_check)
        mock_db.flush = AsyncMock(
            side_effect=IntegrityError("INSERT", {}, Exception("duplicate key uq_user_email_tenant"))
        )

        with (
            patch.object(user_service.crud, "create", new_callable=AsyncMock, return_value=None),
            patch("src.app.modules.users.service.get_current_tenant", return_value=MagicMock(id=uuid.uuid4())),
            patch("src.app.modules.users.service.get_password_hash", new_callable=AsyncMock, return_value="hash"),
            patch("src.app.modules.users.service.enqueue_outbox_event", new_callable=AsyncMock) as mock_enqueue,
        ):
            with pytest.raises(DuplicateError):
                await user_service.create(mock_user_create)

        mock_db.rollback.assert_awaited_once()
        mock_db.commit.assert_not_awaited()
        mock_enqueue.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_create_non_duplicate_errors_roll_back_and_post_commit_verifier_is_isolated(
        self, user_service, mock_db, mock_user_create
    ):
        """F-04 regression: FK/other IntegrityError and outbox errors roll back; post-commit verifier does not."""
        from sqlalchemy.exc import IntegrityError

        from src.app.shared.exceptions import ServiceUnavailableError

        # 1. Non-unique IntegrityError (e.g. FK violation) rolls back and re-raises IntegrityError.
        mock_dup_check = MagicMock()
        mock_dup_check.scalar.return_value = None
        mock_db.execute = AsyncMock(return_value=mock_dup_check)
        mock_db.flush = AsyncMock(side_effect=IntegrityError("INSERT", {}, Exception("foreign key violation")))
        mock_db.rollback = AsyncMock()
        mock_db.commit = AsyncMock()
        verifier = AsyncMock()

        with (
            patch.object(user_service.crud, "create", new_callable=AsyncMock, return_value=None),
            patch("src.app.modules.users.service.get_current_tenant", return_value=MagicMock(id=uuid.uuid4())),
            patch("src.app.modules.users.service.get_password_hash", new_callable=AsyncMock, return_value="hash"),
        ):
            with pytest.raises(IntegrityError):
                await user_service.create(mock_user_create, email_verifier=verifier)

        mock_db.rollback.assert_awaited_once()
        mock_db.commit.assert_not_awaited()
        verifier.assert_not_awaited()

        # 2. Failure during enqueue_outbox_event (e.g. encryption unavailable) rolls back cleanly.
        tenant_id = uuid.uuid4()
        created_user = MagicMock(
            id=202, username=mock_user_create.username, email=mock_user_create.email, tenant_id=tenant_id
        )
        mock_reread = MagicMock()
        mock_reread.scalar_one_or_none.return_value = created_user
        mock_db.execute = AsyncMock(side_effect=[mock_dup_check, mock_reread])
        mock_db.flush = AsyncMock()
        mock_db.rollback = AsyncMock()
        mock_db.commit = AsyncMock()

        with (
            patch.object(user_service.crud, "create", new_callable=AsyncMock, return_value=None),
            patch("src.app.modules.users.service.get_current_tenant", return_value=MagicMock(id=tenant_id)),
            patch("src.app.modules.users.service.get_password_hash", new_callable=AsyncMock, return_value="hash"),
            patch(
                "src.app.modules.users.service.enqueue_outbox_event",
                new_callable=AsyncMock,
                side_effect=ServiceUnavailableError("encryption down"),
            ),
        ):
            with pytest.raises(ServiceUnavailableError):
                await user_service.create(mock_user_create, email_verifier=verifier)

        mock_db.rollback.assert_awaited_once()
        mock_db.commit.assert_not_awaited()
        verifier.assert_not_awaited()

        # 3. Post-commit verifier failure (even IntegrityError) must NOT roll back the committed user.
        mock_db.execute = AsyncMock(side_effect=[mock_dup_check, mock_reread])
        mock_db.rollback = AsyncMock()
        mock_db.commit = AsyncMock()
        failing_verifier = AsyncMock(side_effect=IntegrityError("VERIFIER", {}, Exception("uq_user_email_tenant")))

        with (
            patch.object(user_service.crud, "create", new_callable=AsyncMock, return_value=None),
            patch("src.app.modules.users.service.get_current_tenant", return_value=MagicMock(id=tenant_id)),
            patch("src.app.modules.users.service.get_password_hash", new_callable=AsyncMock, return_value="hash"),
            patch("src.app.modules.users.service.enqueue_outbox_event", new_callable=AsyncMock),
        ):
            result = await user_service.create(mock_user_create, email_verifier=failing_verifier)

        assert result is created_user
        mock_db.commit.assert_awaited_once()
        mock_db.rollback.assert_not_awaited()


class TestUserServiceGet:
    """Tests for user retrieval logic.

    The one-line read forwards on ``UserService`` are gone: they had no
    production callers and duplicated ``UserDirectory`` in the interface.
    Their subject is therefore tested on the directory, which owns the read.
    """

    @pytest.mark.asyncio
    async def test_get_by_username_not_found(self, user_service):
        """by_username raises when the user does not exist.

        This raise-on-missing semantic was asserted only by the deleted
        forward's test, so it moves onto the directory rather than being
        dropped.
        """
        from src.app.modules.users.directory import UserDirectory

        with (
            patch("src.app.modules.users.service.get_current_tenant"),
            patch.object(user_service.crud, "get", new_callable=AsyncMock),
        ):
            from src.app.core.tenancy.context import TenantContext
            from src.app.core.tenancy.lifecycle import bound_tenant

            user_service.db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=None)))
            ctx = TenantContext(
                tenant_id=uuid.uuid4(),
                tenant_slug="test",
                tenant_name="Test",
                is_active=True,
            )
            with bound_tenant(ctx), pytest.raises(ModelNotFoundError):
                await UserDirectory(user_service.db).by_username("nonexistent")


class TestUserServiceUpdate:
    """Tests for user update logic."""

    @pytest.mark.asyncio
    async def test_update_own_profile(
        self, user_service, mock_db, mock_user_update, mock_current_user, mock_existing_user
    ):
        """Test user can update their own profile."""
        # Same user
        mock_existing_user.id = mock_current_user.id
        mock_existing_user.username = mock_current_user.username

        with patch.object(user_service.crud, "get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = mock_existing_user

            # Use patch for the module-level exists since it might be called on crud_users directly
            # Wait, self.crud.exists is called.
            # We need to ensure we mock exists if it's called
            with patch.object(user_service.crud, "exists", new_callable=AsyncMock) as mock_exists:
                mock_exists.return_value = False

                with patch.object(user_service.crud, "update", new_callable=AsyncMock) as mock_update:
                    updated_user = MagicMock()
                    updated_user.name = mock_user_update.name
                    mock_update.return_value = updated_user

                    result = await user_service.update(
                        username="testuser",
                        values=mock_user_update,
                        current_user=mock_current_user,
                    )

                    assert result["message"] == "User updated"

    @pytest.mark.asyncio
    async def test_update_other_user_forbidden(self, user_service, mock_existing_user):
        """Non-owners are denied — as the SAME soft-404 a missing user gets.

        Run-3 ``users.read_user.same_tenant_existence_oracle``: a distinct 403
        told the caller that "otheruser" exists in their tenant. Ownership is
        still enforced; only the status code is now uniform, so the endpoint
        cannot be used to enumerate co-tenants.
        """
        # Set up different user to update
        other_user = MagicMock()
        other_user.username = "otheruser"
        other_user.email = "other@example.com"

        current_user = AuthenticatedUser(id=1, username="testuser", email="test@example.com", is_superuser=False)

        with patch.object(user_service.crud, "get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = other_user

            with pytest.raises(ModelNotFoundError):
                await user_service.update("otheruser", MagicMock(), current_user)

    @pytest.mark.asyncio
    async def test_superuser_can_update_any_user(
        self, user_service, mock_user_update, mock_superuser, mock_existing_user
    ):
        """A superuser bypasses the ownership check and the update lands.

        ``UserService.update`` exempts superusers at the ownership check
        (``db_username != current_user.username and not
        current_user.is_superuser``), so a superuser updating a different
        account must succeed. This test used to wrap the call in
        ``try/except ForbiddenException: pass`` with no assertions, so it
        could not fail either way — and its comment claimed the service
        *did not* check ``is_superuser``, which is the inverse of the real
        behaviour.
        """
        mock_existing_user.id = 999  # Different user
        mock_existing_user.username = "otheruser"

        with patch.object(user_service.crud, "get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = mock_existing_user

            with patch.object(user_service.crud, "exists", new_callable=AsyncMock) as mock_exists:
                mock_exists.return_value = False

                with patch.object(user_service.crud, "update", new_callable=AsyncMock) as mock_update:
                    updated_user = MagicMock()
                    updated_user.name = mock_user_update.name
                    mock_update.return_value = updated_user

                    result = await user_service.update(
                        username="otheruser",
                        values=mock_user_update,
                        current_user=mock_superuser,
                    )

                    assert result["message"] == "User updated"
                    mock_update.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_non_superuser_update_of_another_user_is_a_soft_404(
        self, user_service, mock_existing_user
    ):
        """Deleting the superuser bypass must break the sibling above.

        Without this, the superuser test alone would still pass if the
        ownership check were removed entirely — the exemption would be
        indistinguishable from "no check at all". Run-3
        ``users.read_user.same_tenant_existence_oracle``: a non-owner gets
        the SAME soft-404 a nonexistent user gets, not a 403 that leaks
        co-tenant existence.
        """
        mock_existing_user.username = "otheruser"
        non_superuser = AuthenticatedUser(
            id=1, username="testuser", email="test@example.com", is_superuser=False
        )

        with patch.object(user_service.crud, "get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = mock_existing_user

            with patch.object(user_service.crud, "update", new_callable=AsyncMock) as mock_update:
                with pytest.raises(ModelNotFoundError):
                    await user_service.update(
                        username="otheruser",
                        values=UserUpdate(name="Updated Name"),
                        current_user=non_superuser,
                    )

                mock_update.assert_not_awaited()


class TestUserServiceDelete:
    """Tests for user deletion logic."""

    @pytest.mark.asyncio
    async def test_delete_own_account(self, user_service, mock_db, mock_current_user, mock_existing_user):
        """Test user can delete their own account."""
        mock_existing_user.id = mock_current_user.id
        mock_existing_user.username = mock_current_user.username

        with patch.object(user_service.crud, "get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = mock_existing_user

            with patch.object(user_service.crud, "delete", new_callable=AsyncMock) as mock_delete:
                mock_delete.return_value = mock_existing_user

                # S-06: `delete` no longer takes a `token` and never calls
                # blacklist_token — the deleted user's own sessions are revoked
                # by the DELETION session seam (token_version bump), and the
                # CALLER's token is deliberately left alone.
                result = await user_service.delete(
                    username="testuser",
                    current_user=mock_current_user,
                )

                assert "deleted" in result["message"].lower()

    @pytest.mark.asyncio
    async def test_delete_other_user_forbidden(self, user_service, mock_existing_user):
        """Non-owners are denied as a soft-404 (see the update case above)."""
        # Set up different user to delete
        other_user = MagicMock()
        other_user.username = "otheruser"
        other_user.email = "other@example.com"

        current_user = AuthenticatedUser(id=1, username="testuser", email="test@example.com", is_superuser=False)

        with patch.object(user_service.crud, "get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = other_user

            # Run-3: soft-404, identical to a nonexistent user, so DELETE cannot
            # be used to confirm that an identifier is a co-tenant.
            # S-06: no `token` argument any more.
            with pytest.raises(ModelNotFoundError):
                await user_service.delete("otheruser", current_user)

    @pytest.mark.asyncio
    async def test_hard_delete_success(self, user_service, mock_db, mock_existing_user):
        """Test hard delete permanently removes user."""
        with patch.object(user_service.crud, "exists", new_callable=AsyncMock) as mock_exists:
            mock_exists.return_value = mock_existing_user

            # Fix: mock get() as it is now called to fetch user for cache invalidation
            with patch.object(user_service.crud, "get", new_callable=AsyncMock) as mock_get:
                mock_get.return_value = mock_existing_user

                with patch.object(user_service.crud, "db_delete", new_callable=AsyncMock) as mock_delete:
                    mock_delete.return_value = None

                    # S-06: `hard_delete` no longer takes a `token` and never
                    # calls blacklist_token — see the module docstring note.
                    result = await user_service.hard_delete(username="testuser")

                    assert "deleted from the database" in result["message"].lower()
                    mock_delete.assert_called_once()


class TestUserServiceTierAndRateLimits:
    """Tests for tier and rate limit retrieval."""

    @pytest.mark.asyncio
    async def test_get_with_rate_limits(self, user_service, mock_db, mock_existing_user):
        """Test retrieving user with rate limits."""
        from datetime import datetime

        # Setup mock user with tier relationship
        mock_existing_user.tier_id = 1
        mock_tier = MagicMock()
        mock_tier.id = 1
        mock_tier.name = "Free"

        # Setup rate limits on the tier (New Requirement due to eager loading)
        mock_rate_limit = MagicMock()
        mock_rate_limit.id = 1
        mock_rate_limit.name = "api_calls"
        mock_rate_limit.path = "/api"
        mock_rate_limit.limit = 100
        mock_rate_limit.period = 60
        mock_rate_limit.tier_id = 1
        mock_rate_limit.created_at = datetime.now(UTC)
        mock_rate_limit.updated_at = None

        mock_tier.rate_limits = [mock_rate_limit]
        mock_existing_user.tier = mock_tier

        # Mock db.execute() to return user (the service uses direct SQLAlchemy, not CRUD)
        mock_result = MagicMock()
        mock_result.unique.return_value.scalar_one_or_none.return_value = mock_existing_user
        mock_db.execute.return_value = mock_result

        # No need to mock Service Registry for rate_limit service anymore

        result = await user_service.get_with_rate_limits(username="testuser")

        # Verify result contains rate limits from the relationship
        assert len(result["tier_rate_limits"]) == 1
        assert result["tier_rate_limits"][0]["name"] == "api_calls"
        assert result["tier_rate_limits"][0]["limit"] == 100

    @pytest.mark.asyncio
    async def test_get_with_rate_limits_not_found(self, user_service, mock_db):
        """Test rate limits retrieval when user not found."""
        # Mock db.execute() to return None (the service uses direct SQLAlchemy, not CRUD)
        mock_result = MagicMock()
        mock_result.unique.return_value.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result

        with pytest.raises(ModelNotFoundError):
            await user_service.get_with_rate_limits(username="nonexistent")

    @pytest.mark.asyncio
    async def test_get_with_tier(self, user_service, mock_db, mock_existing_user):
        """Test retrieving user with tier information."""
        # Mock get_user_with_tier_eager
        mock_user_dict = {"username": "testuser", "email": "test@example.com", "tier": {"name": "Basic"}}

        with patch.object(user_service.crud, "get_user_with_tier_eager", new_callable=AsyncMock) as mock_get_eager:
            mock_get_eager.return_value = mock_user_dict

            result = await user_service.get_with_tier(username="testuser")

            assert result["username"] == "testuser"
            assert result["tier_name"] == "Basic"

    @pytest.mark.asyncio
    async def test_get_with_tier_not_found(self, user_service, mock_db):
        """Test tier retrieval when user not found."""
        with patch.object(user_service.crud, "get_user_with_tier_eager", new_callable=AsyncMock) as mock_get_eager:
            mock_get_eager.return_value = None

            with pytest.raises(ModelNotFoundError):
                await user_service.get_with_tier(username="nonexistent")

    @pytest.mark.asyncio
    async def test_update_tier(self, user_service, mock_existing_user):
        """Test updating user tier."""

        tier_update = UserTierUpdate(tier_id=2)

        with patch.object(user_service.crud, "get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = mock_existing_user

            # Patch TierService at its usage site (direct construction)
            with patch("src.app.modules.users.service.TierService") as mock_tier_service_cls:
                tier_svc = AsyncMock()
                mock_tier_service_cls.return_value = tier_svc
                tier_svc.get_tier_by_id.return_value = {"id": 2}

                with patch.object(user_service.crud, "update", new_callable=AsyncMock) as mock_update:
                    updated_user = MagicMock()
                    updated_user.tier_id = 2
                    mock_update.return_value = updated_user

                    result = await user_service.update_tier(
                        username="testuser",
                        values=tier_update,
                    )

                    assert "updated" in result["message"]

    @pytest.mark.asyncio
    async def test_a3_update_tier_with_dict_response(self, user_service):
        """A3 FIX: update_tier must handle dict response from crud.get without AttributeError."""

        tier_update = UserTierUpdate(tier_id=2)

        # Mock crud.get returning a dict (as it does when data comes from cache)
        mock_user_dict = {
            "id": 1,
            "username": "testuser",
            "email": "test@example.com",
            "name": "Test User",
            "tier_id": 1,
        }

        with patch.object(user_service.crud, "get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = mock_user_dict

            with patch("src.app.modules.users.service.TierService") as mock_tier_service_cls:
                tier_svc = AsyncMock()
                mock_tier_service_cls.return_value = tier_svc
                tier_svc.get_tier_by_id.return_value = {"id": 2}

                with patch.object(user_service.crud, "update", new_callable=AsyncMock) as mock_update:
                    mock_update.return_value = None

                    # This should NOT raise AttributeError: 'dict' object has no attribute 'name'
                    result = await user_service.update_tier(
                        username="testuser",
                        values=tier_update,
                    )

                    # A3 fix uses dict["name"] instead of db_user.name
                    assert "Test User" in result["message"]
                    assert "updated" in result["message"].lower()


class TestSetUserStatus:
    """B2: deactivation must bump token_version + invalidate cache."""

    @pytest.mark.asyncio
    async def test_deactivate_bumps_token_version_and_invalidates(self, user_service, mock_existing_user):
        """Deactivation flips is_active and routes through the seam with DEACTIVATION reason."""
        mock_existing_user.is_active = True

        with patch.object(user_service.crud, "get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = mock_existing_user

            with patch.object(user_service.crud, "update", new_callable=AsyncMock) as mock_update:
                with patch.object(
                    user_service, "invalidate_sessions", new_callable=AsyncMock
                ) as mock_seam:
                    result = await user_service.set_user_status("testuser", is_active=False)

                    assert "deactivated" in result["message"]
                    # is_active flip persisted, and is_email_verified set to
                    # True so the verification guard fires for admin-disabled accounts.
                    mock_update.assert_awaited_once()
                    update_kwargs = mock_update.call_args[1]
                    assert update_kwargs["object"] == {"is_active": False, "is_email_verified": True}
                    # 1B: SQL bump + commit + cache are owned by the seam.
                    mock_seam.assert_awaited_once()
                    seam_args, seam_kwargs = mock_seam.call_args
                    assert seam_args[1] == InvalidationReason.DEACTIVATION
                    assert seam_kwargs.get("commit") is True

    @pytest.mark.asyncio
    async def test_activate_bumps_token_version(self, user_service, mock_existing_user):
        """Activation (False→True) also routes through the seam — status flips are security-affecting."""
        mock_existing_user.is_active = False

        with patch.object(user_service.crud, "get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = mock_existing_user

            with patch.object(user_service.crud, "update", new_callable=AsyncMock):
                with patch.object(user_service, "invalidate_sessions", new_callable=AsyncMock) as mock_seam:
                    result = await user_service.set_user_status("testuser", is_active=True)

                    assert "activated" in result["message"]
                    seam_args, seam_kwargs = mock_seam.call_args
                    assert seam_args[1] == InvalidationReason.DEACTIVATION
                    assert seam_kwargs.get("commit") is True

    @pytest.mark.asyncio
    async def test_noop_when_status_unchanged(self, user_service, mock_existing_user):
        """Same-status call is a no-op: no update, no seam call."""
        mock_existing_user.is_active = True

        with patch.object(user_service.crud, "get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = mock_existing_user

            with patch.object(user_service.crud, "update", new_callable=AsyncMock) as mock_update:
                with patch.object(user_service, "invalidate_sessions", new_callable=AsyncMock) as mock_seam:
                    result = await user_service.set_user_status("testuser", is_active=True)

                    assert "already active" in result["message"]
                    mock_update.assert_not_awaited()
                    mock_seam.assert_not_awaited()
                    user_service.db.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_user_not_found_raises(self, user_service):
        """Unknown user raises ModelNotFoundError."""
        with patch.object(user_service.crud, "get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = None

            with pytest.raises(ModelNotFoundError):
                await user_service.set_user_status("ghost", is_active=False)


class TestGetActiveUser:
    """Pin UserDirectory.active, the active-gated, tenant-scoped read.

    Previously reached through ``UserService.get_active_user``, a one-line
    forward with no production caller that duplicated the directory's method
    in the interface.
    """

    _FULL_ACTIVE = {
        "id": 1,
        "username": "testuser",
        "email": "test@example.com",
        "name": "Test User",
        "profile_image_url": "https://example.com/profile.jpg",
        "is_active": True,
        "is_deleted": False,
        "tenant_id": "550e8400-e29b-41d4-a716-446655440000",
        "tier_id": 1,
        "token_version": 0,
        "hashed_password": "hashed",
        "created_at": "2024-01-01T00:00:00+00:00",
        "updated_at": "2024-01-01T00:00:00+00:00",
        "tier": {
            "id": 1,
            "name": "free",
            "created_at": "2024-01-01T00:00:00+00:00",
            "updated_at": "2024-01-01T00:00:00+00:00",
        },
    }

    @pytest.mark.asyncio
    async def test_delegates_to_seam_with_active_gate(self, user_service):
        """get_active_user forwards to UserDirectory.active with require_active=True."""
        with patch(
            "src.app.modules.users.directory.crud_users.get_user_with_tier_eager",
            new_callable=AsyncMock,
        ) as mock_seam:
            mock_seam.return_value = dict(self._FULL_ACTIVE)

            found = await UserDirectory(user_service.db).active(username="testuser")
            result = found.model_dump(mode="json") if found else None

            expected = UserAuthInfo.model_validate(dict(self._FULL_ACTIVE)).model_dump(mode="json")
            assert result == expected
            mock_seam.assert_awaited_once_with(
                db=user_service.db,
                id=None,
                username="testuser",
                email=None,
                require_active=True,
                tenant_id=None,
                exclude_revoked_membership=True,
            )

    @pytest.mark.asyncio
    async def test_id_and_email_routing(self, user_service):
        """id and email lookups route through the same active-gated seam."""
        import uuid as _uuid

        tenant_id = _uuid.uuid4()
        with patch(
            "src.app.modules.users.directory.crud_users.get_user_with_tier_eager",
            new_callable=AsyncMock,
        ) as mock_seam:
            payload = dict(self._FULL_ACTIVE, id=9)
            mock_seam.return_value = payload
            found = await UserDirectory(user_service.db).active(id=9, tenant_id=tenant_id)
            result = found.model_dump(mode="json") if found else None
            assert result == UserAuthInfo.model_validate(payload).model_dump(mode="json")
            mock_seam.assert_awaited_once_with(
                db=user_service.db,
                id=9,
                username=None,
                email=None,
                require_active=True,
                tenant_id=tenant_id,
                exclude_revoked_membership=True,
            )

            mock_seam.reset_mock()
            payload = dict(self._FULL_ACTIVE, id=10, email="a@example.com")
            mock_seam.return_value = payload
            found = await UserDirectory(user_service.db).active(email="a@example.com")
            result = found.model_dump(mode="json") if found else None
            assert result == UserAuthInfo.model_validate(payload).model_dump(mode="json")
            mock_seam.assert_awaited_once_with(
                db=user_service.db,
                id=None,
                username=None,
                email="a@example.com",
                require_active=True,
                tenant_id=None,
                exclude_revoked_membership=True,
            )

    @pytest.mark.asyncio
    async def test_none_passthrough(self, user_service):
        """No active user in scope surfaces as None (callers raise 404)."""
        with patch(
            "src.app.modules.users.directory.crud_users.get_user_with_tier_eager",
            new_callable=AsyncMock,
        ) as mock_seam:
            mock_seam.return_value = None

            assert await UserDirectory(user_service.db).active(username="ghost") is None
