"""The L1 cache seam: one key grammar and one pub/sub discipline per cache.

Five process-local ``TTLCache``s must stay in step across workers: tenant
resolution, the ban negative cache, tier rate-limit policies, the RBAC
bitmask, and user auth-info. Each had hand-rolled the same glue and invented
its own channel payload grammar. This module owns the three things that kept
being re-derived:

* **the broadcast token** — ``"*"`` (and ``""`` for two owners) means "drop
  everything".
* **drop-local-then-publish ordering** — pub/sub does not echo to the
  publisher, so publishing first keeps serving the entry just invalidated.
* **the companion-lockstep rule** — a cache derived from another must never
  outlive it, which passing every layer in ``caches`` makes structural.

It wraps the existing ``TTLCache`` objects rather than replacing them: reads
stay direct, so there is no hot-path indirection and no read behaviour change.
Per ADR-0004 the L1s and channels stay by decision — this consolidates the
glue, not the policy (TTLs, ``maxsize``, consistency trade-off untouched).

The module also owns the **registry**: every seam self-registers as it is
constructed, so the lifespan starts and stops all listeners in one call.
Without it, an L1 that wires a channel but is never started publishes into the
void and every other process serves stale suspension/revocation state until
TTL expiry.
"""

from __future__ import annotations

import asyncio
from collections.abc import Hashable, Sequence
from dataclasses import dataclass
from typing import Any, Final, Protocol, cast

from cachetools import TTLCache

from src.app.core.cache.invalidation_channel import InvalidationChannel
from src.app.core.logger import get_logger

logger = get_logger(__name__)

#: The wire token meaning "drop every entry".
BROADCAST_TOKEN: Final = "*"


class _Sentinel:
    """A distinct, non-string marker, so it can never collide with a real key."""

    __slots__ = ("_name",)

    def __init__(self, name: str) -> None:
        self._name = name

    def __repr__(self) -> str:
        return f"<{self._name}>"


#: ``KeyCodec.parse`` result meaning "this payload applies to everything".
BROADCAST: Final = _Sentinel("BROADCAST")
#: ``KeyCodec.parse`` result meaning "this payload is not ours; leave the cache alone".
IGNORE: Final = _Sentinel("IGNORE")


class KeyCodec(Protocol):
    """How one L1 maps between its cache keys and its channel payloads.

    ``empty_is_broadcast`` is the one grammar detail that is genuinely not
    shared: an empty payload means "drop everything" for the bitmask and
    auth-info caches, but for tenant/ban/rate-limit it is just another payload
    that parses to a harmless key or to ``IGNORE``. It is declared explicitly
    rather than inferred, because getting it wrong silently widens or narrows
    what a stray empty message flushes.

    Declared as a read-only property so the frozen dataclass codecs below
    satisfy it.
    """

    @property
    def empty_is_broadcast(self) -> bool: ...

    def encode(self, key: Hashable) -> str:
        """Cache key -> wire payload."""
        ...

    def parse(self, payload: str) -> Hashable | _Sentinel:
        """Wire payload -> cache key, ``IGNORE``, or ``BROADCAST``.

        The broadcast token has already been handled by :meth:`L1Cache.handle`,
        so an implementation only has to cope with a genuine key payload.
        """
        ...


@dataclass(frozen=True)
class RawKeyCodec:
    """The wire payload *is* the cache key — tenant slugs, auth-info keys."""

    empty_is_broadcast: bool = False

    def encode(self, key: Hashable) -> str:
        return str(key)

    def parse(self, payload: str) -> Hashable:
        return payload


@dataclass(frozen=True)
class PrefixedKeyCodec:
    """The wire payload omits a prefix the cache key carries.

    The ban cache is keyed ``ban:{ip}`` but its channel carries the bare IP, so
    the transform has to live somewhere; it lives here, in one place, instead of
    being re-derived at each publish site.
    """

    prefix: str
    empty_is_broadcast: bool = False

    def encode(self, key: Hashable) -> str:
        text = str(key)
        return text[len(self.prefix) :] if text.startswith(self.prefix) else text

    def parse(self, payload: str) -> Hashable:
        return f"{self.prefix}{payload}"


@dataclass(frozen=True)
class IntKeyCodec:
    """Numeric keys, with a **fail-open** guard on malformed payloads.

    A malformed tier id must not flush the fleet's policy cache, so it is
    ignored rather than broadcast. This is a deliberate choice preserved from
    the hand-rolled handler — see :class:`PairKeyCodec` for the opposite policy.
    """

    empty_is_broadcast: bool = False

    def encode(self, key: Hashable) -> str:
        return str(cast("int", key))

    def parse(self, payload: str) -> Hashable | _Sentinel:
        # isdigit() alone admits non-ASCII digits (e.g. '²', '٣') that int()
        # then rejects with ValueError — the fail-open guard must not raise.
        return int(payload) if payload.isascii() and payload.isdigit() else IGNORE


@dataclass(frozen=True)
class PairKeyCodec:
    """``"{first}:{second}"`` keys, with a **fail-safe** guard on malformed payloads.

    The opposite policy to :class:`IntKeyCodec`, and equally deliberate: an
    unparseable bitmask payload must not leave a revoked permission cached, so
    it clears everything.

    A payload without the separator (e.g. ``"5"``) is malformed and
    broadcasts — ``partition`` never fails, so separator presence is checked
    explicitly rather than relying on ``ValueError`` alone.
    """

    separator: str = ":"
    empty_is_broadcast: bool = False

    def encode(self, key: Hashable) -> str:
        first, second = cast("tuple[object, object]", key)
        return f"{first}{self.separator}{second}"

    def parse(self, payload: str) -> Hashable | _Sentinel:
        if self.separator not in payload:
            return BROADCAST
        first, _, second = payload.partition(self.separator)
        try:
            return (int(first), second)
        except ValueError:
            return BROADCAST


class L1Cache:
    """One key-space: N parallel caches dropped in lockstep, plus its channel.

    ``caches`` is a sequence because two owners keep a companion cache that must
    never outlive its source — the tenant parsed-object memo and the compiled
    rate-limit path map. Passing both makes that invariant structural; the
    original code carried it in a comment and a code review.
    """

    def __init__(
        self,
        *,
        name: str,
        channel: str,
        codec: KeyCodec,
        caches: Sequence[TTLCache[Any, Any]],
        logger_name: str | None = None,
    ) -> None:
        if not caches:
            raise ValueError(f"L1Cache {name!r} requires at least one cache")
        self.name = name
        self._codec = codec
        self._caches = tuple(caches)
        self._channel = InvalidationChannel(
            channel=channel,
            on_message=self.handle,
            logger_name=logger_name or name,
        )
        register_l1_channel(name, self._channel)

    def drop(self, key: Hashable) -> None:
        """Drop one key from every layer of this key-space."""
        for cache in self._caches:
            cache.pop(key, None)

    def clear(self) -> None:
        """Drop every key from every layer of this key-space."""
        for cache in self._caches:
            cache.clear()

    def handle(self, payload: str) -> None:
        """Apply one wire payload. Bound as the channel's ``on_message``."""
        if payload == BROADCAST_TOKEN or (self._codec.empty_is_broadcast and not payload):
            self.clear()
            return
        key = self._codec.parse(payload)
        if key is BROADCAST:
            self.clear()
        elif key is not IGNORE:
            self.drop(key)

    async def invalidate(self, key: Hashable | None = None) -> None:
        """Drop locally, **then** publish — in that order.

        Pub/sub does not echo to the publisher, so publishing first would leave
        this process serving the very entry it just invalidated. ``None`` means
        "everything", locally and on the wire.

        The local drop goes through the codec round-trip
        (``parse(encode(key))``) so a caller-held key outside the wire domain
        (e.g. a bare IP for the prefixed ban cache) drops the same entry the
        remotes drop — local and remote always agree.
        """
        if key is None:
            self.clear()
        else:
            normalized = self._codec.parse(self._codec.encode(key))
            if normalized is BROADCAST:
                self.clear()
            elif normalized is not IGNORE:
                self.drop(normalized)
        await self.publish(None if key is None else self._codec.encode(key))

    async def publish(self, payload: str | None = None) -> None:
        """Fan a raw wire payload out to the other workers."""
        await self._channel.publish(payload)

    async def invalidate_many(self, keys: Sequence[Hashable | None]) -> None:
        """Batched :meth:`invalidate`: drop every key locally, then publish.

        Delegating to :meth:`drop_locally` exactly once matters: it consumes
        ``keys`` a single time, so a one-shot iterator still reaches the
        publish. The wire side is one pipeline round trip in submission
        order, so subscribers see the same sequence a serial fan-out sent.
        """
        await self.publish_many(self.drop_locally(keys))

    def drop_locally(self, keys: Sequence[Hashable | None]) -> list[str]:
        """Drop every key locally and return the payloads a publish would carry.

        The local half of :meth:`invalidate_many`, separated so a caller
        whose own write must land BEFORE the peers are told can do that:
        drop locally, write, then publish with :meth:`publish_many`.
        Nothing is published here. Codec round-trip and ``None`` semantics
        are the same as in :meth:`invalidate`.
        """
        payloads: list[str] = []
        for key in keys:
            if key is None:
                self.clear()
                payloads.append(BROADCAST_TOKEN)
                continue
            encoded = self._codec.encode(key)
            normalized = self._codec.parse(encoded)
            if normalized is BROADCAST:
                self.clear()
            elif normalized is not IGNORE:
                self.drop(normalized)
            payloads.append(encoded)
        return payloads

    async def publish_many(self, payloads: Sequence[str]) -> None:
        """Fan a batch of raw wire payloads out to the other workers.

        One round trip for the whole batch; the order the payloads are given
        in is the order the subscribers receive them.
        """
        await self._channel.publish_many(payloads)

    @property
    def channel(self) -> InvalidationChannel:
        """The underlying pub/sub channel.

        Exposed so owner modules can keep their historical re-exports alive
        while importers migrate (``middleware/tenant.py`` re-exports tenancy's
        channel name). New code should call :meth:`invalidate` instead.
        """
        return self._channel

    def start(self) -> bool:
        """Start the background subscriber (idempotent). Returns True if newly started."""
        return self._channel.start()

    async def stop(self) -> None:
        """Stop the background subscriber (idempotent, awaitable)."""
        await self._channel.stop()


# name -> channel. Registration happens at owner-module import time, so this dict
# is populated before the lifespan phase runs.
_CHANNELS: dict[str, InvalidationChannel] = {}


def register_l1_channel(name: str, channel: InvalidationChannel) -> InvalidationChannel:
    """Register an L1 invalidation channel under a stable name.

    Called by :meth:`L1Cache.__init__`; not intended to be called directly.
    Idempotent per name — re-registration with a different channel object (e.g.
    a module re-import under a test runner) logs loudly and replaces.
    """
    existing = _CHANNELS.get(name)
    if existing is not None and existing is not channel:
        logger.warning("l1_channel_reregistered", name=name)
    _CHANNELS[name] = channel
    return channel


def registered_l1_channels() -> tuple[str, ...]:
    """Names of all registered channels (for tests/observability)."""
    return tuple(_CHANNELS)


def start_all_l1_listeners() -> int:
    """Start every registered L1 listener. Returns the count started.

    Callers must first import every L1-owning module (see
    :func:`import_l1_core_owner_modules`) so registration has happened.
    """
    started = 0
    for name, channel in _CHANNELS.items():
        try:
            if channel.start():
                started += 1
        except Exception as e:  # noqa: BLE001 - one bad listener must not block the rest
            logger.error("l1_listener_start_failed", name=name, error=str(e))
    logger.info("l1_listeners_started", count=started, channels=list(_CHANNELS))
    return started


async def stop_all_l1_listeners(per_channel_timeout: float = 2.5) -> int:
    """Stop every registered L1 listener concurrently with per-channel timeout isolation."""
    if not _CHANNELS:
        logger.info("l1_listeners_stopped", count=0)
        return 0

    async def _stop_one(name: str, channel: InvalidationChannel) -> bool:
        try:
            await asyncio.wait_for(channel.stop(), timeout=per_channel_timeout)
            return True
        except TimeoutError:
            logger.warning("l1_listener_stop_timed_out", name=name, timeout=per_channel_timeout)
            return False
        except Exception as e:  # noqa: BLE001 - teardown must not mask shutdown
            logger.error("l1_listener_stop_failed", name=name, error=str(e))
            return False

    results = await asyncio.gather(*(_stop_one(name, channel) for name, channel in _CHANNELS.items()))
    stopped = sum(1 for ok in results if ok)
    logger.info("l1_listeners_stopped", count=stopped)
    return stopped


def import_l1_core_owner_modules() -> None:
    """Import the *core* L1-owning modules so their seams self-register.

    Core owns the L1 mechanism and seven of the eight owners. The eighth
    (``users.cache``) is a feature module, so naming it here would be a
    ``core -> feature`` edge; the full enumeration is composed at
    ``composition.import_l1_owner_modules``, which calls this and adds that
    owner. Adding an L1 therefore means declaring its seam in the owner module
    and adding one import at the composition root; the contract test asserts
    the expected channel set, so a missed step is caught.

    The list stays explicit on purpose: Python has no reliable auto-discovery
    for "every module that declares an L1", and scanning would reintroduce the
    silent publish-into-the-void failure the registry exists to prevent.
    """
    from src.app.core.guard import ip_rules as _ip_rules
    from src.app.core.rbac import dependencies as _rbac_deps
    from src.app.core.resilience import registry as _cb_registry
    from src.app.core.security import auto_ban as _auto_ban
    from src.app.core.security import multi_org_auth_cache as _multi_org_auth_cache
    from src.app.core.security import rate_limit_cache as _rate_limit_cache
    from src.app.core.security import runtime_config as _runtime_config
    from src.app.core.tenancy import cache as _tenancy_cache

    _ = (
        _ip_rules,
        _rbac_deps,
        _cb_registry,
        _auto_ban,
        _multi_org_auth_cache,
        _rate_limit_cache,
        _runtime_config,
        _tenancy_cache,
    )


__all__ = [
    "BROADCAST",
    "BROADCAST_TOKEN",
    "IGNORE",
    "IntKeyCodec",
    "KeyCodec",
    "L1Cache",
    "PairKeyCodec",
    "PrefixedKeyCodec",
    "RawKeyCodec",
    "import_l1_core_owner_modules",
    "register_l1_channel",
    "registered_l1_channels",
    "start_all_l1_listeners",
    "stop_all_l1_listeners",
]
