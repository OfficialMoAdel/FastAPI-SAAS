from typing import Any, cast
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from fastapi import Request, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.logger import get_logger
from src.app.core.security.tokens import get_sso_state_manager
from src.app.core.tenancy.context import TenantLike, get_current_tenant, set_current_tenant
from src.app.modules.auth.crud import crud_user_sso_connections
from src.app.modules.auth.providers.apple import AppleProvider
from src.app.modules.auth.providers.base import BaseOAuthProvider, SSOProviderResponseError
from src.app.modules.auth.providers.github import GitHubProvider
from src.app.modules.auth.providers.google import GoogleProvider
from src.app.modules.auth.providers.microsoft import MicrosoftProvider
from src.app.modules.auth.schemas import (
    AuthTokenResponse,
    SSOProvider,
    UserSSOConnectionCreate,
    UserSSOConnectionUpdate,
)
from src.app.modules.auth.services.tokens import TokenIssuer
from src.app.modules.users import UserDirectory, UserService
from src.app.modules.users.schemas import UserCreate
from src.app.shared.exceptions import (
    DuplicateError,
    ForbiddenError,
    ModelNotFoundError,
    UnauthorizedError,
    ValidationError,
)

logger = get_logger(__name__)


class SSOService:
    """Service for handling SSO authentication flows."""

    # The callback path is part of OUR deployment, not something a caller
    # picks. It is fixed relative to the configured public origin below.
    _CALLBACK_PATH_TEMPLATE = "/api/v1/account/sso/{provider}/callback"

    @classmethod
    def _configured_public_origin(cls) -> str:
        """Return the configured public origin this API is reached at.

        The redirect URI is handed to the IdP verbatim and must exactly match
        the one registered in the IdP console, so it cannot be reconstructed
        per-request from ``request.base_url``: the Host header is client
        controlled, so behind a proxy (or from a misconfigured client) it can
        carry an attacker's host and the flow would advertise an
        attacker-controlled callback to the provider. Configuration is the
        authority instead.

        ``FRONTEND_URL`` is the operator-declared public entry point of this
        deployment — in the shipped topology the SPA and the API share an
        origin behind a reverse proxy; in a split deployment the operator
        points it at whichever origin fronts ``/api/v1``. Either way it is
        declared, never inferred from a request header.
        """
        from src.app.core.config import settings

        raw = (settings.app.FRONTEND_URL or "").strip()
        if not raw:
            raise ValidationError("FRONTEND_URL is not configured; cannot build the SSO callback URL")
        if "\\" in raw or any(ord(ch) <= 0x20 or 0x7F <= ord(ch) <= 0x9F or ch.isspace() for ch in raw):
            raise ValidationError(
                "FRONTEND_URL must not contain backslashes, whitespace, or control characters"
            )

        parsed = urlsplit(raw)
        if parsed.scheme not in ("http", "https") or not parsed.netloc or ";" in parsed.netloc:
            # Fail closed: a bare hostname or a non-http scheme cannot produce
            # a redirect URI the IdP will accept, and guessing one would
            # silently break every login.
            raise ValidationError("FRONTEND_URL must be an absolute http(s) URL to build the SSO callback URL")
        if parsed.query or parsed.fragment:
            raise ValidationError("FRONTEND_URL must not contain a query string or fragment")
        if parsed.username or parsed.password:
            # Userinfo in the origin would be embedded in every redirect_uri.
            raise ValidationError("FRONTEND_URL must not contain embedded credentials")

        # Preserve a path prefix (reverse proxies may mount the app under
        # one); drop the trailing slash so joining never doubles it.
        path = parsed.path.rstrip("/")
        return f"{parsed.scheme}://{parsed.netloc}{path}"

    @classmethod
    def default_redirect_uri(cls, provider: str) -> str:
        """Build the configured callback URL for ``provider``."""
        # ``provider`` is a str-Enum member at the call sites, and an f-string
        # renders it as "SSOProvider.GOOGLE" — which would bake a bogus path
        # segment into the URI. Normalize to the wire value first.
        wire_value = str(getattr(provider, "value", provider))
        return f"{cls._configured_public_origin()}{cls._CALLBACK_PATH_TEMPLATE.format(provider=wire_value)}"

    def _get_provider_instance(
        self, provider_name: str, settings: dict[str, Any], redirect_uri: str
    ) -> BaseOAuthProvider:
        """Factory method to get appropriate provider instance."""
        if provider_name == SSOProvider.GOOGLE:
            return GoogleProvider(
                client_id=settings["client_id"],
                client_secret=settings["client_secret"],
                redirect_uri=redirect_uri,
            )
        if provider_name == SSOProvider.GITHUB:
            return GitHubProvider(
                client_id=settings["client_id"],
                client_secret=settings["client_secret"],
                redirect_uri=redirect_uri,
            )
        if provider_name == SSOProvider.MICROSOFT:
            # A12: optional tenant pinning. When the operator configures a
            # tenant, every URL and the id_token issuer check are pinned to
            # it; unset keeps the multi-tenant ("common") authority.
            config = settings.get("additional_config") or {}
            try:
                return MicrosoftProvider(
                    client_id=settings["client_id"],
                    client_secret=settings["client_secret"],
                    redirect_uri=redirect_uri,
                    tenant_id=str(config["tenant_id"]) if config.get("tenant_id") else None,
                )
            except ValueError as exc:
                # A domain-form tenant_id can never match the GUID in ``iss``.
                # Surface the misconfiguration instead of letting the issuer
                # check fail into "unknown" on every callback.
                logger.error("invalid_microsoft_sso_config", error=str(exc))
                raise ValidationError("Microsoft SSO is misconfigured: tenant_id must be a tenant GUID") from exc
        if provider_name == SSOProvider.APPLE:
            # P0.6: get_decrypted_settings() returns team_id/key_id inside
            # additional_config and stores the encrypted .p8 signing key in
            # client_secret (Apple uses a generated JWT rather than a static
            # client_secret). Fallback to top-level keys only for direct test
            # dict callers.
            config = settings.get("additional_config") or {}
            team_id = config.get("team_id") or settings.get("team_id")
            key_id = config.get("key_id") or settings.get("key_id")
            private_key = settings.get("client_secret") or settings.get("private_key")
            if not team_id or not key_id or not private_key:
                raise ValidationError(
                    "Apple SSO is misconfigured: team_id and key_id (in additional_config) "
                    "and the .p8 private key (in encrypted client_secret) are required"
                )
            return AppleProvider(
                client_id=settings["client_id"],
                client_secret="",
                redirect_uri=redirect_uri,
                team_id=str(team_id),
                key_id=str(key_id),
                private_key=str(private_key),
            )
        raise ValidationError(f"Provider '{provider_name}' is not supported yet")

    @staticmethod
    def _is_legacy_microsoft_graph_id(provider_user_id: object) -> bool:
        """Return True iff ``provider_user_id`` has the UUID shape of a legacy Microsoft Graph object id."""
        if not isinstance(provider_user_id, str) or not provider_user_id:
            return False
        try:
            UUID(provider_user_id)
            return True
        except ValueError:
            return False

    async def _relink_microsoft_connection(
        self,
        db: AsyncSession,
        provider: str,
        user_info: Any,
        tenant_id: UUID,
        *,
        expected_user_id: int | None = None,
    ) -> Any | None:
        """Migrate a Microsoft connection from the Graph object id to OIDC ``sub``.

        A3 moved identity from Graph ``/me`` to the OIDC UserInfo endpoint, and
        the identity claim changed with it: ``sub`` is a pairwise subject, not
        the Graph ``id``. Every connection created before that switch still
        stores the object id, so a lookup by ``sub`` misses and the callback
        would fall into the email-collision branch — indistinguishable from a
        real takeover attempt.

        P0-B (8.2 + R0-20 + R0-29 + R0-11) security invariants:
        - Failed id_token verification (``email_verified is False``) is always
          rejected (fail closed).
        - Requires either ``email_verified is True`` OR (for Entra work accounts
          that omit ``email_verified``/``xms_edov``) a signature- and issuer-
          verified ``id_token`` ``oid`` that matches the legacy Graph UUID.
          Absent ``email_verified`` without a verified matching ``oid`` never
          relinks.
        - Only upgrades rows whose stored ``provider_user_id`` is a legacy Graph
          UUID; modern OIDC pairwise ``sub`` rows can never be overwritten.
        - When ``user_info.oid`` is present from the verified ``id_token``, its
          canonical ``UUID`` value must match the legacy Graph object id.
        - When ``expected_user_id`` is provided (``connect_mode``), ownership is
          validated BEFORE mutating or committing the legacy row.
        """
        email_verified = getattr(user_info, "email_verified", None)
        if email_verified is False:
            logger.warning(
                "sso_microsoft_relink_rejected_unverified_email",
                provider=provider,
                tenant_id=str(tenant_id),
            )
            return None

        raw_oid = getattr(user_info, "oid", None)
        verified_oid_uuid: UUID | None = None
        if isinstance(raw_oid, str) and raw_oid.strip():
            try:
                verified_oid_uuid = UUID(raw_oid.strip())
            except ValueError:
                logger.warning(
                    "sso_microsoft_relink_rejected_invalid_oid",
                    provider=provider,
                    tenant_id=str(tenant_id),
                )
                return None

        # Never relink on an absent email_verified claim unless a verified
        # id_token ``oid`` is present to prove identity against the legacy UUID.
        if email_verified is not True and verified_oid_uuid is None:
            logger.warning(
                "sso_microsoft_relink_rejected_unverified_email",
                provider=provider,
                tenant_id=str(tenant_id),
            )
            return None

        legacy = await crud_user_sso_connections.get_by_provider_email(
            db,
            provider=provider,
            provider_email=user_info.email,
            tenant_id=tenant_id,
        )
        if legacy is None:
            return None

        if not self._is_legacy_microsoft_graph_id(getattr(legacy, "provider_user_id", None)):
            logger.warning(
                "sso_microsoft_relink_rejected_non_legacy_id",
                provider=provider,
                connection_id=getattr(legacy, "id", None),
                tenant_id=str(tenant_id),
            )
            return None

        legacy_uuid = UUID(str(legacy.provider_user_id))
        if verified_oid_uuid is not None and verified_oid_uuid != legacy_uuid:
            logger.warning(
                "sso_microsoft_relink_rejected_oid_mismatch",
                provider=provider,
                connection_id=getattr(legacy, "id", None),
                tenant_id=str(tenant_id),
            )
            return None

        # P0-B (R0-20): Validate connect-mode ownership BEFORE mutating or
        # committing the legacy row so a caller cannot re-point another user's
        # row to their own OIDC ``sub`` before the ownership check rejects them.
        if expected_user_id is not None and legacy.user_id != expected_user_id:
            raise ValidationError(
                f"This {provider.title()} account is already connected to another user"
            )

        # If the sub already belongs to another row, the two identities
        # really are distinct; leave the collision path to reject.
        conflict = await crud_user_sso_connections.get_by_provider_user_id(
            db,
            provider=provider,
            provider_user_id=user_info.provider_user_id,
            tenant_id=tenant_id,
        )
        if conflict is not None:
            return conflict

        legacy.provider_user_id = user_info.provider_user_id
        legacy.provider_email = user_info.email
        try:
            await db.commit()
        except IntegrityError:
            # A concurrent callback won the upgrade. Use its row.
            await db.rollback()
            return await crud_user_sso_connections.get_by_provider_user_id(
                db,
                provider=provider,
                provider_user_id=user_info.provider_user_id,
                tenant_id=tenant_id,
            )

        logger.info(
            "sso_provider_user_id_migrated",
            provider=provider,
            connection_id=legacy.id,
        )
        return legacy

    async def get_authorization_url(
        self,
        db: AsyncSession,
        request: Request,
        provider: str,
        redirect_uri: str | None = None,
        connect_mode: bool = False,
        user_id: int | None = None,
    ) -> tuple[str, str]:
        """Generate authorization URL for provider.

        Args:
            db: Database session
            request: FastAPI request
            provider: SSO provider name
            redirect_uri: Optional custom redirect URI. When omitted the
                callback is derived from the configured public API origin
                (``settings.app.FRONTEND_URL``), NOT from the request Host.
            connect_mode: If True, this is linking provider to existing account
            user_id: User ID to link provider to (required if connect_mode=True)

        Returns:
            Tuple of (authorization_url, state_token)
        """
        from src.app.modules.auth.services.sso_settings import sso_settings_service

        settings_data = await sso_settings_service.get_decrypted_settings(db, provider)
        if not settings_data["is_enabled"]:
            raise ValidationError(f"Provider '{provider}' is disabled")

        if not redirect_uri:
            # Configured origin, never request.base_url (see
            # _configured_public_origin). A caller-supplied redirect_uri still
            # wins — the router pins it to the configured origin before here.
            redirect_uri = self.default_redirect_uri(provider)

        tenant = get_current_tenant()
        # A13: store the tenant id as a STRING. PendingTokenStore round-trips
        # this payload through JSON, so a raw UUID object would be
        # serialised anyway — doing it explicitly makes the wire format
        # obvious and the read side coerces back to UUID.
        extra_data: dict[str, Any] = {"tenant_id": str(tenant.id)} if tenant else {}

        # Store connect mode info in state for callback
        if connect_mode:
            extra_data["connect_mode"] = True
            extra_data["user_id"] = user_id

        from src.app.core.redis_provider import get_redis

        redis_client = get_redis()

        if not redis_client:
            raise ValidationError("Redis client not initialized")
        sso_state_manager = get_sso_state_manager(redis_client)
        from src.app.core.security.tokens import TokenGenerator

        state = TokenGenerator.generate_sso_state()
        state_data: dict[str, Any] = {
            "provider": provider,
            "redirect_uri": redirect_uri,
        }
        if extra_data:
            state_data["extra_data"] = extra_data

        await sso_state_manager.create(
            token=state,
            data=state_data,
        )

        oauth_provider = self._get_provider_instance(provider, settings_data, redirect_uri)
        return oauth_provider.get_authorization_url(state=state), state

    async def process_callback(  # noqa: C901
        self,
        db: AsyncSession,
        request: Request,
        provider: str,
        code: str,
        state: str,
        user_data: dict[str, Any] | None = None,
        response: Response | None = None,
    ) -> AuthTokenResponse | dict[str, Any]:
        """Handle OAuth2 callback, verify state, and authenticate user.

        Args:
            db: Database session
            request: FastAPI request
            provider: SSO provider name
            code: Authorization code from provider
            state: State token for CSRF protection
            user_data: Optional user data (Apple sends name on first auth)
        """
        from src.app.core.redis_provider import get_redis

        redis_client = get_redis()

        if not redis_client:
            raise ValidationError("Redis client not initialized")
        sso_state_manager = get_sso_state_manager(redis_client)
        state_data = await sso_state_manager.consume(state)

        if not state_data:
            raise ValidationError("Invalid or expired state parameter")

        if state_data["provider"] != provider:
            raise ValidationError("State provider mismatch")

        # Preserve any tenant context already set by upstream middleware (e.g. an
        # authenticated user in connect_mode). We only override it below if the SSO
        # state carries an explicit tenant_id; the lifecycle seam restores the
        # prior value afterwards so we don't discard the caller's context.
        from src.app.core.tenancy.lifecycle import preserved_tenant

        with preserved_tenant():
            redirect_uri = state_data["redirect_uri"]

            extra_data = state_data.get("extra_data") or {}
            # A13: Tenant.id is a UUID that crosses PendingTokenStore as
            # JSON, so the round-tripped value is a STRING. Coerce at the
            # boundary instead of annotating it as int and relying on the
            # driver to guess.
            raw_tenant_id = extra_data.get("tenant_id")
            tenant_id: UUID | None = None
            if raw_tenant_id:
                try:
                    tenant_id = UUID(str(raw_tenant_id))
                except ValueError:
                    raise ValidationError("SSO state carries a malformed tenant id") from None

            if tenant_id:
                from src.app.modules.tenants import crud_tenants

                tenant_result = await crud_tenants.get(db, id=tenant_id)
                if tenant_result:
                    # tenant_result may be dict or model - handle both
                    resolved_tenant: Any
                    if isinstance(tenant_result, dict):
                        # Need to fetch actual model for set_current_tenant
                        from sqlalchemy import select

                        from src.app.modules.tenants import Tenant as TenantModel

                        query = select(TenantModel).where(TenantModel.id == tenant_id)
                        result = await db.execute(query)
                        resolved_tenant = result.scalar_one_or_none()
                        if not resolved_tenant:
                            raise ValidationError("Tenant context not found")
                    else:
                        resolved_tenant = tenant_result
                    # P1-2 (8.3): /account/sso is tenant-exempt so TenantMiddleware
                    # did not check tenant liveness. Reject deactivated tenants here.
                    if not getattr(resolved_tenant, "is_active", False):
                        raise ForbiddenError("Tenant is inactive")
                    set_current_tenant(cast(TenantLike, resolved_tenant))
                else:
                    raise ValidationError("Tenant context not found")

            from src.app.modules.auth.services.sso_settings import sso_settings_service

            settings_data = await sso_settings_service.get_decrypted_settings(db, provider)

            oauth_provider = self._get_provider_instance(provider, settings_data, redirect_uri)
            try:
                token_response = await oauth_provider.exchange_code_for_token(code)
            except (httpx.TimeoutException, httpx.HTTPStatusError, httpx.RequestError, SSOProviderResponseError):
                raise
            except Exception as e:
                logger.error("SSO Code Exchange Failed", error_type=type(e).__name__, provider=provider)
                raise ValidationError("Failed to exchange code with provider")

            access_token = token_response.get("access_token")
            if not access_token:
                raise ValidationError("No access token received from provider")

            # Apple uses id_token for user info (no userinfo endpoint)
            user_info: Any
            try:
                if provider == SSOProvider.APPLE:
                    id_token = token_response.get("id_token")
                    if not id_token:
                        raise ValidationError("No id_token received from Apple")
                    # Apple provider has different signature, cast to access it
                    apple_provider = cast(AppleProvider, oauth_provider)
                    user_info = await apple_provider.get_user_info(id_token, user_data=user_data)
                elif provider == SSOProvider.MICROSOFT:
                    # M10: pass the id_token so email_verified can be gated on
                    # the provider's claim instead of being hardcoded True.
                    user_info = await oauth_provider.get_user_info(
                        access_token, id_token=token_response.get("id_token")
                    )
                else:
                    user_info = await oauth_provider.get_user_info(access_token)
            except (httpx.TimeoutException, httpx.HTTPStatusError, httpx.RequestError, SSOProviderResponseError):
                raise
            except ValidationError:
                raise
            except Exception as e:
                logger.error("SSO User Info Fetch Failed", error_type=type(e).__name__, provider=provider)
                raise ValidationError("Failed to fetch user info from provider")

            current_tenant = get_current_tenant()
            if not current_tenant:
                raise ValidationError("Cannot process SSO login without tenant context")
            if getattr(current_tenant, "is_active", True) is False:
                raise ForbiddenError("Tenant is inactive")

            # P0-C1 (8.1): /api/v1/account/sso is tenant-exempt, so the DB connection
            # checked out earlier for crud_tenants.get() carries app.current_tenant_id = ''.
            # Updating ContextVar alone does not update PostgreSQL session GUCs on that
            # open connection — bind rls_context(db, str(current_tenant.id)) across all
            # tenant-scoped DB reads/writes in the callback.
            from src.app.core.db.rls import rls_context

            async with rls_context(db, str(current_tenant.id)):
                connection = await crud_user_sso_connections.get_by_provider_user_id(
                    db=db,
                    provider=provider,
                    provider_user_id=user_info.provider_user_id,
                    tenant_id=current_tenant.id,
                )
                found_user_data = None
                connect_mode = bool(extra_data.get("connect_mode", False))
                connect_user_id: int | None = None
                if connect_mode:
                    raw_connect_user_id = extra_data.get("user_id")
                    if raw_connect_user_id is None or isinstance(raw_connect_user_id, bool):
                        raise ValidationError("Missing user ID for connect mode")
                    try:
                        connect_user_id = int(raw_connect_user_id)
                    except (TypeError, ValueError) as exc:
                        raise ValidationError("Missing user ID for connect mode") from exc
                    if connect_user_id <= 0:
                        raise ValidationError("Missing user ID for connect mode")

                # A3 migration + P0-B (8.2 + R0-20 + R0-29): connections linked before
                # the switch to OIDC still store the Graph object id, not pairwise ``sub``.
                # Allow relink when Microsoft's verified id_token asserted
                # ``email_verified is True`` OR (Entra work accounts with absent claim)
                # carries a verified ``oid`` that matches the legacy Graph UUID.
                email_verified_claim = getattr(user_info, "email_verified", None)
                has_verified_oid = isinstance(getattr(user_info, "oid", None), str) and bool(
                    getattr(user_info, "oid", "").strip()
                )
                if (
                    connection is None
                    and provider == SSOProvider.MICROSOFT
                    and user_info.email
                    and email_verified_claim is not False
                    and (email_verified_claim is True or has_verified_oid)
                ):
                    connection = await self._relink_microsoft_connection(
                        db,
                        provider,
                        user_info,
                        current_tenant.id,
                        expected_user_id=connect_user_id if connect_mode else None,
                    )

                if connect_user_id is not None:
                    if connection:
                        if connection.user_id != connect_user_id:
                            raise ValidationError(
                                f"This {provider.title()} account is already connected to another user"
                            )

                        await crud_user_sso_connections.update(
                            db=db,
                            object=UserSSOConnectionUpdate(
                                provider_email=user_info.email,
                            ),
                            id=connection.id,
                        )
                    else:
                        await self._link_account(db, connect_user_id, provider, user_info)

                    found_user_data = await UserDirectory(db).by_id(connect_user_id)
                    if not found_user_data:
                        raise ModelNotFoundError("User", message="User to connect not found")
                else:
                    if connection:
                        await crud_user_sso_connections.update(
                            db=db,
                            object=UserSSOConnectionUpdate(
                                provider_email=user_info.email,
                            ),
                            id=connection.id,
                        )
                        found_user_data = await UserDirectory(db).by_id(connection.user_id)
                        if not found_user_data:
                            raise ModelNotFoundError("User", message="Associated user not found")
                    else:
                        if not user_info.email:
                            raise ValidationError("Email required from provider")

                        # A4: tri-state verdict consulted against the provider's
                        # declared policies. An ABSENT claim is "unknown", not
                        # "unverified" — for a directory authority (Microsoft
                        # Entra, Apple) the mailbox namespace is guaranteed
                        # structurally. An explicit False still rejects whenever
                        # the provider requires a verified email.
                        is_verified = getattr(user_info, "email_verified", None)
                        if isinstance(is_verified, bool):
                            verified: bool | None = is_verified
                        elif is_verified is None:
                            verified = None
                        else:
                            verdict_text = str(is_verified).strip().lower()
                            if verdict_text in ("true", "1", "yes"):
                                verified = True
                            elif verdict_text in ("false", "0", "no"):
                                verified = False
                            else:
                                verified = None

                        if verified is None:
                            # Unknown verdict: fail closed UNLESS the provider
                            # guarantees the mailbox namespace structurally.
                            if not oauth_provider.trusts_identity_without_claim():
                                raise ValidationError(
                                    "Unverified provider emails are not permitted for security reasons"
                                )
                        elif not verified and oauth_provider.requires_verified_email():
                            raise ValidationError(
                                "Unverified provider emails are not permitted for security reasons"
                            )

                        try:
                            user_by_email = await UserDirectory(db).by_email(user_info.email)
                        except ModelNotFoundError:
                            user_by_email = None

                        if user_by_email:
                            # M27: Security - prevent account takeover via IdP
                            # P1 FIX (code-review): generic message — the detailed
                            # "email already exists, go link it" text was an
                            # email-existence oracle. Guidance lives behind the
                            # authenticated connect flow + server logs.
                            _pkg_logger = logger
                            _pkg_logger.info(
                                "sso_email_collision", email=user_info.email,
                            )
                            raise ValidationError(
                                "Unable to complete sign-in with this provider."
                            )
                        else:
                            # P1-4: S-M2 signup-gate parity with /account/register.
                            # While AUTH_OPEN_REGISTRATION is False, a new SSO user
                            # may only bootstrap a tenant's FIRST account; joining
                            # an existing tenant requires an admin-created account.
                            # Checked BEFORE the personal-tenant auto-create below
                            # so a rejected signup leaves no orphan tenant behind.
                            from src.app.modules.auth.services.registration_gate import (
                                is_self_registration_allowed,
                            )

                            # Run-3: the empty-tenant first-user bootstrap now also
                            # requires the operator-issued token. An SSO callback
                            # cannot present one, so SSO may no longer bootstrap an
                            # empty tenant — a tenant owner must create the first
                            # account through /account/register with the token, or
                            # set AUTH_OPEN_REGISTRATION. Fail closed.
                            if not await is_self_registration_allowed(db, registration_token=None):
                                logger.warning(
                                    "registration_gate_rejected",
                                    path="/account/sso/callback",
                                    provider=provider,
                                )
                                raise ForbiddenError(
                                    "Registration is closed for this tenant. "
                                    "Ask an administrator to create your account."
                                )
                            # P1.3.4: current_tenant was already asserted non-None at
                            # callback entry; the legacy auto-tenant branch was unreachable.
                            found_user_data = await self._create_sso_user(db, user_info)
                            user_id = found_user_data.id if hasattr(found_user_data, "id") else found_user_data["id"]
                            await self._link_account(db, user_id, provider, user_info)

                is_disabled = False
                # BUG FIX: Previously only checked is_deleted, not is_active.
                # A deactivated (suspended) user could still log in via SSO.
                if hasattr(found_user_data, "is_deleted") and found_user_data.is_deleted:
                    is_disabled = True
                elif hasattr(found_user_data, "is_active") and not found_user_data.is_active:
                    is_disabled = True
                elif isinstance(found_user_data, dict) and found_user_data.get("is_deleted"):
                    is_disabled = True
                elif isinstance(found_user_data, dict) and not found_user_data.get("is_active", False):
                    is_disabled = True
                if is_disabled:
                    raise UnauthorizedError("Account is disabled")

                # Fetch fully normalized User object with tier eager loaded for token claims
                if isinstance(found_user_data, dict):
                    email_val = found_user_data["email"]
                else:
                    email_val = found_user_data.email
                normalized = await UserDirectory(db).auth_info(email=email_val)

                if normalized is None:
                    raise UnauthorizedError("Account not found")
                # Issuance boundary: TokenIssuer/mfa challenge read user[...] —
                # dump once here so the b8 seam stays shut.
                normalized_user = normalized.model_dump(mode="json")

                # SECURITY FIX: Check if MFA is enabled before issuing access token
                from src.app.modules.auth.services.mfa import get_mfa_service

                mfa_service = get_mfa_service()
                from src.app.core.utils.ip_utils import get_client_ip

                mfa_response = await mfa_service.challenge_if_required(
                    normalized_user, db, redis=redis_client, ip_address=get_client_ip(request)
                )
                if mfa_response is not None:
                    return mfa_response.model_dump()

            # Legacy SSO tokens carried extra id/email claims; kept via
            # extra_claims so existing consumers of those tokens are unaffected.
            issued = await TokenIssuer.issue_session(
                normalized_user,
                channel="sso",
                request=request,
                response=response,
                extra_claims={
                    "id": normalized_user.get("id"),
                    "email": normalized_user.get("email"),
                },
                # P2-#8: success-path SSO audit now lives at the TokenIssuer
                # seam (auth.login_issued → auth.sso_login row); the provider
                # label rides the payload instead of a door-local audit call.
                audit_details={"provider": provider},
            )

            return AuthTokenResponse(
                access_token=issued.access_token,
                expires_in=issued.expires_in,
                token_type="bearer",
            )

    async def _link_account(self, db: AsyncSession, user_id: int, provider: str, user_info: Any) -> None:
        """Create UserSSOConnection."""
        current_tenant = get_current_tenant()
        if not current_tenant:
            raise ValidationError("Cannot link account without tenant context")
        connection_in = UserSSOConnectionCreate(
            user_id=user_id,
            tenant_id=current_tenant.id,
            provider=SSOProvider(provider),
            provider_user_id=user_info.provider_user_id,
            provider_email=user_info.email,
        )
        await crud_user_sso_connections.create(db=db, object=connection_in)

    async def _create_sso_user(self, db: AsyncSession, user_info: Any) -> Any:
        """Create a new user from SSO data."""
        import secrets
        import string

        base_username = user_info.email.split("@")[0]
        # P1.3.4: Ensure username is lowercase, alphanumeric, never all-digits,
        # and stays well within UserCreate's length bounds; normalize name to
        # [2, 100] chars so provider display names never trigger Pydantic 422.
        clean_base = "".join(c for c in base_username if c.isascii() and c.isalnum()).lower()[:24]
        if not clean_base or clean_base.isdigit():
            clean_base = f"u{clean_base}"
        raw_name = (user_info.name or base_username or "SSO User").strip()
        safe_name = raw_name[:100] if len(raw_name) >= 2 else "SSO User"

        user_svc = UserService(db)

        # M26: Retry loop for username collisions
        max_retries = 3
        for attempt in range(max_retries):
            random_suffix = "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(4))
            username = f"{clean_base}{random_suffix}"[:30]  # Fits UserCreate max_length=50

            # Generate a secure random password that satisfies complexity requirements
            # so that even if the process crashes before the sentinel is set, the account is safe.
            # Ensure at least one of each required character type to pass validation.
            lower = secrets.choice(string.ascii_lowercase)
            upper = secrets.choice(string.ascii_uppercase)
            digit = secrets.choice(string.digits)
            special = secrets.choice("!@#$%^&*")
            chars = string.ascii_letters + string.digits + "!@#$%^&*"
            remaining = [secrets.choice(chars) for _ in range(28)]
            password_chars = [lower, upper, digit, special] + remaining
            secrets.SystemRandom().shuffle(password_chars)
            secure_temp_password = "".join(password_chars)
            user_in = UserCreate(
                email=user_info.email,
                username=username,
                password=secure_temp_password,
                name=safe_name,
            )

            try:
                # P2-2 (8.4): Persist SSO user with the non-loginable sentinel hash
                # in a single atomic transaction (eliminating the two-commit window).
                result = await user_svc.create(
                    user=user_in,
                    hashed_password_override="!SSO_ONLY_ACCOUNT_NO_PASSWORD",
                )
                return result
            except DuplicateError as e:
                # If email duplicate, it should have been caught earlier or it's a real collision
                if "email" in str(e).lower():
                    raise
                # If username duplicate, try again
                if attempt == max_retries - 1:
                    raise ValidationError("Failed to generate a unique username. Please try again.")
                logger.warning("Username collision during SSO registration", username=username, attempt=attempt + 1)

    async def get_enabled_providers(self, db: AsyncSession) -> list[dict[str, Any]]:
        """List all available SSO providers with their status.

        One batched settings read for the whole list: the per-provider loop it
        replaced cost one cache round trip per provider, and the answer is
        needed for all four at once or not at all.
        """
        from src.app.modules.auth.services.sso_settings import sso_settings_service

        supported_providers = [SSOProvider.GOOGLE, SSOProvider.GITHUB, SSOProvider.MICROSOFT, SSOProvider.APPLE]
        configured = await sso_settings_service.get_settings_by_providers(
            db, [provider.value for provider in supported_providers]
        )

        providers_list = []
        for provider in supported_providers:
            provider_settings = configured.get(provider.value)
            providers_list.append(
                {
                    # A provider with no settings row is not configured, which
                    # is the same answer the per-provider ModelNotFoundError
                    # produced: present in the list, disabled.
                    "name": provider,
                    "enabled": provider_settings.is_enabled if provider_settings else False,
                    "display_name": provider.value.title(),
                }
            )

        return providers_list

    async def disconnect_provider(
        self,
        db: AsyncSession,
        user_id: int,
        provider: str,
        tenant_id: UUID | None,
    ) -> None:
        """Disconnect SSO provider from user account.

        Args:
            db: Database session
            user_id: User ID to disconnect provider from
            provider: SSO provider name
            tenant_id: Optional tenant ID for multi-tenant context

        Raises:
            ValidationError: If this is the user's only authentication method
            ModelNotFoundError: If no connection exists
        """
        # Check if connection exists
        connection = await crud_user_sso_connections.get_by_criteria(
            db=db,
            user_id=user_id,
            provider=provider,
            tenant_id=cast(UUID, tenant_id),
        )

        if not connection:
            raise ModelNotFoundError("UserSSOConnection", message=f"No {provider} connection found for this account")

        # Check if user can disconnect this provider
        can_disconnect = await self._can_disconnect(db, user_id, tenant_id)
        if not can_disconnect:
            raise ValidationError(
                "Cannot disconnect: this is your only authentication method. "
                "Please set a password or connect another SSO provider first."
            )

        # Delete the connection
        await crud_user_sso_connections.delete_by_criteria(db=db, id=connection.id, tenant_id=cast(UUID, tenant_id))

    async def _can_disconnect(
        self,
        db: AsyncSession,
        user_id: int,
        tenant_id: UUID | None,
    ) -> bool:
        """Check if user can disconnect an SSO provider.

        User can disconnect if they have:
        - A password set, OR
        - More than one SSO provider connected

        Args:
            db: Database session
            user_id: User ID to check
            tenant_id: Optional tenant ID

        Returns:
            True if user can safely disconnect a provider
        """
        if tenant_id is None:
            raise ValidationError("Tenant context required")

        # Check if user has a real password (SSO-only accounts store a sentinel
        # "!SSO_ONLY_ACCOUNT_NO_PASSWORD" placeholder, which is NOT a valid password).
        found = await UserDirectory(db).by_id(user_id)
        if found is not None:
            hashed_pw = getattr(found, "hashed_password", None)
            if hashed_pw and not str(hashed_pw).startswith("!SSO_ONLY"):
                return True

        # Check if user has multiple SSO connections
        connection_count = await crud_user_sso_connections.count_for_user(
            db=db,
            user_id=user_id,
            tenant_id=cast(UUID, tenant_id),
        )

        return connection_count > 1


def get_sso_service() -> "SSOService":
    """Dependency injection factory for SSOService.

    Returns
    -------
    SSOService
        Service instance
    """
    return SSOService()
