"""FastAPI Depends() adapter for opt-in HTTP Idempotency-Key replay protection."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from functools import lru_cache
from typing import Annotated, Any
from uuid import UUID

import orjson
from fastapi import Header, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import TypeAdapter
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from src.app.api.deps.request_context import RequestContext, RequestContextDep
from src.app.core.config import settings
from src.app.core.idempotency.hashing import (
    IDEMPOTENCY_KEY_RE,
    canonical_request_hash,
    derive_external_idempotency_key,
    normalize_route_path,
    validate_idempotency_key,
    validate_legacy_body_idempotency_key,
)
from src.app.core.idempotency.store import (
    ClaimState,
    IdempotencyScope,
    IdempotencyStore,
)
from src.app.core.logger import get_logger
from src.app.shared.exceptions import (
    AppException,
    IdempotencyConflictError,
    IdempotencyKeyInvalidError,
)

logger = get_logger(__name__)

_CLEANUP_TIMEOUT_SECONDS = 2.0
# Best-effort cleanup in finally/error paths must absorb any non-fatal Exception
# so cleanup failures never mask an in-flight domain error as HTTP 500, while
# excluding BaseException (including asyncio.CancelledError) so cancellation propagates.
_CLEANUP_ERRORS: tuple[type[Exception], ...] = (Exception,)
_POST_COMMIT_ERRORS = (
    RedisError,
    SQLAlchemyError,
    OSError,
    TimeoutError,
    RuntimeError,
    ValueError,
    LookupError,
    TypeError,
    AttributeError,
    AppException,
)


@lru_cache(maxsize=128)
def _cached_type_adapter(model: Any) -> TypeAdapter[Any]:
    return TypeAdapter(model)


def _get_type_adapter(model: Any) -> TypeAdapter[Any]:
    """Return a memoized Pydantic ``TypeAdapter``, falling back for unhashable annotations."""
    try:
        return _cached_type_adapter(model)
    except TypeError:
        return TypeAdapter(model)


# Legacy pre-migration sentinel key recognized only when ``has_response_body`` is NULL
# on rows written before out-of-band bodyless/media-type columns were added.
_EMPTY_RESPONSE_SENTINEL_KEY = "__idem_empty_body__"


def _extract_cacheable_response_payload(result: Response) -> tuple[int, Any, bool, str | None]:
    """Extract ``(status_code, json_payload, has_body, media_type)`` from a cacheable 2xx ``Response``.

    Supports 204 No Content (always bodyless), bodyless 2xx ``Response`` objects
    (``media_type=None`` or empty JSON body), and 2xx JSON responses. Rejects streaming,
    file, or non-JSON 2xx responses with ``TypeError`` so Pattern A transactions roll back
    cleanly instead of serving an uncached 200 after a rolled-back DB write.
    """
    if isinstance(result, StreamingResponse | FileResponse):
        raise TypeError(
            f"IdempotencyGuard cannot wrap {type(result).__name__}; "
            "return a response model, JSONResponse, or empty 2xx/204 Response."
        )
    if result.status_code == 204:
        return 204, None, False, None

    raw_body = bytes(result.body) if result.body else b""
    media_type = (result.media_type or "").split(";", 1)[0].strip().lower()
    is_json = isinstance(result, JSONResponse) or media_type == "application/json" or media_type.endswith("+json")
    if not raw_body:
        if is_json:
            return result.status_code, None, False, media_type or "application/json"
        if not media_type:
            return result.status_code, None, False, None
    if not is_json:
        raise TypeError(
            f"IdempotencyGuard cannot cache non-JSON 2xx Response (media_type={media_type!r})."
        )
    try:
        return result.status_code, orjson.loads(raw_body), True, media_type or "application/json"
    except orjson.JSONDecodeError as exc:
        raise TypeError("IdempotencyGuard cannot cache 2xx JSONResponse with invalid JSON body.") from exc


class IdempotencyGuard:
    """Request-scoped idempotency orchestrator reusing ``ctx.db`` exclusively."""

    def __init__(
        self,
        *,
        request: Request,
        response: Response,
        ctx: RequestContext,
        header_key: str | None,
        encrypt_response: bool = False,
        ttl_seconds: int | None = None,
        required: bool = False,
        exclude_body_fields: Sequence[str] = (),
    ) -> None:
        self.request = request
        self.response = response
        self.ctx = ctx
        self._header_key = header_key
        self._encrypt_response = encrypt_response
        self._ttl_seconds = ttl_seconds
        self._required = required
        self._exclude_body_fields = tuple(exclude_body_fields)
        self._store = IdempotencyStore(ctx.db)

    def manages_commit(self, *, override_key: str | None = None) -> bool:
        """True when :meth:`execute` will own the DB transaction commit for this request."""
        if not settings.idempotency.IDEMPOTENCY_ENABLED:
            return False
        effective_key = override_key if override_key is not None else self._header_key
        return effective_key is not None

    @property
    def active(self) -> bool:
        """True when idempotency is enabled and an Idempotency-Key header was supplied."""
        return self.manages_commit()

    def _resolve_key_internal(
        self,
        *,
        body_key: str | None = None,
        allow_legacy_body: bool = False,
    ) -> tuple[str | None, str | None]:
        """Shared key-resolution engine for strict and legacy-fallback entry points."""
        if not settings.idempotency.IDEMPOTENCY_ENABLED:
            return None, None

        norm_body_key = None if body_key in (None, "") else body_key
        if self._header_key is not None:
            validated_header = validate_idempotency_key(self._header_key)
            if norm_body_key is not None:
                if not allow_legacy_body:
                    validated_body = validate_idempotency_key(norm_body_key)
                    if validated_body != validated_header:
                        raise IdempotencyKeyInvalidError(
                            "Idempotency-Key header conflicts with body idempotency_key."
                        )
                elif norm_body_key != validated_header:
                    raise IdempotencyKeyInvalidError(
                        "Idempotency-Key header conflicts with body idempotency_key."
                    )
            self.ctx.require_tenant()
            return validated_header, validated_header

        if norm_body_key is None:
            return None, None

        if norm_body_key == norm_body_key.strip() and IDEMPOTENCY_KEY_RE.fullmatch(norm_body_key):
            self.ctx.require_tenant()
            return norm_body_key, norm_body_key

        if not allow_legacy_body:
            validated_body = validate_idempotency_key(norm_body_key)
            self.ctx.require_tenant()
            return validated_body, validated_body

        legacy_key = validate_legacy_body_idempotency_key(norm_body_key)
        self.ctx.require_tenant()
        logger.warning(
            "idempotency_legacy_body_key_bypass",
            tenant_id=str(self.ctx.tenant_id),
            route_path=normalize_route_path(self.request.url.path),
        )
        return None, legacy_key

    def resolve_key(self, *, body_key: str | None = None) -> str | None:
        """Resolve header vs. canonical body key (strict 400 on non-canonical body keys)."""
        replay_key, _ = self._resolve_key_internal(body_key=body_key, allow_legacy_body=False)
        return replay_key

    def resolve_key_with_legacy_fallback(
        self, *, body_key: str | None = None
    ) -> tuple[str | None, str | None]:
        """Resolve ``(replay_key, external_key_seed)`` with backward-compatible legacy body keys.

        Returns ``(None, None)`` when ``IDEMPOTENCY_ENABLED=False`` or no key is supplied.
        Header-supplied keys always enforce the strict canonical format (400 on invalid or
        header/body mismatch). Canonical body-only keys receive full HTTP replay caching and
        external key derivation. Non-canonical printable legacy body keys (e.g. spaces, ``+``,
        ``=``, ``/``, ``@``) still validate against control/non-printable characters, require an
        active tenant, and return ``(None, body_key)`` so external provider keys remain tenant- and
        actor-isolated without breaking existing clients with HTTP 400.
        """
        return self._resolve_key_internal(body_key=body_key, allow_legacy_body=True)

    def derive_external_key(self, *, prefix: str, key: str) -> str:
        """Derive a deterministic, tenant- and actor-isolated external provider key."""
        self.ctx.require_tenant()
        return derive_external_idempotency_key(
            prefix=prefix,
            tenant_id=self.ctx.tenant_id,
            user_id=self.ctx.user_id,
            http_method=self.request.method,
            route_path=self.request.url.path,
            key=key,
        )

    async def _do_release_claim(self, *, record_id: UUID, lock_token: str) -> None:
        await self.ctx.db.rollback()
        await self._store.release(record_id=record_id, lock_token=lock_token, commit=True)

    async def _best_effort_cleanup(
        self,
        *,
        record_id: UUID,
        lock_token: str,
        scope: IdempotencyScope,
    ) -> None:
        try:
            await asyncio.wait_for(
                self._do_release_claim(record_id=record_id, lock_token=lock_token),
                timeout=_CLEANUP_TIMEOUT_SECONDS,
            )
        except _CLEANUP_ERRORS as exc:
            logger.warning(
                "idempotency_release_cleanup_failed",
                tenant_id=str(scope.tenant_id),
                route_path=scope.route_path,
                error_type=type(exc).__name__,
            )

    async def execute(
        self,
        action: Callable[[], Awaitable[Any]],
        *,
        status_code: int,
        response_model: Any,
        override_key: str | None = None,
        on_committed: Callable[[], Awaitable[Any]] | None = None,
        allow_external_overflow_sentinel: bool = False,
    ) -> Any:
        """Execute ``action`` under idempotency protection or replay a cached 2xx response.

        Contract note for Pattern B (``allow_external_overflow_sentinel=True``):
        callers MUST commit any required local DB writes before invoking the external
        side effect, because fencing-token loss in :meth:`IdempotencyStore.complete`
        rolls back uncommitted session state while still returning the external result
        and invoking ``on_committed``.
        """
        if not settings.idempotency.IDEMPOTENCY_ENABLED:
            return await action()

        raw_key = override_key if override_key is not None else self._header_key
        if raw_key is None:
            if self._required:
                raise IdempotencyKeyInvalidError("Idempotency-Key header is required.")
            return await action()

        validated_key = validate_idempotency_key(raw_key)
        self.ctx.require_tenant()

        raw_body = await self.request.body()
        request_hash = canonical_request_hash(
            method=self.request.method,
            path=self.request.url.path,
            query_items=self.request.query_params.multi_items(),
            body=raw_body,
            exclude_body_fields=self._exclude_body_fields,
        )
        scope = IdempotencyScope(
            tenant_id=self.ctx.tenant_id,
            user_id=self.ctx.user_id,
            http_method=self.request.method.strip().upper(),
            route_path=normalize_route_path(self.request.url.path),
            key=validated_key,
        )
        ttl = (
            self._ttl_seconds
            if self._ttl_seconds is not None
            else (
                settings.idempotency.IDEMPOTENCY_SECRET_TTL_SECONDS
                if self._encrypt_response
                else settings.idempotency.IDEMPOTENCY_DEFAULT_TTL_SECONDS
            )
        )

        outcome = await self._store.acquire(
            scope,
            request_hash=request_hash,
            ttl_seconds=ttl,
            lock_timeout_seconds=settings.idempotency.IDEMPOTENCY_LOCK_TIMEOUT_SECONDS,
        )
        if outcome.state == ClaimState.REPLAY:
            replay_status = outcome.response_status if outcome.response_status is not None else status_code
            replay_headers = {
                "Idempotent-Replayed": "true",
                "Idempotency-Key": validated_key,
            }
            if replay_status == 204 or outcome.has_response_body is False:
                return Response(
                    status_code=replay_status,
                    headers=replay_headers,
                    media_type=outcome.response_media_type,
                )
            if (
                outcome.has_response_body is None
                and isinstance(outcome.response_body, dict)
                and outcome.response_body == {_EMPTY_RESPONSE_SENTINEL_KEY: True}
            ):
                return Response(status_code=replay_status, headers=replay_headers)
            return JSONResponse(
                content=outcome.response_body,
                status_code=replay_status,
                headers=replay_headers,
                media_type=outcome.response_media_type or "application/json",
            )

        lock_token = outcome.lock_token or ""
        settled = False
        try:
            result = await action()

            if isinstance(result, Response):
                if not (200 <= result.status_code < 300):
                    settled = True
                    await self._best_effort_cleanup(
                        record_id=outcome.record_id,
                        lock_token=lock_token,
                        scope=scope,
                    )
                    return result

                effective_status, serialized, has_response_body, response_media_type = (
                    _extract_cacheable_response_payload(result)
                )
                return_value: Any = result
            else:
                adapter = _get_type_adapter(response_model)
                validated = adapter.validate_python(result, from_attributes=True)
                serialized = adapter.dump_python(validated, mode="json", by_alias=True)
                effective_status = status_code
                has_response_body = True
                response_media_type = "application/json"
                return_value = validated

            completed = await self._store.complete(
                record_id=outcome.record_id,
                lock_token=lock_token,
                status_code=effective_status,
                body=serialized,
                response_media_type=response_media_type,
                has_response_body=has_response_body,
                encrypt_response=self._encrypt_response,
                commit=True,
                allow_external_overflow_sentinel=allow_external_overflow_sentinel,
            )
            settled = True

            if not completed:
                if not allow_external_overflow_sentinel:
                    logger.warning(
                        "idempotency_lock_lost",
                        tenant_id=str(scope.tenant_id),
                        route_path=scope.route_path,
                        status="in_progress",
                    )
                    raise IdempotencyConflictError(idempotency_key=validated_key, retry_after=2)

                logger.warning(
                    "idempotency_lock_lost_post_external",
                    tenant_id=str(scope.tenant_id),
                    route_path=scope.route_path,
                    status="in_progress",
                )
        finally:
            if not settled:
                await self._best_effort_cleanup(
                    record_id=outcome.record_id,
                    lock_token=lock_token,
                    scope=scope,
                )

        if on_committed is not None:
            try:
                await on_committed()
            except _POST_COMMIT_ERRORS as exc:
                logger.warning(
                    "idempotency_on_committed_failed",
                    tenant_id=str(scope.tenant_id),
                    route_path=scope.route_path,
                    error_type=type(exc).__name__,
                )

        if isinstance(return_value, Response):
            return_value.headers["Idempotency-Key"] = validated_key
        else:
            self.response.headers["Idempotency-Key"] = validated_key
        return return_value


def idempotent_guard(
    *,
    encrypt_response: bool = False,
    ttl_seconds: int | None = None,
    required: bool = False,
    exclude_body_fields: Sequence[str] = (),
) -> Callable[..., IdempotencyGuard]:
    """Build a FastAPI dependency yielding an :class:`IdempotencyGuard`.

    Performs zero database queries during dependency resolution; acquisition runs inside
    :meth:`IdempotencyGuard.execute` only after auth, tenant resolution, RBAC, and
    Pydantic body validation succeed.
    """

    def _dependency(
        request: Request,
        response: Response,
        ctx: RequestContextDep,
        idempotency_key: Annotated[
            str | None,
            Header(
                alias="Idempotency-Key",
                description="Client-generated key identifying a single logical mutation intent.",
            ),
        ] = None,
    ) -> IdempotencyGuard:
        return IdempotencyGuard(
            request=request,
            response=response,
            ctx=ctx,
            header_key=idempotency_key,
            encrypt_response=encrypt_response,
            ttl_seconds=ttl_seconds,
            required=required,
            exclude_body_fields=exclude_body_fields,
        )

    return _dependency


__all__ = ["IdempotencyGuard", "idempotent_guard"]
