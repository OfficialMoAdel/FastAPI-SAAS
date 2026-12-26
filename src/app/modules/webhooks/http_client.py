"""Shared HTTP client for webhook delivery.

This module provides a singleton httpx.AsyncClient with connection pooling
for efficient webhook delivery. The client is reused across all webhook
deliveries to avoid connection overhead.

Performance Benefits:
- Connection pooling eliminates per-request connection overhead
- Keep-alive connections reduce latency for repeated deliveries
- Centralized timeout and retry configuration
"""

import asyncio
from contextvars import ContextVar
from typing import Any

import httpcore
import httpx

from src.app.core.logger import get_logger

logger = get_logger(__name__)

# P0-C1 (1.1): Per-task (original_host, pinned_ip) override consulted by
# _PinnedIPNetworkBackend.connect_tcp so we connect directly to the SSRF-validated
# IP WITHOUT mutating request.url.host (preserving per-hostname connection pool
# origins, Host header, and TLS SNI / certificate verification).
_PINNED_HOST_IP: ContextVar[tuple[str, str] | None] = ContextVar("webhook_pinned_host_ip", default=None)

# Singleton client instance
_webhook_http_client: httpx.AsyncClient | None = None

# Webhook-specific timeout configuration
# Longer timeout for webhook delivery (external endpoints may be slow)
# INFO-W-config FIX: values come from settings.webhooks (were hardcoded).
# Built lazily from live settings (not frozen at import time) so settings
# overrides applied after import are honoured when the client is created.
def _webhook_timeout() -> httpx.Timeout:
    from src.app.core.config import settings as _webhook_settings

    return httpx.Timeout(
        timeout=float(_webhook_settings.webhooks.WEBHOOK_HTTP_TIMEOUT_SECONDS),
        connect=float(_webhook_settings.webhooks.WEBHOOK_HTTP_CONNECT_TIMEOUT_SECONDS),
    )

# Connection pool limits for webhook delivery
WEBHOOK_LIMITS = httpx.Limits(
    max_connections=50,  # Max concurrent connections
    max_keepalive_connections=20,  # Keep-alive pool size
    keepalive_expiry=30.0,  # 30s keep-alive expiry
)


class _PinnedIPNetworkBackend(httpcore.AsyncNetworkBackend):
    """Network backend wrapper that routes TCP connections to a per-request pinned IP.

    P0-C1 (1.1): ``httpcore.AsyncConnectionPool`` keys pooled TLS connections
    strictly on ``request.url.origin == (scheme, host, port)`` and ignores
    ``sni_hostname``. Rewriting ``request.url.host`` to ``resolved_ip`` caused
    distinct webhook domains sharing an edge IP (Cloudflare, CloudFront/ALB,
    Vercel, Fastly, shared Nginx) to collide on the same TLS socket, triggering
    permanent ``421 Misdirected Request`` failures or bypassing TLS cert checks.

    By intercepting ``connect_tcp`` at the network backend layer instead, the
    pool origin, ``Host`` header, TLS SNI, and certificate validation all remain
    bound to the real hostname while TCP dials the pre-validated IP directly
    with zero second DNS resolution (preserving DNS-rebinding SSRF protection).
    """

    def __init__(self, wrapped: httpcore.AsyncNetworkBackend) -> None:
        self._wrapped = wrapped

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        target_host = host
        pinned = _PINNED_HOST_IP.get()
        if pinned is not None:
            expected_host, resolved_ip = pinned
            if expected_host.lower() == host.lower():
                target_host = resolved_ip
        return await self._wrapped.connect_tcp(
            host=target_host,
            port=port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        return await self._wrapped.connect_unix_socket(
            path=path,
            timeout=timeout,
            socket_options=socket_options,
        )

    async def sleep(self, seconds: float) -> None:
        await self._wrapped.sleep(seconds)


class SSRFPinningUnavailableError(RuntimeError):
    """Non-retryable fault raised when SSRF IP pinning is inactive on the transport (Wave 3 P3-10 / R1-30)."""


class SSRFSafePoolTransport(httpx.AsyncHTTPTransport):
    """Transport that pins TCP connections to a pre-resolved IP without aliasing TLS pools.

    Looks for ``resolved_ip`` in ``request.extensions``. If present, binds the
    pinned IP in a task-local ``ContextVar`` consumed by
    ``_PinnedIPNetworkBackend.connect_tcp`` while keeping ``request.url.host``
    (and therefore connection-pool origin, ``Host`` header, and TLS SNI /
    certificate verification) anchored to the original hostname.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        pool = getattr(self, "_pool", None)
        backend = getattr(pool, "_network_backend", None)
        if pool is not None and backend is not None and not isinstance(backend, _PinnedIPNetworkBackend):
            pool._network_backend = _PinnedIPNetworkBackend(backend)
        # P0-B (R0-28): Record whether IP pinning actually installed; never
        # silently fall back to unpinned OS DNS resolution on pinned requests.
        self._pinning_active = isinstance(getattr(pool, "_network_backend", None), _PinnedIPNetworkBackend)
        if not self._pinning_active:
            logger.error(
                "webhook_ssrf_ip_pinning_unavailable",
                pool_type=type(pool).__name__ if pool is not None else None,
                backend_type=type(backend).__name__ if backend is not None else None,
            )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        resolved_ip = request.extensions.get("resolved_ip") if request.extensions else None
        if resolved_ip:
            if not self._pinning_active:
                raise SSRFPinningUnavailableError(
                    "SSRF IP pinning backend is not active on webhook HTTP transport; refusing unpinned request"
                )
            original_host = request.url.host
            if "sni_hostname" not in request.extensions:
                request.extensions["sni_hostname"] = original_host
            token = _PINNED_HOST_IP.set((original_host, str(resolved_ip)))
            try:
                return await super().handle_async_request(request)
            finally:
                _PINNED_HOST_IP.reset(token)

        return await super().handle_async_request(request)


_client_lock: asyncio.Lock | None = None


async def get_webhook_http_client() -> httpx.AsyncClient:
    """Get or create the shared webhook HTTP client.

    Returns:
        Singleton httpx.AsyncClient configured for webhook delivery.
    """
    global _webhook_http_client, _client_lock

    if _client_lock is None:
        _client_lock = asyncio.Lock()

    if _webhook_http_client is None or _webhook_http_client.is_closed:
        async with _client_lock:
            if _webhook_http_client is None or _webhook_http_client.is_closed:
                transport = SSRFSafePoolTransport(
                    limits=WEBHOOK_LIMITS,
                    retries=0,
                )
                _webhook_http_client = httpx.AsyncClient(
                    transport=transport,
                    timeout=_webhook_timeout(),
                    follow_redirects=False,  # Don't follow redirects for security
                )
                logger.debug("Created shared webhook HTTP client")

    return _webhook_http_client


async def close_webhook_http_client() -> None:
    """Close the shared webhook HTTP client.

    Should be called during application shutdown.
    """
    global _webhook_http_client, _client_lock

    if _webhook_http_client is not None:
        if not _webhook_http_client.is_closed:
            await _webhook_http_client.aclose()
        _webhook_http_client = None
        logger.debug("Closed shared webhook HTTP client")
    # D9: the creation lock is bound to the loop that first used it. A
    # function-scoped test loop would otherwise raise "bound to a different
    # event loop" the next time the client is recreated. Production has one
    # loop per process, so dropping it here is free.
    _client_lock = None


async def reset_webhook_http_client() -> None:
    """Close and forget the cached client and its creation lock (test isolation).

    D9: both are bound to the first event loop that used them, so a
    function-scoped test run would hit "bound to a different event loop"
    when the client is recreated. The client must be closed here: dropping
    the only reference to an ``httpx.AsyncClient`` leaves its transport
    open until the loop or GC gets to it.
    """
    await close_webhook_http_client()
