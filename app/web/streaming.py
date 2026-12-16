"""Streaming bodies use their own bounded workers, never sync-route capacity.

Each synchronous producer is driven and finalized by one admitted worker thread.
The module also holds the other reviewed worker offload: the security middleware's audit
append in the split roles (`run_audit`, S3c, ADR 0097), on its own small limiter.
Session exits never run on the event loop. Cleanup signals that existing worker;
it does not acquire capacity. An in-flight next() finishes before cleanup/release.
Documented in: docs/architecture/configuration.md
"""

import asyncio
import math
from collections.abc import AsyncIterable
from contextlib import asynccontextmanager
from contextvars import ContextVar, copy_context
from functools import partial
from queue import Queue

import anyio
from anyio.lowlevel import RunVar
from starlette.responses import JSONResponse
from starlette.responses import StreamingResponse as _StreamingResponse

from app import config

_limiter = RunVar("loc_stream_limiter")
_audit_limiter = RunVar("loc_audit_limiter")
#: Threads for the middleware audit append in the split roles. They never take tokens from
#: the shared sync-route pool, and route handlers never wait behind an audit append. The
#: appends waiting at the same moment are written as ONE group (ADR 0100, bookkeeping lane
#: since ADR 0104), so this caps a process's group size: a request whose row has no thread
#: waits for one, and each save's response waits for its row. 4 capped the save ladder at
#: about 93 req/s on the PC; 32 measured 146 req/s, p95 1.0 s (ADR 0104). The threads hold no
#: database connection while they wait for their group, and are not in memory_estimate_mb.
AUDIT_WORKERS = 32
_end = object()
_lease = ContextVar("loc_stream_lease", default=None)
CAPACITY_MESSAGE = "Stream capacity is busy. Retry shortly; existing work continues."


def retry_after():
    return max(1, math.ceil(config.STREAM_WAIT_S))


def stream_limiter():
    try:
        return _limiter.get()
    except LookupError:
        limiter = anyio.CapacityLimiter(config.STREAM_WORKERS)
        _limiter.set(limiter)
        return limiter


_observer_limiter = RunVar("loc_stream_observer_limiter")


def observer_limiter():
    """#1078: run observers (SSE tabs that may sit silent for minutes) hold at most half of
    the stream tokens, so uploads, engine calls, SAML sign-in and the body-cap check
    (offload_parse) always keep the other half, whoever opens how many streams."""
    try:
        return _observer_limiter.get()
    except LookupError:
        limiter = anyio.CapacityLimiter(max(1, config.STREAM_WORKERS // 2))
        _observer_limiter.set(limiter)
        return limiter


#: #1243 #1247 #1249 #1321 #1334: long stream holders (every StreamingResponse, wait=true
#: launches, A/B runs, synchronous job runs) one principal may hold at once. One org's
#: share is a quarter of the long half when multi-org is on (see long_caps).
LONG_PER_PRINCIPAL = 4
_long_counts = RunVar("loc_stream_long_counts")


def long_caps() -> tuple[int, int]:
    """(per principal, per org) caps on long holders in this process. #1496: under
    multi-org one member holds at most half of the org's share, so a single member (a
    viewer with four run streams, say) never gives every other member of the org a 429."""
    from app.kernel import access

    half = max(1, config.STREAM_WORKERS // 2)
    per_org = max(2, half // 4)
    per_principal = max(1, min(LONG_PER_PRINCIPAL, half // 2))
    if access.multi_org_active():
        per_principal = max(1, min(per_principal, per_org // 2))
    return per_principal, per_org


def _counts() -> dict:
    try:
        return _long_counts.get()
    except LookupError:
        counts: dict = {}
        _long_counts.set(counts)
        return counts


def _principal_parts(scope) -> tuple[str, object, object]:
    """(holder, org, uid): `uid` is set when the org is still to be read from the session
    user (a DB read, so never on the event loop: see principal_for)."""
    state = scope.get("state") or {}
    ident = state.get("resolved_api_identity") if isinstance(state, dict) else None
    if isinstance(ident, dict):
        uid = getattr(ident.get("user"), "id", None)
        holder = f"user:{uid}" if uid is not None else f"api:{ident.get('actor') or ''}"
        return holder, ident.get("org_id"), None
    session = scope.get("session")
    uid = session.get("uid") if isinstance(session, dict) else None
    if uid:
        return f"user:{uid}", None, uid
    from starlette.requests import Request

    from app.kernel import security

    try:
        ip = security.client_ip(Request(scope))
    except Exception:
        ip = "?"
    return f"ip:{ip}", None, None


def principal_of(scope) -> tuple[str, object]:
    """(holder, org) for a request scope, without a body read: the API identity the route
    already resolved, else the signed-in session user, else the client address. The org is
    None unless multi-org is on (one org, no per-org share). Blocking (a session user's org
    is a DB read): async code uses principal_for."""
    holder, org, uid = _principal_parts(scope)
    return holder, (_session_org(uid) if uid is not None else org)


async def principal_for(scope) -> tuple[str, object]:
    """principal_of for async code (#1497): a session user's org is read on a bookkeeping
    worker thread, never on the event loop, so a busy DB pool cannot stall the process."""
    holder, org, uid = _principal_parts(scope)
    if uid is None:
        return holder, org
    from app.kernel import access

    if not access.multi_org_active():
        return holder, None
    return holder, await run_bookkeeping(_session_org, uid)


def _session_org(uid):
    from app.kernel import access

    if not access.multi_org_active():
        return None
    from sqlmodel import Session

    from app.db import engine
    from app.models import User

    with Session(engine) as s:
        user = s.get(User, uid)
        return getattr(user, "org_id", None)


_bookkeeping_limiter = RunVar("loc_stream_bookkeeping_limiter")
#: Threads for the streaming layer's own short DB reads and writes (a session user's org,
#: settling a refused stream's reservation): never a stream token, never the loop.
BOOKKEEPING_WORKERS = 4


async def run_bookkeeping(func, *args, **kwargs):
    """Run a short blocking DB step of the streaming layer on its own small limiter."""
    try:
        limiter = _bookkeeping_limiter.get()
    except LookupError:
        limiter = anyio.CapacityLimiter(BOOKKEEPING_WORKERS)
        _bookkeeping_limiter.set(limiter)
    return await anyio.to_thread.run_sync(partial(func, *args, **kwargs), limiter=limiter)


class long_hold:
    """Admission for a long stream holder (#1243 #1247 #1249 #1321 #1334 #1335).

    `async with long_hold(holder, org) as refused:` takes one of the holder's places (at
    most long_caps()[0]), one of its org's places under multi-org, and a token of the
    long half (observer_limiter), so uploads, engine calls, sign-in and body parsing
    always keep the other half of the stream pool whoever opens how many streams or
    waits. `refused` is None when admitted, else "too_many_streams" (this holder or org
    is at its cap: answer 429) or "stream_capacity" (the long half is full: 503).
    Everything is given back on exit, including a client disconnect."""

    def __init__(self, holder: str, org=None):
        self.holder = holder
        from app.kernel import access

        self.org = f"org:{org}" if org is not None and access.multi_org_active() else None
        self._keys: list[str] = []
        self._token = None

    async def __aenter__(self):
        counts = _counts()
        per_principal, per_org = long_caps()
        if counts.get(self.holder, 0) >= per_principal or (
            self.org is not None and counts.get(self.org, 0) >= per_org
        ):
            return "too_many_streams"
        for key in (self.holder, self.org):
            if key is not None:
                counts[key] = counts.get(key, 0) + 1
                self._keys.append(key)
        token = object()
        with anyio.move_on_after(config.STREAM_WAIT_S):
            await observer_limiter().acquire_on_behalf_of(token)
            self._token = token
        if self._token is None:
            self._give_back()
            return "stream_capacity"
        return None

    def _give_back(self):
        counts = _counts()
        for key in self._keys:
            left = counts.get(key, 0) - 1
            if left > 0:
                counts[key] = left
            else:
                counts.pop(key, None)
        self._keys = []

    async def __aexit__(self, *args):
        if self._token is not None:
            observer_limiter().release_on_behalf_of(self._token)
            self._token = None
        self._give_back()


TOO_MANY_STREAMS_MESSAGE = (
    "Too many long-running requests or streams open for this account. "
    "Wait for one to finish, then retry."
)


def too_many_response() -> JSONResponse:
    """The 429 for a holder or org at its long-hold cap."""
    return JSONResponse(
        {
            "ok": False,
            "code": "too_many_streams",
            "reason": "too_many_streams",
            "error": TOO_MANY_STREAMS_MESSAGE,
            "retry_after": 30,
        },
        status_code=429,
        headers={"Retry-After": "30"},
    )


async def run_audit(func, *args, **kwargs):
    """Run the middleware audit append `func` on a worker thread of its own limiter (S3c, ADR
    0097): a web process that waits its turn for the cross-process audit lock no longer
    blocks its event loop. Context variables travel with the call (anyio copies the context);
    the result and any exception come back unchanged."""
    try:
        limiter = _audit_limiter.get()
    except LookupError:
        limiter = anyio.CapacityLimiter(AUDIT_WORKERS)
        _audit_limiter.set(limiter)
    return await anyio.to_thread.run_sync(partial(func, *args, **kwargs), limiter=limiter)


class _Lease:
    def __init__(self, limiter):
        self.limiter = limiter
        self.held = False

    def release(self):
        if self.held:
            self.held = False
            self.limiter.release_on_behalf_of(self)

    async def __aenter__(self):
        # anyio's worker uses the reservation already owned by this request.
        # Validate ownership instead of allocating/charging a second limiter.
        if not self.held:
            raise RuntimeError(CAPACITY_MESSAGE)

    async def __aexit__(self, *args):
        pass  # stream_slot owns release, after the non-abandonable worker returns.


@asynccontextmanager
async def stream_slot():
    """Bound admission only; an admitted thread retains its token until it returns."""
    lease = _Lease(stream_limiter())
    with anyio.move_on_after(config.STREAM_WAIT_S):
        await lease.limiter.acquire_on_behalf_of(lease)
        lease.held = True
    marker = _lease.set(lease if lease.held else None)
    try:
        yield lease.held
    finally:
        lease.release()
        _lease.reset(marker)


@asynccontextmanager
async def long_slot(scope):
    """A long holder's place (long_hold for the request's principal) plus a stream token for
    run_sync, for routes that drive run_sync themselves (#1485). Yields None when admitted,
    else the refusal: "too_many_streams" (429) or "stream_capacity" (503)."""
    async with long_hold(*await principal_for(scope)) as refused:
        if refused is not None:
            yield refused
            return
        async with stream_slot() as admitted:
            yield None if admitted else "stream_capacity"


async def run_sync(func, *args, **kwargs):
    """Run blocking work using an already admitted stream token, never the default."""
    lease = _lease.get()
    if lease is None or not lease.held:
        async with stream_slot() as admitted:
            if not admitted:
                raise RuntimeError(CAPACITY_MESSAGE)
            return await run_sync(func, *args, **kwargs)
    return await anyio.to_thread.run_sync(partial(func, *args, **kwargs), limiter=lease)


def _next(iterator):
    return next(iterator, _end)


async def _iterate(content):
    iterator = iter(content)
    # At most one requested next() and one stop signal; no chunk buffering.
    commands = Queue(maxsize=2)
    loop = asyncio.get_running_loop()

    def produce():
        try:
            while (command := commands.get()) is not None:
                context, result = command
                try:
                    item = context.run(_next, iterator)
                except BaseException as exc:
                    loop.call_soon_threadsafe(result.set_exception, exc)
                    return
                loop.call_soon_threadsafe(result.set_result, item)
                if item is _end:
                    return
        finally:
            close = getattr(iterator, "close", None)
            if close is not None:
                close()

    worker = asyncio.create_task(run_sync(produce))
    try:
        while True:
            result = loop.create_future()
            commands.put_nowait((copy_context(), result))
            # No producer is abandoned mid-next, including on disconnect.
            with anyio.CancelScope(shield=True):
                done, _ = await asyncio.wait((result, worker), return_when=asyncio.FIRST_COMPLETED)
                if result not in done:
                    await worker  # propagate admission/worker failure
                item = await result
            if item is _end:
                break
            # #1335: an unshielded checkpoint between items, so a disconnect cancel lands
            # here even when send() returns at once for a client that left (uvicorn does
            # not suspend then). The stream stops within one item or keep-alive.
            await anyio.lowlevel.checkpoint()
            yield item
    finally:
        commands.put_nowait(None)
        with anyio.CancelScope(shield=True):
            await worker


class _Tracked:
    """A sync body that records whether its first item was asked for (#1410): a generator
    closed before it started skips its own finally, so the caller's on_unstarted does the
    clean-up its finally would have done."""

    def __init__(self, content):
        self._it = iter(content)
        self._content = content
        self.started = False

    def __iter__(self):
        return self

    def __next__(self):
        self.started = True
        return next(self._it)

    def close(self):
        close = getattr(self._content, "close", None)
        if close is not None:
            close()


class StreamingResponse(_StreamingResponse):
    def __init__(
        self,
        content,
        *args,
        observer: bool = False,
        principal=None,
        on_unstarted=None,
        **kwargs,
    ):
        # `observer` is kept for callers; every stream is a long holder now (#1249).
        # #1410: `on_unstarted` (blocking, run on a bookkeeping thread) runs once when the
        # body never started: refused admission (429/503) or a client gone before it.
        self._on_unstarted = on_unstarted
        if on_unstarted is not None and not isinstance(content, AsyncIterable):
            content = _Tracked(content)
        self._content = content
        self._observer = observer
        self._principal = principal  # (holder, org); else read from the scope
        super().__init__(
            content if isinstance(content, AsyncIterable) else _iterate(content), *args, **kwargs
        )

    async def __call__(self, scope, receive, send):
        try:
            await self._held_call(scope, receive, send)
        finally:
            if self._on_unstarted is not None and not getattr(self._content, "started", True):
                with anyio.CancelScope(shield=True):
                    await self._settle_unstarted()

    async def _settle_unstarted(self):
        callback, self._on_unstarted = self._on_unstarted, None
        close = getattr(self._content, "close", None)
        if close is not None:
            close()
        await run_bookkeeping(callback)

    async def _held_call(self, scope, receive, send):
        # #1249 #1247 #1334: every stream (TM export, translate-stream, run streams, ...)
        # is a long holder: per-principal and per-org caps, and only the long half of the
        # stream pool, so a stalled or slow client never starves uploads or sign-in.
        holder, org = self._principal or await principal_for(scope)
        async with long_hold(holder, org) as refused:
            if refused == "too_many_streams":
                return await self._refuse(scope, receive, send, too_many_response())
            if refused is not None:
                return await self._refuse(scope, receive, send)
            await self._admitted_call(scope, receive, send)

    async def _admitted_call(self, scope, receive, send):
        async with stream_slot() as admitted:
            if not admitted:
                return await self._refuse(scope, receive, send)
            await super().__call__(scope, receive, send)

    async def _refuse(self, scope, receive, send, response=None):
        response = response or JSONResponse(
            {
                "ok": False,
                "code": "stream_capacity",
                "reason": "stream_capacity",
                "error": CAPACITY_MESSAGE,
                "retry_after": retry_after(),
            },
            status_code=503,
            headers={"Retry-After": str(retry_after())},
        )
        await response(scope, receive, send)
        close = getattr(self._content, "aclose", None)
        if close is not None:
            await close()
        else:
            close = getattr(self._content, "close", None)
            if close is not None:
                close()

    async def stream_response(self, send):
        try:
            await super().stream_response(send)
        finally:
            close = getattr(self.body_iterator, "aclose", None)
            if close is not None:
                with anyio.CancelScope(shield=True):
                    await close()
