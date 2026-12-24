import time
from dataclasses import dataclass, replace
from typing import Any, Literal, NamedTuple, Protocol

from fastapi import Request

from src.app.core.config import settings
from src.app.core.logger import get_logger
from src.app.core.middleware_exempt import is_path_exempt
from src.app.core.middleware_state import (
    is_whitelisted,
    set_api_key_identity,
    set_token_blacklisted,
)
from src.app.core.security.api_key_identity import ApiKeyIdentity, resolve_api_key_identity
from src.app.core.security.auto_ban import (
    BanInfo,
    check_and_auto_ban,
    check_ban_and_rate_limit,
    check_ban_blacklist_and_rate_limit,
    get_ban_info,
)
from src.app.core.security.budgets import Identity, SecurityAction, probe
from src.app.core.security.jwt_utils import extract_jwt_claims_to_state, get_cached_jwt_payload
from src.app.core.security.rate_policy import (
    RateLimitVerdict,
    build_anonymous_aggregate_key,
    build_api_key_rate_limit_key,
    build_rate_limit_key,
    build_verdict,
    consume,
    resolve_rate_limits,
)
from src.app.core.utils.ip_utils import get_client_ip
from src.app.core.utils.path_utils import sanitize_path

logger = get_logger("src.app.middleware.rate_limit")

# P1: exempt paths that still cross the ban boundary. Webhook receivers skip
# rate limiting (third-party retries must never 429) but a banned IP stays
# banned. Every other exempt path (health probes, docs) is fully unchecked.
_BAN_CHECKED_EXEMPT_PREFIXES: tuple[str, ...] = (
    "/api/v1/billing/webhook",
    "/api/v1/webhooks/stripe",
)

# Refresh-budget paths get an identity-keyed security budget at the edge
# (early 429 + Retry-After). Matching is pre-routing on the raw path string,
# so "/api/v1/auth/refresh" is covered deliberately even though no such route
# exists today (the real route is /api/v1/account/refresh): refresh floods
# throttle at the edge regardless of route existence, and a future /auth/*
# refresh route inherits the budget. Pinned by
# test_refresh_budget_exceeded_returns_429 — do not "clean up" this entry.
_REFRESH_BUDGET_PATHS: frozenset[str] = frozenset({"/api/v1/account/refresh", "/api/v1/auth/refresh"})


@dataclass(frozen=True)
class AdmissionOutcome:
    action: Literal["passthrough", "reject_banned", "reject_invalid", "admit", "limited", "reject_auto_ban"]
    client_ip: str
    verdict: RateLimitVerdict | None = None
    ban_info: BanInfo | None = None
    violation_count: int = 0


class RequestAdmission(Protocol):
    async def evaluate(self, request: Request) -> AdmissionOutcome: ...


class _RateLimitContext(NamedTuple):
    user_id: Any
    tier_name: Any
    tenant_id: Any
    tier_id_raw: Any
    token: str | None
    jti: str | None
    path: str
    # An X-API-Key header was PRESENT. Not "the key is valid": admission runs
    # before the key is verified (bead g4my). Presence is all this needs - it
    # selects the API-key budget, which is keyed by source IP for exactly the
    # reason an unverified credential cannot be allowed to name a bucket.
    api_key: bool = False
    # Bead hfps / ADR-0023: the owner admission resolved for the presented key,
    # or None when it did not resolve. Present in the context (rather than read
    # back off request.state) so `_resolve_legacy_config` can state its budget
    # decision without a second lookup, and so the RAW key never lives on a
    # context that gets logged.
    api_key_identity: ApiKeyIdentity | None = None


class RequestAdmissionService:
    async def _evaluate_ip_filter(self, request: Request, client_ip: str) -> AdmissionOutcome | None:
        """Enforce manual IP blacklist and optional whitelist counter-bypass in one Redis pipeline."""
        want_whitelist = bool(settings.security.IP_WHITELIST_BYPASS_RATE_LIMIT)
        has_state_wl = hasattr(request.state, "ip_whitelisted")
        need_blacklist = bool(settings.security.IP_BLACKLIST_ENABLED)
        need_whitelist_lookup = (
            want_whitelist and not has_state_wl and bool(settings.security.IP_WHITELIST_ENABLED)
        )
        is_ip_blacklisted = False
        is_white = is_whitelisted(request.state) if (want_whitelist and has_state_wl) else False

        if need_blacklist or need_whitelist_lookup:
            from redis.exceptions import RedisError

            from src.app.core.exceptions.cache_exceptions import MissingClientError
            from src.app.core.guard.ip_rules import ip_filter_service

            try:
                bl_status, wl_status = await ip_filter_service.check_ip_status(client_ip)
                if need_blacklist:
                    is_ip_blacklisted = bool(bl_status)
                if need_whitelist_lookup:
                    is_white = bool(wl_status)
            except (MissingClientError, RedisError):
                logger.warning("ip_filter_lookup_failed", client_ip=client_ip)

        if is_ip_blacklisted:
            return AdmissionOutcome(
                "reject_banned",
                client_ip,
                ban_info=BanInfo(is_banned=True, reason="IP address is blacklisted"),
            )

        if want_whitelist and is_white:
            # P1: whitelist bypasses the *counter*, never the ban. A
            # banned IP stays rejected even when whitelisted.
            if settings.security.AUTO_BAN_ENABLED:
                ban_info = await get_ban_info(client_ip)
                if ban_info.is_banned:
                    return AdmissionOutcome("reject_banned", client_ip, ban_info=ban_info)
            return AdmissionOutcome(
                "admit",
                client_ip,
                build_verdict(
                    key="whitelisted",
                    limit=None,
                    period=None,
                    is_limited=False,
                    remaining=None,
                    bypassed=True,
                ),
            )
        return None

    async def evaluate(self, request: Request) -> AdmissionOutcome:
        # P2.3.2: Resolve client IP directly (IPFilterMiddleware removed).
        client_ip = get_client_ip(request)
        # R1-OPT: request.url.path is already parsed; re-serializing and
        # re-parsing the full URL per request returned an identical result.
        norm_path = request.url.path.rstrip("/").lower() or "/"
        if request.method == "OPTIONS":
            return await self._passthrough_unless_banned(client_ip)
        if is_path_exempt(norm_path):
            if norm_path in _BAN_CHECKED_EXEMPT_PREFIXES or norm_path.startswith(
                tuple(f"{prefix}/" for prefix in _BAN_CHECKED_EXEMPT_PREFIXES)
            ):
                return await self._passthrough_unless_banned(client_ip)
            return AdmissionOutcome("passthrough", client_ip)
        # P0-B (15.1): Enforce manual IP blacklist (`IP_BLACKLIST_ENABLED`) and
        # optional whitelist bypass in ONE `check_ip_status` lookup per request.
        ip_filter_outcome = await self._evaluate_ip_filter(request, client_ip)
        if ip_filter_outcome is not None:
            return ip_filter_outcome

        # C1: refresh endpoints get an identity-keyed security budget at the
        # edge (early 429 + Retry-After) instead of an unconditional skip.
        # Placed AFTER the whitelist branch: operator-declared whitelisted IPs
        # keep the documented counter-bypass; the endpoint's own `auth` budget
        # still caps them (defense-in-depth).
        if norm_path in _REFRESH_BUDGET_PATHS:
            return await self._evaluate_refresh_budget(client_ip)

        # P1-2 (16.2) + P1 (R1-55): Reject dual credentials (Bearer + X-API-Key)
        # with 400 at the admission edge, while keeping the auto-ban verdict
        # authoritative so a banned IP still receives 403 reject_banned.
        if "x-api-key" in request.headers and request.headers.get("Authorization", "").lower().startswith("bearer "):
            if settings.security.AUTO_BAN_ENABLED:
                ban_info = await get_ban_info(client_ip)
                if ban_info.is_banned:
                    return AdmissionOutcome("reject_banned", client_ip, ban_info=ban_info)
            logger.warning("ambiguous_dual_credentials_rejected", client_ip=client_ip, path=norm_path)
            return AdmissionOutcome("reject_invalid", client_ip)

        ctx = await self._get_rate_limit_config(request)
        degraded = False
        # P0-B (15.2): Only a RESOLVED API-key identity (`ctx.api_key_identity is not None`)
        # qualifies for the API-key budget and aggregate/auto-ban exemptions.
        # Previously `bool(ctx.api_key)` checked header presence alone, letting any
        # unauthenticated caller send `X-API-Key: fake` to amplify their rate limit
        # 100x (10/hr -> 1000/hr), bypass ANONYMOUS_IP_AGGREGATE_LIMIT, and disable
        # auto-ban completely. Unrecognized/empty headers are metered as anonymous.
        api_key_metered = ctx.api_key_identity is not None and ctx.token is None
        # P3.1.2: GCRA is the sole rate-limiting engine (fixed-window retired).
        if settings.security.AUTO_BAN_ENABLED and ctx.user_id and ctx.token:
            downgraded_to_anonymous = False
            # F-10: set only by the branch that folds the anonymous aggregate
            # ceiling into its composite call; ``None`` means "the ceiling, if
            # applicable, still has to be evaluated separately below".
            aggregate: tuple[bool, int, int] | None = None
            (
                is_blacklisted,
                limit,
                period,
                key,
                ban_info,
                (is_limited, remaining, retry_after, degraded),
            ) = await check_ban_blacklist_and_rate_limit(
                client_ip=client_ip,
                token=ctx.token,
                jti=ctx.jti,
                user_id=ctx.user_id,
                tier_name=ctx.tier_name,
                tenant_id=ctx.tenant_id,
                tier_id_raw=ctx.tier_id_raw,
                anonymous_ip=client_ip,
                path=ctx.path,
            )
            set_token_blacklisted(request.state, is_blacklisted)
            if is_blacklisted is not False:
                logger.info(
                    "blacklisted_token_treated_as_anonymous",
                    user_id=ctx.user_id,
                    treated_as_anonymous=True,
                )
                # S-17: flag the downgrade so the GCRA seam applies the anonymous ceiling.
                downgraded_to_anonymous = True
            if ban_info.is_banned:
                return AdmissionOutcome("reject_banned", client_ip, ban_info=ban_info)
        else:
            limit, period, key, downgraded_to_anonymous = await self._resolve_legacy_config(request, ctx)
            aggregate = None

            if settings.security.AUTO_BAN_ENABLED:
                # F-10: the anonymous per-IP aggregate ceiling rides in the SAME
                # round-trip when this request will be metered as anonymous, so
                # an anonymous caller makes 1 RTT instead of 2.
                aggregate_limit, aggregate_period = settings.rate_limit.ANONYMOUS_IP_AGGREGATE_LIMIT
                fold_aggregate = (
                    (not ctx.user_id or downgraded_to_anonymous)
                    and not api_key_metered
                    and bool(aggregate_limit)
                    and aggregate_limit > 0
                )
                ban_info, (is_limited, remaining, retry_after, degraded), aggregate = (
                    await check_ban_and_rate_limit(
                        client_ip,
                        key,
                        limit,
                        period,
                        aggregate_limit=aggregate_limit if fold_aggregate else 0,
                        aggregate_period=aggregate_period if fold_aggregate else 0,
                    )
                )
                if ban_info.is_banned:
                    return AdmissionOutcome("reject_banned", client_ip, ban_info=ban_info)
            else:
                is_limited, remaining, retry_after, degraded = await consume(key, limit, period)

        # S-17: a revoked token is anonymous from here on. Clear the pre-
        # downgrade `sub` so downstream `not ctx.user_id` checks apply the
        # anonymous ceiling instead of treating the caller as authenticated.
        if downgraded_to_anonymous:
            ctx = ctx._replace(user_id=None)

        if is_limited:
            logger.warning(
                "rate_limit_exceeded",
                key=key,
                limit=limit,
                period=period,
            )
        # Run-3 N-1: per-path buckets alone cannot bound anonymous traffic, because
        # `sanitize_path` only collapses numeric/UUID segments, so an attacker can
        # rotate string segments and dodge auto-bans. An IP-keyed aggregate ceiling
        # applied to anonymous traffic (only when the per-path check passes) bounds
        # the total under a constant path token. Authenticated callers are unaffected.
        #
        # F-10: when the GCRA branch folded the ceiling into its composite call
        # (`aggregate is not None`) this is a READ of that result, not a second
        # round-trip. Otherwise (fixed-window operators, the authed composite
        # branch) the ceiling is evaluated separately. The fold is skipped when the
        # per-path leg already rejected, matching the separate call's short-circuit.
        if aggregate is None and not is_limited and not ctx.user_id and not api_key_metered:
            aggregate = await self._check_anonymous_aggregate(client_ip)
        if aggregate is not None and aggregate[0]:
            # Only the REJECTION is taken from the aggregate ceiling. The
            # per-path `remaining` header keeps reporting the per-route
            # budget, which is what a well-behaved client paces against;
            # overwriting it with the aggregate value changed the documented
            # header contract for every anonymous caller.
            is_limited = True
            remaining = 0
            retry_after = aggregate[2]

        verdict = build_verdict(
            key=key,
            limit=limit,
            period=period,
            is_limited=is_limited,
            remaining=remaining,
            retry_after=retry_after,
            degraded=degraded,
        )
        if is_limited:
            if api_key_metered:
                # Deliberately excluded from auto-bans (same rationale as
                # `_evaluate_refresh_budget`): integration traffic usually comes from
                # a shared NAT, so one over-budget caller would ban the IP for every
                # other integration behind it for `AUTO_BAN_DURATION`. Answers with
                # 429 + Retry-After instead.
                return AdmissionOutcome("limited", client_ip, verdict)
            return await self._handle_violation(client_ip, verdict)
        return AdmissionOutcome("admit", client_ip, verdict)

    async def _check_anonymous_aggregate(self, client_ip: str) -> tuple[bool, int, int] | None:
        """Consume the per-IP aggregate ceiling for anonymous traffic.

        Returns ``None`` when the ceiling is disabled, otherwise the
        ``(is_limited, remaining, retry_after)`` triple for the aggregate bucket.

        Fails in the same direction as the rest of the limiter: the per-path
        ``consume`` call already decided fail-open/fail-closed for this request,
        so a degraded aggregate read is not allowed to flip a request that the
        per-path layer admitted. This ceiling can only ever ADD rejections.
        """
        aggregate_limit, aggregate_period = settings.rate_limit.ANONYMOUS_IP_AGGREGATE_LIMIT
        if not aggregate_limit or aggregate_limit <= 0:
            return None

        key = build_anonymous_aggregate_key(client_ip)
        try:
            is_limited, remaining, retry_after, _degraded = await consume(key, aggregate_limit, aggregate_period)
        except Exception as exc:  # noqa: BLE001 - ceiling must not break admission
            logger.warning("anonymous_aggregate_check_failed", error=str(exc), key=key)
            return None

        if is_limited:
            logger.warning(
                "anonymous_aggregate_rate_limit_exceeded",
                key=key,
                limit=aggregate_limit,
                period=aggregate_period,
            )
        return is_limited, remaining, retry_after

    async def _passthrough_unless_banned(self, client_ip: str) -> AdmissionOutcome:
        if settings.security.IP_BLACKLIST_ENABLED:
            from redis.exceptions import RedisError

            from src.app.core.exceptions.cache_exceptions import MissingClientError
            from src.app.core.guard.ip_rules import ip_filter_service

            try:
                bl_status, _wl_status = await ip_filter_service.check_ip_status(client_ip)
                if bl_status:
                    return AdmissionOutcome(
                        "reject_banned",
                        client_ip,
                        ban_info=BanInfo(is_banned=True, reason="IP address is blacklisted"),
                    )
            except (MissingClientError, RedisError):
                logger.warning("ip_filter_lookup_failed", client_ip=client_ip)
        if settings.security.AUTO_BAN_ENABLED:
            ban_info = await get_ban_info(client_ip)
            if ban_info.is_banned:
                return AdmissionOutcome("reject_banned", client_ip, ban_info=ban_info)
        return AdmissionOutcome("passthrough", client_ip)

    async def _evaluate_refresh_budget(self, client_ip: str) -> AdmissionOutcome:
        """Evaluate the refresh-token probing budget (C1).

        Banned IPs stay rejected (ban boundary preserved from the old
        ``_passthrough_unless_banned`` skip); clean IPs get the ``refresh``
        security budget (fail-closed per C2) so rotation-marker floods get
        an early 429 + Retry-After at the edge.
        """
        if settings.security.AUTO_BAN_ENABLED:
            ban_info = await get_ban_info(client_ip)
            if ban_info.is_banned:
                return AdmissionOutcome("reject_banned", client_ip, ban_info=ban_info)
        verdict = await probe(SecurityAction.REFRESH, Identity(ip=client_ip))
        if verdict.is_limited:
            # Deliberately NOT auto-ban eligible: 429 + Retry-After only, so a
            # shared NAT behind the budget never earns an AUTO_BAN_DURATION
            # outage for every user behind it.
            return AdmissionOutcome("limited", client_ip, verdict)
        return AdmissionOutcome("admit", client_ip, verdict)

    async def _handle_violation(self, client_ip: str, verdict: RateLimitVerdict) -> AdmissionOutcome:
        if settings.security.AUTO_BAN_ENABLED and client_ip:
            try:
                was_banned, violation_count = await check_and_auto_ban(client_ip)
            except Exception as auto_ban_err:
                logger.warning(
                    "auto_ban_check_failed",
                    ip=client_ip,
                    error=str(auto_ban_err),
                )
                was_banned, violation_count = False, 0
            if was_banned:
                logger.warning(
                    "auto_ban_triggered",
                    ip=client_ip,
                    violations=violation_count,
                    threshold=settings.security.AUTO_BAN_THRESHOLD,
                )
                # P3: RateLimitVerdict is frozen — build the final headers
                # dict up front instead of mutating the shared mapping.
                ban_headers = {
                    **verdict.headers,
                    "X-Banned": "true",
                    "X-Ban-Reason": f"Auto-ban after {violation_count} violations",
                }
                try:
                    fresh_ban_info = await get_ban_info(client_ip)
                    if fresh_ban_info.expires_at:
                        ban_retry_after = int(fresh_ban_info.expires_at - time.time()) + 1
                        if ban_retry_after > 0:
                            ban_headers["Retry-After"] = str(ban_retry_after)
                except Exception as exc:
                    # H2: log-and-continue — the ban verdict stands without
                    # Retry-After when the fresh TTL read fails.
                    logger.debug("auto-ban TTL refresh failed", error=str(exc))
                verdict = replace(verdict, headers=ban_headers)
                return AdmissionOutcome("reject_auto_ban", client_ip, verdict, violation_count=violation_count)
        return AdmissionOutcome("limited", client_ip, verdict)

    async def _get_rate_limit_config(self, request: Request) -> _RateLimitContext:
        # Identity comes from the verified token payload, never from request.state.
        # Admission runs before routing (core/guard/ordering.py places RateLimit
        # ahead of Tenant), so the auth dependency has not written identity
        # attributes yet. Reading them here always resolved to None — a state
        # contract no production writer honoured, which let a test fabricating
        # those fields look load-bearing. jwt_payload is the one identity carrier
        # on request.state with a real writer (extract_jwt_claims_to_state).
        auth_header = request.headers.get("Authorization", "")
        token = auth_header[7:] if auth_header.lower().startswith("bearer ") else None
        cached_payload = get_cached_jwt_payload(request)
        if cached_payload is None and token:
            cached_payload = await extract_jwt_claims_to_state(request)
        user_id = cached_payload.get("sub") if cached_payload else None
        tier_name = cached_payload.get("tier_name") if cached_payload else None
        tenant_id = cached_payload.get("tenant_id") if cached_payload else None
        tier_id_raw = cached_payload.get("tier_id") if cached_payload else None
        jti = cached_payload.get("jti") if cached_payload else None
        # P1: the exempt checks in evaluate() match on the lowercased path —
        # the bucket key must use the same normalization or /API/V1/X and
        # /api/v1/x mint separate buckets (and dodge tier-policy matching).
        path = sanitize_path(request.url.path.lower())
        # Bead g4my: presence of the API-key header, nothing more. The same
        # `"X-API-Key" in request.headers` seam decides authentication in
        # src/app/api/deps/auth.py::resolve_principal, and reading it here keeps
        # the two agreeing on what counts as a keyed request. The key is NOT
        # validated here - it cannot be, admission precedes the auth deps - which
        # is exactly why the budget it selects is keyed by source IP.
        api_key_header = request.headers.get("x-api-key")
        api_key = api_key_header is not None
        # Bead hfps / ADR-0023: resolve the key ONCE here, at the edge, so the
        # owner's identity (and tier) is not invisible to the budget decision. One
        # Redis GET on an entry every API-key request already reads, and
        # `get_user_by_api_key` consumes the result below instead of re-probing —
        # the request pays the same one GET it paid before. Admission runs first,
        # so binding on request.state is the only way to make that possible.
        #
        # An EMPTY header value is a presented-but-unusable key: it stays
        # `api_key` (so it is metered, not served anonymously) and resolves to
        # nothing (so it cannot name a bucket).
        identity: ApiKeyIdentity | None = None
        if api_key and token is None and api_key_header:
            from redis.exceptions import RedisError

            from src.app.core.exceptions.cache_exceptions import MissingClientError

            try:
                identity = await resolve_api_key_identity(api_key_header)
            except (RedisError, MissingClientError, ValueError, TypeError, KeyError, OSError) as exc:
                logger.warning("api_key_identity_prefetch_failed", error=str(exc))
                identity = None
            set_api_key_identity(request.state, identity)
        # A bearer credential wins for metering, which is what g4my's
        # `ctx.token is None` condition already meant and is unchanged here.
        if identity is not None and identity.tier_name:
            # Owner tier selects the budget and gates the owner bucket. Identities lacking a tier
            # (legacy ADR-0023 cache entries or tierless owners) keep `user_id` as `None` to route
            # to g4my's per-source-IP budget. Forcing the owner bucket without a tier would trigger
            # `resolve_rate_limits`' authenticated fallback (50/hr), causing an unintended 20x restriction.
            user_id = identity.user_id
            tier_name = identity.tier_name
            tier_id_raw = identity.tier_id
            tenant_id = identity.tenant_id
        return _RateLimitContext(
            user_id,
            tier_name,
            tenant_id,
            tier_id_raw,
            token,
            jti,
            path,
            api_key,
            identity,
        )

    async def _resolve_legacy_config(self, request: Request, ctx: _RateLimitContext) -> tuple[int, int, str, bool]:
        user_id = ctx.user_id
        tier_name = ctx.tier_name
        tier_id = ctx.tier_id_raw
        if user_id and ctx.token:
            from src.app.core.security.token_blacklist_cache import is_token_blacklisted

            is_blacklisted = await is_token_blacklisted(ctx.token, jti=ctx.jti)
            set_token_blacklisted(request.state, is_blacklisted)
            if is_blacklisted is not False:
                logger.info(
                    "blacklisted_token_treated_as_anonymous",
                    user_id=user_id,
                    treated_as_anonymous=True,
                )
                # P1: downgrade clears the whole tier identity so resolution
                # falls to the anonymous default — keeping tier_id would let
                # a revoked premium token keep premium per-path policy.
                user_id = None
                tier_name = None
                tier_id = None
        limit, period = await resolve_rate_limits(ctx.path, tier_id=tier_id, tier_name=tier_name, user_id=user_id)
        raw_ip = get_client_ip(request) if not user_id else None
        # P2: collapse missing/unparseable client IPs to None so they share
        # one explicit "unknown" bucket instead of colliding with (or
        # fragmenting around) a literal IP-looking string.
        anonymous_ip = raw_ip if isinstance(raw_ip, str) and raw_ip and raw_ip != "unknown" else None
        # P0-B (15.2): Resolved untiered API-key identities (valid key in cache
        # whose owner has no tier name) receive the named API-key budget instead
        # of the authenticated fallback (50/hr) or anonymous default (10/hr).
        # Unverified/fake X-API-Key headers (`ctx.api_key_identity is None`) fall
        # through to the anonymous bucket + aggregate ceiling + auto-ban.
        if ctx.api_key_identity is not None and ctx.token is None and user_id is None:
            api_key_limit, api_key_period = settings.rate_limit.API_KEY_LIMIT
            return api_key_limit, api_key_period, build_api_key_rate_limit_key(ctx.path, anonymous_ip), False
        key = build_rate_limit_key(ctx.path, user_id=user_id, tenant_id=ctx.tenant_id, anonymous_ip=anonymous_ip)
        # S-17: tell the caller the caller was downgraded, so the anonymous
        # aggregate ceiling is not skipped for a caller who is now anonymous.
        return limit, period, key, user_id is None and ctx.user_id is not None
