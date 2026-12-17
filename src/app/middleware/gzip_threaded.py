"""GZip compression OFF the event loop (F-4).

WHY
    Starlette 1.10.0's ``GZipResponder`` offloads compression to AnyIO's
    worker threads only above ``thread_minimum_size`` (128 KiB) and uses
    AnyIO's thread pool. Keeping all GZip deflate work on a dedicated
    small ``ThreadPoolExecutor`` (``gzip_*``) isolates compression from
    both the event loop and the default executor used by JWT operations.

    Unlike ``re`` (which holds the GIL across a match), **zlib releases the
    GIL**, so moving compression to a dedicated worker pool is a genuine
    event-loop win.

WHAT
    ``ThreadedGZipResponder`` subclasses Starlette 1.10.0's ``GZipResponder``
    and overrides only ``apply_compression`` to run ``self._compress_body``
    on ``_GZIP_EXECUTOR``. All ASGI response framing (headers, ``Vary``,
    ``minimum_size``, ``exclude_content_types``, streaming, trailers,
    pathsend) is inherited directly from upstream ``IdentityResponder`` /
    ``GZipResponder``, so wire output is byte-identical.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from typing import Final

from starlette.datastructures import Headers
from starlette.middleware.gzip import GZipMiddleware, GZipResponder, IdentityResponder
from starlette.types import ASGIApp, Receive, Scope, Send

#: Bounded, and separate from the default executor.
_GZIP_EXECUTOR: Final[ThreadPoolExecutor] = ThreadPoolExecutor(
    max_workers=4,
    thread_name_prefix="gzip",
)


class ThreadedGZipResponder(GZipResponder):
    """``GZipResponder`` with all deflate work run on the dedicated pool."""

    async def apply_compression(self, body: bytes, *, more_body: bool) -> bytes:
        return await asyncio.get_running_loop().run_in_executor(
            _GZIP_EXECUTOR,
            self._compress_body,
            body,
            more_body,
        )


class ThreadedGZipMiddleware(GZipMiddleware):
    """``GZipMiddleware`` that uses ``ThreadedGZipResponder``."""

    responder_class: type[ThreadedGZipResponder] = ThreadedGZipResponder

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        responder: ASGIApp
        if "gzip" in headers.get("Accept-Encoding", ""):
            responder = self.responder_class(
                self.app,
                self.minimum_size,
                compresslevel=self.compresslevel,
                thread_minimum_size=self.thread_minimum_size,
                exclude_content_types=self.exclude_content_types,
            )
        else:
            responder = IdentityResponder(
                self.app,
                self.minimum_size,
                exclude_content_types=self.exclude_content_types,
            )
        await responder(scope, receive, send)
