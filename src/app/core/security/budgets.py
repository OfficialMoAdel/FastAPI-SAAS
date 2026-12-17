"""Security budget seam: one owner for identity keying, leg composition, and refusal.

A Security budget (CONTEXT.md) is an identity-keyed brute force budget checked
after routing, at the endpoint layer. It is distinct from Path policy, the
``(limit, period)`` resolved for a path + tier at the edge. Both produce a
Verdict — the outcome of ONE counter check — and this module is the only place
a security budget's Verdict is assembled.

A door supplies an :class:`Identity` (facts about who is acting) and a
:class:`SecurityAction`. The leg set, key namespace, fail-closed policy, and
refusal all come from :data:`BUDGETS`. A door cannot add, drop, or re-key a
leg, assemble a key, or pass a free-form identity string. The namespace half
comes from ``leg.budget``, never from the action or caller input.

The three MFA actions stay three doors: ``POST /mfa/verify`` is a session
step-up, ``POST /mfa/complete-login`` is unauthenticated mid-login. They meter
separately and converge only on the durable Lua lockout in
``MFAService._check_mfa_lockout``, which the definitions declare rather than
compose — composing it would couple a generic module to one feature.

Tenant scope is DELIBERATELY GLOBAL, and now structurally so: ``check`` and
``probe`` take no ``tenant_id``, so no code path can scope a key. The edge
doors cannot supply one (``GUARD_ORDER`` runs RateLimit before Tenant), and
scoping the IP-keyed AUTH/PASSKEY_LOGIN/REFRESH budgets would let an attacker
mint a fresh budget per tenant header. Enabling scoping needs a coordinated
Redis key migration; the contract test pins today's global keys so that
becomes a visible act, not an accident.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from src.app.core.config import settings
from src.app.core.security.rate_policy import (
    RateLimitVerdict,
    build_rate_limit_key,
    build_verdict,
    consume,
)

__all__ = [
    "BUDGETS",
    "BudgetDef",
    "DurableLockout",
    "Identity",
    "KeyKind",
    "Leg",
    "SecurityAction",
    "check",
    "probe",
    "validate_budget_definitions",
]


class SecurityAction(StrEnum):
    """The security action being attempted. Names a *budget*, not a path.

    A security budget is endpoint semantics keyed on identity, so the caller
    names the action and the budget definition names the meters.

    Values are unique per *door* and are NOT the meter names: two doors meter
    ``mfa_verify`` at different identity kinds, so meter-shaped names would
    alias and collapse their BUDGETS entries. Distinct values also make it
    visible that the key namespace comes from ``leg.budget``, never this enum.
    """

    AUTH = "auth"
    MFA_STEPUP_VERIFY = "mfa_stepup_verify"
    MFA_VERIFY_PENDING = "mfa_verify_pending"
    MFA_VERIFY_ACCOUNT = "mfa_verify_account"
    MFA_MUTATE = "mfa_mutate"
    PASSKEY_LOGIN = "passkey_login"
    MAGIC_LINK_SEND = "magic_link_send"
    MAGIC_LINK_VERIFY = "magic_link_verify"
    REFRESH = "refresh"
    AI_CHAT = "ai_chat"


class KeyKind(StrEnum):
    """Which identity fact a leg meters, and how that fact is rendered.

    ``render`` produces the exact string today's doors hand-assembled, so the
    Redis key bytes are preserved. A kind never accepts caller-composed key
    material.
    """

    USER = "user"
    USER_PREFIXED = "user:"
    IP = "ip"
    TOKEN = "token"
    EMAIL = "email"

    @property
    def identity_field(self) -> str:
        """The :class:`Identity` attribute this kind reads.

        Named separately from the value: the value is the *rendering* prefix
        ("user:", "email"), while a door author needs to know which field of
        Identity to populate when a leg rejects.
        """
        if self in (KeyKind.USER, KeyKind.USER_PREFIXED):
            return "user_id"
        if self is KeyKind.EMAIL:
            return "email_hash"
        return str(self)

    def render(self, fact: Any) -> str:
        """Render an identity fact into the identifier slot of the budget key."""
        if self is KeyKind.USER_PREFIXED:
            return f"user:{fact}"
        if self is KeyKind.EMAIL:
            return f"email:{fact}"
        return str(fact)


@dataclass(frozen=True, slots=True)
class Identity:
    """Facts about who is acting. Facts only — never a pre-assembled key.

    ``user_id`` is deliberately *not* normalised here: an int and its decimal
    string must produce identical key bytes, and that normalisation belongs in
    one place, the key builder. Golden tests pin both spellings.
    """

    user_id: str | int | None = None
    ip: str | None = None
    token: str | None = None
    email_hash: str | None = None

    def fact_for(self, kind: KeyKind) -> Any:
        """The raw fact this leg meters, or None when the door did not supply it."""
        match kind:
            case KeyKind.USER | KeyKind.USER_PREFIXED:
                return self.user_id
            case KeyKind.IP:
                return self.ip
            case KeyKind.TOKEN:
                return self.token
            case KeyKind.EMAIL:
                return self.email_hash


@dataclass(frozen=True, slots=True)
class Leg:
    """One counter within a budget definition.

    ``budget`` is the ``SECURITY_BUDGETS`` entry supplying ``(limit, period)``
    *and* the key namespace. It is intentionally independent of the action's
    own name: the per-account MFA leg names ``mfa_verify_global`` so it meters
    separately from the 5/60 token and step-up legs.
    """

    kind: KeyKind
    budget: str
    required: bool = True


@dataclass(frozen=True, slots=True)
class DurableLockout:
    """A non-rate-budget control that sits behind a budget's legs.

    Declared so the layering lives in one table and cannot rot into a lie; not
    composed, because its mechanism and refusal differ from a counter leg.
    """

    owner: str
    attribute: str
    key_pattern: str
    refusal: str
    reached_via: str
    """Attribute on ``owner`` whose body enforces the lockout, so the contract
    test can check the enforcement point as well as the declaration."""


@dataclass(frozen=True, slots=True)
class BudgetDef:
    """The complete definition of one security action."""

    action: SecurityAction
    legs: tuple[Leg, ...]
    durable_lockout: DurableLockout | None = None
    #: Whether this budget MUST be declared in SECURITY_BUDGETS_FAIL_CLOSED,
    #: so a Redis outage keeps refusing instead of admitting. True for every
    #: identity-keyed brute-force control. False is a deliberate, visible
    #: opt-out for a quota: failing it CLOSED would take the feature down on
    #: any Redis blip, which is an availability decision, not a security one.
    #: validate_budget_definitions() enforces that the table and the config
    #: agree in BOTH directions, so neither side can drift silently.
    fail_closed: bool = True


# Both MFA verification doors reach the same durable lockout through
# verify_totp_token -> _check_mfa_lockout. Declared once and referenced by
# both actions so the two doors cannot diverge in how they declare their
# backstop; the contract test pins that both still route through it.
_MFA_DURABLE_LOCKOUT = DurableLockout(
    owner="src.app.modules.auth.services.mfa",
    attribute="MFAService._check_mfa_lockout",
    key_pattern="mfa_attempts:{user_id}",
    refusal="401 UnauthorizedError('MFA locked...')",
    reached_via="MFAService.verify_totp_token",
)

BUDGETS: Mapping[SecurityAction, BudgetDef] = {
    SecurityAction.AUTH: BudgetDef(
        action=SecurityAction.AUTH,
        legs=(Leg(KeyKind.IP, "auth", required=False),),
    ),
    SecurityAction.PASSKEY_LOGIN: BudgetDef(
        action=SecurityAction.PASSKEY_LOGIN,
        legs=(Leg(KeyKind.IP, "passkey_login", required=False),),
    ),
    SecurityAction.MAGIC_LINK_SEND: BudgetDef(
        action=SecurityAction.MAGIC_LINK_SEND,
        legs=(Leg(KeyKind.EMAIL, "magic_link_send"),),
    ),
    # R2-24: the verify door was the only un-metered step in the magic-link
    # flow. Keyed on the IP, NOT the token: a per-token counter gives an
    # attacker a fresh budget for every guess, and the email is only known
    # after the token is peeked — so a flood of invalid tokens would never be
    # metered by an email-keyed leg. 256-bit token entropy makes guessing
    # infeasible; this bounds cheap DoS.
    SecurityAction.MAGIC_LINK_VERIFY: BudgetDef(
        action=SecurityAction.MAGIC_LINK_VERIFY,
        legs=(Leg(KeyKind.IP, "magic_link_verify", required=False),),
    ),
    SecurityAction.MFA_MUTATE: BudgetDef(
        action=SecurityAction.MFA_MUTATE,
        legs=(Leg(KeyKind.USER, "mfa_mutate"),),
    ),
    SecurityAction.REFRESH: BudgetDef(
        action=SecurityAction.REFRESH,
        legs=(Leg(KeyKind.IP, "refresh", required=False),),
    ),
    SecurityAction.AI_CHAT: BudgetDef(
        action=SecurityAction.AI_CHAT,
        legs=(Leg(KeyKind.USER, "ai_chat"),),
        # Not a brute-force control: it meters per-user AI usage, not an
        # attack. Failing it closed would make the AI feature unavailable on
        # any Redis blip, so the posture follows RATE_LIMIT_FAIL_OPEN like
        # ordinary path policy.
        fail_closed=False,
    ),
    # --- MFA verification: three doors, three meters, deliberately separate ---
    #
    # Step-up: POST /mfa/verify, authenticated session, account known up front.
    SecurityAction.MFA_STEPUP_VERIFY: BudgetDef(
        action=SecurityAction.MFA_STEPUP_VERIFY,
        legs=(Leg(KeyKind.USER, "mfa_verify"),),
        durable_lockout=_MFA_DURABLE_LOCKOUT,
    ),
    # Pending token: POST /mfa/complete-login, charged BEFORE the pending token
    # is peeked, because the account is not known until the peek succeeds.
    SecurityAction.MFA_VERIFY_PENDING: BudgetDef(
        action=SecurityAction.MFA_VERIFY_PENDING,
        legs=(Leg(KeyKind.TOKEN, "mfa_verify"),),
    ),
    # Per-account backstop across rotating pending tokens. 15/60, deliberately
    # 3x the 5-attempt durable lockout so the lockout stays the first
    # observable control and this leg only backstops distributed spraying.
    SecurityAction.MFA_VERIFY_ACCOUNT: BudgetDef(
        action=SecurityAction.MFA_VERIFY_ACCOUNT,
        legs=(Leg(KeyKind.USER_PREFIXED, "mfa_verify_global"),),
        durable_lockout=_MFA_DURABLE_LOCKOUT,
    ),
}


def validate_budget_definitions() -> None:
    """Assert every leg names a CONFIGURED and FAIL-CLOSED budget. Boot gate.

    Leg budget names come from this table, so an operator who removes one from
    ``SECURITY_BUDGETS`` would otherwise hit a ``KeyError`` on the first
    request that meters it. This turns that into a boot failure, and retires
    the old call-site fallback where a door silently substituted a different
    budget name when the preferred one was absent.
    """
    configured = settings.rate_limit.SECURITY_BUDGETS
    missing = sorted(
        f"{action} leg {leg.kind} -> {leg.budget}"
        for action, definition in BUDGETS.items()
        for leg in definition.legs
        if leg.budget not in configured
    )
    if missing:
        raise RuntimeError(
            "security budget definitions reference unconfigured budgets: "
            + "; ".join(missing)
            + f". Configured: {sorted(configured)}"
        )

    # A budget configured here but absent from SECURITY_BUDGETS_FAIL_CLOSED
    # still boots clean, then fails OPEN on a Redis outage. Each BudgetDef
    # declares its posture, so the two config lists and this table cannot
    # disagree without a boot failure.
    fail_closed_cfg = settings.rate_limit.SECURITY_BUDGETS_FAIL_CLOSED
    wrong_posture = sorted(
        f"{action} leg {leg.kind} -> {leg.budget} "
        f"(declares fail_closed={definition.fail_closed}, "
        f"{'absent from' if definition.fail_closed else 'present in'} "
        "SECURITY_BUDGETS_FAIL_CLOSED)"
        for action, definition in BUDGETS.items()
        for leg in definition.legs
        if (leg.budget in fail_closed_cfg) is not definition.fail_closed
    )
    if wrong_posture:
        raise RuntimeError(
            "security budget fail-closed posture disagrees with configuration: "
            + "; ".join(wrong_posture)
            + f". Declared: {sorted(fail_closed_cfg)}"
        )


def _definition(action: SecurityAction) -> BudgetDef:
    """Resolve a budget definition, failing loud on an unknown action."""
    try:
        return BUDGETS[SecurityAction(action)]
    except (KeyError, ValueError):
        raise KeyError(
            f"Unknown security action {str(action)!r}; known actions: {sorted(str(a) for a in BUDGETS)}"
        ) from None


def _render_leg(leg: Leg, identity: Identity, action: SecurityAction) -> str:
    """Render one leg's identity fact, or fail loud when it is missing.

    A missing fact is ``None`` or ``""``, which preserves today's bytes for an
    optional leg: the doors used to pass ``client_ip or "unknown"``, so both
    keyed the literal ``unknown`` bucket. Falsy-but-present facts
    (``user_id=0``) are NOT absent and render normally. For a required leg a
    missing fact fails loud instead of silently landing in
    ``build_rate_limit_key``'s anonymous branch.
    """
    fact = identity.fact_for(leg.kind)
    if fact is None or fact == "":
        if leg.required:
            raise ValueError(
                f"security action {str(action)!r} requires identity fact "
                f"{leg.kind.identity_field!r} for its {leg.budget} leg"
            )
        return "unknown"
    return leg.kind.render(fact)


def _leg_key(leg: Leg, rendered: str) -> str:
    """Build one leg's Redis key.

    The namespace half comes from ``leg.budget``, never from the action or
    caller input. ``rendered`` is non-empty by construction, so this always
    takes the identifier branch of ``build_rate_limit_key`` and cannot silently
    land in the anonymous bucket. No ``tenant_id``: keys are installation-wide
    by design (see the module docstring).
    """
    return build_rate_limit_key(f"budget:{leg.budget}", user_id=rendered)


async def _evaluate(
    action: SecurityAction,
    identity: Identity,
    *,
    limiter: Any,
) -> tuple[BudgetDef, Leg | None, RateLimitVerdict]:
    """Meter every leg of ``action``; return the first limited leg's verdict.

    Two passes, always: pass 1 renders and validates every leg, pass 2 charges.
    A partial identity therefore raises before any counter is touched, so a
    rejected call can never leave a charge behind.

    Returns ``(definition, limited_leg_or_None, verdict)``. When nothing is
    limited, ``limited_leg`` is None and the verdict belongs to the first leg,
    which is what carries ``limit``/``remaining`` for response headers.
    """
    definition = _definition(action)

    # Pass 1 — validate the whole leg set is satisfiable.
    rendered = [_render_leg(leg, identity, action) for leg in definition.legs]
    keys = [_leg_key(leg, text) for leg, text in zip(definition.legs, rendered, strict=True)]

    # Pass 2 — charge.
    first_verdict: RateLimitVerdict | None = None
    for leg, key in zip(definition.legs, keys, strict=True):
        limit, period = settings.rate_limit.SECURITY_BUDGETS[leg.budget]
        is_limited, remaining, retry_after, degraded = await consume(
            key,
            limit,
            period,
            fail_closed=leg.budget in settings.rate_limit.SECURITY_BUDGETS_FAIL_CLOSED,
            limiter=limiter,
        )
        verdict = build_verdict(
            key=key,
            limit=limit,
            period=period,
            is_limited=is_limited,
            remaining=remaining,
            retry_after=retry_after,
            degraded=degraded,
        )
        if first_verdict is None:
            first_verdict = verdict
        if is_limited:
            return definition, leg, verdict

    # Unreachable while every definition has >= 1 leg; stated so a future
    # zero-leg definition fails loudly instead of returning None.
    if first_verdict is None:
        raise ValueError(f"security action {str(action)!r} has no legs")
    return definition, None, first_verdict


async def check(
    action: SecurityAction,
    identity: Identity,
    *,
    limiter: Any = None,
) -> None:
    """Meter ``action`` against ``identity``; raise on the first limited leg.

    The single refusal site for security budgets. Returns None when every leg
    has remaining capacity. No ``tenant_id``: keys are installation-wide by
    design (see the module docstring).

    Raises:
        RateLimitExceededError: a leg is over its limit (429, Retry-After).
        ValueError: a required identity fact was not supplied.
        KeyError: unknown action.
    """
    from src.app.shared.exceptions import RateLimitExceededError

    definition, limited_leg, verdict = await _evaluate(action, identity, limiter=limiter)
    if limited_leg is None:
        return
    raise RateLimitExceededError(
        f"Too many {str(definition.action)} attempts. Please try again in {verdict.retry_after_seconds()} seconds.",
        retry_after=verdict.retry_after_seconds(),
    )


async def probe(
    action: SecurityAction,
    identity: Identity,
    *,
    limiter: Any = None,
) -> RateLimitVerdict:
    """Meter ``action`` exactly as :func:`check` does, returning the Verdict.

    For the two callers whose transport response is shaped by the numbers —
    admission (an ``AdmissionOutcome``) and the AI Depends (an
    ``HTTPException`` carrying ``X-RateLimit-*``). Those two must not be handed
    a bare exception, and the six others must not raise a Verdict by hand, so
    both entry points exist and share one evaluator.

    Returns the first limited leg's Verdict, or the first leg's when nothing is
    limited — the latter carries ``limit``/``remaining`` for response headers.
    """
    _, _, verdict = await _evaluate(action, identity, limiter=limiter)
    return verdict
