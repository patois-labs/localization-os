"""Request body size limits (security review 2026-09, #287).

Nothing used to bound a request body. The CSRF check reads a form body before anyone is
signed in, and FastAPI parses a JSON body before the API key is checked, so one anonymous
256 MiB form POST to the sign-in page, or a 512 MiB JSON POST to /api with no key, could
take a 1 GB machine down. ``BodyLimitMiddleware`` refuses an oversized body with a clean
413 BEFORE any of it is read:

* a declared ``Content-Length`` over the cap is refused without reading a byte;
* a streamed (chunked) body is counted as it arrives and refused the moment it passes
  the cap. If the route already started answering, the connection is simply cut.

Two caps, both configurable (``app/config.py``):

* ``REQUEST_MAX_ANON_BODY_BYTES`` (1 MiB): every sign-in, webhook and SCIM path, and
  every other request that is not signed in (no valid session, no valid API key).
* ``REQUEST_MAX_BODY_BYTES`` (the upload cap sent base64 in JSON, plus room): a signed-in
  caller who may write, or any caller while sign-in is off, for a multipart upload to a
  route that takes a file (#1408: decided by the route, never by the Content-Type alone) or
  on one of the base64 import routes (``_JSON_UPLOAD_PATH``). A signed-in viewer keeps the
  anonymous cap (#1073). Routes keep their own, smaller caps.
* ``REQUEST_MAX_JSON_BODY_BYTES`` (4 MiB): that same caller's body on every other route
  (#1246). Such a body is read whole and parsed as JSON at about 24 times its size.
* ``TMX_IMPORT_MAX_BYTES`` (plus 1 MiB): a signed-in multipart POST to a TM import route
  only (S6, ADR 0094); the route streams the file to disk, never into memory.

Security run 4 (#1250): a body that arrives too slowly is refused with 408. uvicorn has no
body-read timeout and counts a request whose body is still arriving against
``--limit-concurrency``, so a client that opens a few hundred POSTs and sends one byte each
used to hold every slot and make the whole install answer 503. While a body is incomplete
each read must arrive within ``BODY_IDLE_SECONDS`` and the body as a whole must keep up an
average of ``BODY_MIN_RATE`` bytes a second after a ``BODY_GRACE_SECONDS`` start; and one
source may have at most ``PENDING_BODIES_PER_SOURCE`` incomplete bodies at a time (429
beyond that). Run 5 (#1409): a source is the address bucket the sign-in limiter uses (an
IPv6 /64, a mapped IPv4 as IPv4), and the whole process holds at most
``PENDING_BODIES_TOTAL`` incomplete bodies, half of uvicorn's ``--limit-concurrency 256``,
so a handful of addresses can never take every slot. Once the body is complete nothing is
timed, so a streamed answer that waits for the client to disconnect is unaffected.

Who is signed in is only worked out for a body larger than the anonymous cap, so a normal
request costs one header read. The middleware is mounted just inside the session
middleware (``scope["session"]`` is decoded) and outside the security middleware, the
page guard and every route. A failure to decide is treated as not signed in.

Documented in: docs/architecture/browser-surface.md
"""

from __future__ import annotations

import asyncio
import logging
import re
import time

from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse

from app import config
from app.web import route_path as routing

_logger = logging.getLogger("loc_tms.body_limit")

# Paths that are reached before (or instead of) signing in. Their bodies are small by
# contract, so they keep the anonymous cap even for a signed-in browser.
_PRE_AUTH_PREFIXES = ("/auth/", "/webhooks/", "/scim/")

# S6 (ADR 0094): the TM import routes take a TMX file far bigger than any other upload. A
# MULTIPART body to one of them (never a JSON one: that is read into memory) may be as large
# as TMX_IMPORT_MAX_BYTES plus room for the form fields; the route streams the file to disk.
_TMX_IMPORT_PATH = re.compile(r"^(/api)?/projects/[0-9]+/tm/import$")
_TMX_FORM_ROOM = 1024 * 1024

# #1246: the routes that take a whole file base64 in a JSON body. Only these (and multipart
# uploads anywhere) get the upload-sized cap; every other body is parsed whole and gets
# REQUEST_MAX_JSON_BODY_BYTES.
_JSON_UPLOAD_PATH = re.compile(
    r"^/api/("
    r"projects/[0-9]+/(tm/import|glossary/import|keys/import)"
    r"|glossaries/[0-9]+/import"
    r"|customers/[0-9]+/pairs/import"
    r"|keys/[0-9]+/images"
    r"|admin/srx/(upload|validate)"
    r"|segprofiles"
    r")$"
)


# #1408: the web routes that read a file part out of `request.form()` by hand (no File()
# parameter FastAPI could see). The API ones (tm/import, keys/{id}/images) are on
# _JSON_UPLOAD_PATH already.
_MANUAL_FILE_FORM_PATH = re.compile(r"^/vendors/[0-9]+/dispatches/[0-9]+/return$")

# #1408: (path regex) of every POST route whose endpoint takes a File()/UploadFile, built
# once from the assembled app on first use.
_file_routes: list | None = None


def _multipart(scope) -> bool:
    for key, value in scope.get("headers") or ():
        if key == b"content-type":
            return value.lower().startswith(b"multipart/form-data")
    return False


def _dependant_takes_file(dependant) -> bool:
    from fastapi import params

    if any(isinstance(p.field_info, params.File) for p in dependant.body_params):
        return True
    return any(_dependant_takes_file(d) for d in dependant.dependencies)


def _file_route_patterns(app) -> list:
    global _file_routes
    if _file_routes is None:
        from starlette.routing import compile_path

        found = []
        for route in getattr(getattr(app, "router", None), "routes", ()):
            # FastAPI >= 0.141 includes routers lazily (see api_cli._srp_flattened).
            if hasattr(route, "effective_route_contexts"):
                contexts = route.effective_route_contexts()
            else:
                contexts = [route]
            for ctx in contexts:
                original = getattr(ctx, "original_route", ctx)
                dependant = getattr(original, "dependant", None)
                methods = getattr(ctx, "methods", None) or getattr(original, "methods", None)
                if dependant is None or "POST" not in (methods or ()):
                    continue
                if _dependant_takes_file(dependant):
                    found.append(compile_path(ctx.path)[0])
        _file_routes = found
    return _file_routes


def _upload_route(scope, path: str) -> bool:
    """#1408: True when the route this request reaches actually reads a file upload: a
    File()/UploadFile parameter, a hand-read file form part, or a base64 import route. The
    caller's Content-Type alone never lifts the cap: a JSON reader parses a body sent as
    "multipart/form-data" all the same."""
    if scope.get("method") != "POST":
        return False
    if _JSON_UPLOAD_PATH.match(path) or _MANUAL_FILE_FORM_PATH.match(path):
        return True
    app = scope.get("app")
    if app is None:
        from app.main import app
    return any(rx.match(path) for rx in _file_route_patterns(app))


def _upload_cap(scope, path: str, cap: int) -> int:
    """#1246: `cap` for a base64 import route or a multipart upload to a route that takes a
    file (#1408), else the JSON cap."""
    if scope.get("method") == "POST" and _JSON_UPLOAD_PATH.match(path):
        return cap
    if _multipart(scope) and _upload_route(scope, path):
        return cap
    return min(cap, config.REQUEST_MAX_JSON_BODY_BYTES)


def _tmx_multipart(scope, path: str) -> bool:
    if scope.get("method") != "POST" or not _TMX_IMPORT_PATH.match(path):
        return False
    for key, value in scope.get("headers") or ():
        if key == b"content-type":
            return value.lower().startswith(b"multipart/form-data")
    return False


def _may_import_tm(scope, path: str) -> bool:
    """#911: the TMX-sized cap only for a caller who could import into this project: a
    writer who may see it. Anyone else keeps the ordinary signed-in cap, so a viewer or a
    non-member cannot make the server spool gigabytes before the route refuses them."""
    from sqlmodel import Session

    from app.db import engine
    from app.kernel import access, security
    from app.models import Project

    if not security.auth_required():
        return True
    request = Request(scope)
    if path.startswith("/api"):
        from app.web.deps import api_identity

        ident = api_identity(request) or {}
        user = ident.get("user") if ident.get("kind") == "user" else None
    else:
        user = security.session_user(request)
    if user is None or not security.can_write(user):
        return False
    m = re.search(r"/projects/([0-9]+)/", path)
    with Session(engine) as session:
        project = session.get(Project, int(m.group(1))) if m else None
        if project is None:
            return False
        if access.multi_org_active() and not access.same_org(user, project.org_id):
            return False
        cid = access.current_customer_id(user)
        if cid is not None and project.customer_id != cid:
            return False
        return bool(access.can_view_project(session, user, project))


class BodyTooLarge(Exception):
    """Raised from the wrapped receive channel when a streamed body passes the cap."""


class BodyTooSlow(Exception):
    """Raised from the wrapped receive channel when an incomplete body stalls (#1250)."""


#: #1250: the longest wait for the next piece of an incomplete body.
BODY_IDLE_SECONDS = 20.0
#: #1250: after this many seconds an incomplete body must average BODY_MIN_RATE bytes/s.
BODY_GRACE_SECONDS = 30.0
BODY_MIN_RATE = 8192
#: #1250 #1409: incomplete bodies one source (address bucket) may hold open at once, and
#: all sources together (per process, half of --limit-concurrency 256).
PENDING_BODIES_PER_SOURCE = 16
PENDING_BODIES_TOTAL = 128
PENDING_BODIES_ANONYMOUS = 64
_pending_by_source: dict[str, int] = {}
_pending_total = [0]
_pending_anonymous = [0]


def _too_slow_response(path: str):
    msg = "The request body arrived too slowly. Try again."
    headers = {"Connection": "close"}
    if path.startswith(("/api", "/webhooks/", "/scim/")):
        return JSONResponse({"ok": False, "error": msg}, status_code=408, headers=headers)
    return PlainTextResponse(msg, status_code=408, headers=headers)


def _busy_response(path: str):
    msg = "Too many uploads in progress. Try again shortly."
    headers = {"Connection": "close", "Retry-After": "5"}
    if path.startswith(("/api", "/webhooks/", "/scim/")):
        return JSONResponse({"ok": False, "error": msg}, status_code=429, headers=headers)
    return PlainTextResponse(msg, status_code=429, headers=headers)


def _has_body(scope) -> bool:
    for key, value in scope.get("headers") or ():
        if key == b"content-length":
            return value.strip() not in (b"", b"0")
        if key == b"transfer-encoding":
            return True
    return False


def _source(scope) -> str:
    """The client address the rest of the app uses (trusted-proxy aware), else the peer,
    bucketed as the sign-in limiter buckets it (#1409: an IPv6 /64 is one source)."""
    try:
        from app.kernel import security

        ip = security.client_ip(Request(scope))
    except Exception:
        ip = ""
    if not ip:
        client = scope.get("client") or ("", 0)
        ip = str(client[0] or "")
    from app.kernel import security

    return security._source_bucket(ip) or "-"


def _too_large_response(path: str, cap: int):
    advice = "Upload a smaller file or split the request."
    msg = f"The request is too large (limit {cap} bytes). {advice}"
    headers = {"Connection": "close"}
    if path.startswith("/scim/"):
        return JSONResponse(
            {
                "schemas": ["urn:ietf:params:scim:api:messages:2.0:Error"],
                "status": "413",
                "detail": msg,
            },
            status_code=413,
            headers=headers,
            media_type="application/scim+json",
        )
    if path.startswith(("/api", "/webhooks/")):
        return JSONResponse({"ok": False, "error": msg}, status_code=413, headers=headers)
    return PlainTextResponse(msg, status_code=413, headers=headers)


def _signed_in(scope, path: str) -> bool:
    """True when this request carries a valid identity (or sign-in is off)."""
    from app.kernel import security

    if not security.auth_required():
        return True
    request = Request(scope)
    if path.startswith("/api"):
        from app.web.deps import api_identity

        return api_identity(request) is not None
    session = scope.get("session")
    if not session or not session.get("uid"):
        return False
    # An expired session is not signed in. Checked here (a pure clock read) so the
    # sign-in wall still sees the expired session and answers it with its own page.
    if security.session_clock(session)["expired"]:
        return False
    from app.web.auth_mfa import session_admission

    user = security.session_user(request)
    return user is not None and session_admission(request, user) is None


def _read_only(scope, path: str) -> bool:
    """#1073: True for a signed-in caller whose role cannot write (a viewer). Such a caller
    never sends an upload, so it keeps the anonymous cap: the upload-sized cap let any viewer
    make the server read and parse a 134 MB body before the route refused it."""
    from app.kernel import security

    if not security.auth_required():
        return False
    request = Request(scope)
    if path.startswith("/api"):
        from app.web.deps import api_identity

        ident = api_identity(request) or {}
        user = ident.get("user") if ident.get("kind") == "user" else None
    else:
        user = security.session_user(request)
    return user is not None and not security.can_write(user)


def body_cap(scope) -> int:
    """The largest body this request may send (the larger cap only for a known caller)."""
    path = routing.route_path(scope)
    anon = config.REQUEST_MAX_ANON_BODY_BYTES
    if path.startswith(_PRE_AUTH_PREFIXES):
        return anon
    try:
        if _signed_in(scope, path):
            if _tmx_multipart(scope, path) and _may_import_tm(scope, path):
                return max(
                    config.REQUEST_MAX_BODY_BYTES,
                    config.TMX_IMPORT_MAX_BYTES + _TMX_FORM_ROOM,
                    anon,
                )
            if _read_only(scope, path):
                return anon  # #1073: no upload-sized body for a caller who cannot write
            return max(_upload_cap(scope, path, config.REQUEST_MAX_BODY_BYTES), anon)
    except Exception:
        _logger.warning("body limit: could not resolve the caller; using the anonymous cap")
    return anon


async def _cap_off_loop(scope) -> int:
    """`body_cap` for an over-anonymous-size body, run in the reviewed bounded worker pool
    (app/web/deps.py::offload_parse), never on the event loop (#495) and never in
    Starlette's unbounded default pool. When no worker comes free in time the caller cannot
    be resolved, which `body_cap` already answers with the anonymous cap (fail closed)."""
    from app.web.deps import WorkerBusy, offload_parse

    try:
        return await offload_parse(body_cap, scope)
    except WorkerBusy:
        _logger.warning("body limit: no worker free to resolve the caller; using the anonymous cap")
        return config.REQUEST_MAX_ANON_BODY_BYTES


async def _verified_off_loop(scope, path: str) -> bool:
    """#1548: True only for a caller whose session or API key really resolves (the
    `_signed_in` check, a DB read, run in the bounded parse pool). Busy pool or any
    failure: not verified, so the body stays in the anonymous share (fail closed)."""
    from app.web.deps import WorkerBusy, offload_parse

    try:
        return bool(await offload_parse(_signed_in, scope, path))
    except WorkerBusy:
        return False
    except Exception:
        _logger.warning("body limit: could not verify the caller; counting it as anonymous")
        return False


def _declared_length(scope) -> int | None:
    for key, value in scope.get("headers") or ():
        if key == b"content-length":
            try:
                return int(value)
            except ValueError:
                return None
    return None


class BodyLimitMiddleware:
    """Refuse a request body over its cap with 413, before the body is read."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        path = routing.route_path(scope)
        anon = config.REQUEST_MAX_ANON_BODY_BYTES
        declared = _declared_length(scope)
        cap = None
        if declared is not None and declared > anon:
            # The caller lookup is a blocking DB read: off the event loop (#495).
            cap = await _cap_off_loop(scope)
            if declared > cap:
                return await _too_large_response(path, cap)(scope, receive, send)

        # Count actual ASGI bytes even when a host forwards an inaccurate declaration.
        state = {"total": 0, "cap": cap, "exceeded": False, "started": False, "slow": False}
        # #1250: an incomplete body holds a concurrency slot; bound how many one source holds.
        source = None
        # #1548: every body counts against the anonymous share unless its caller is
        # VERIFIED. A cookie or an Authorization header is only a claim (any client can send
        # `Authorization: x`), so a claimed caller is checked (off the loop) only when the
        # anonymous share is full, and takes a reserved place only when the check passes.
        anonymous = True
        if _has_body(scope):
            source = _source(scope)
            claimed = (scope.get("session") or {}).get("uid") or any(
                k.lower() in (b"authorization", b"x-loc-token", b"x-api-key") and v
                for k, v in scope.get("headers") or ()
            )
            if claimed and _pending_anonymous[0] >= PENDING_BODIES_ANONYMOUS:
                anonymous = not await _verified_off_loop(scope, path)
            if (
                _pending_by_source.get(source, 0) >= PENDING_BODIES_PER_SOURCE
                or _pending_total[0] >= PENDING_BODIES_TOTAL
                or (anonymous and _pending_anonymous[0] >= PENDING_BODIES_ANONYMOUS)
            ):
                # #1548: a complete small body needs no pending-body place. Keep
                # fresh sign-ins usable while anonymous senders stall their bodies.
                try:
                    first = await asyncio.wait_for(receive(), 0.05)
                except TimeoutError:
                    first = None
                if (
                    first is None
                    or first.get("type") != "http.request"
                    or first.get("more_body", False)
                    or len(first.get("body", b"")) > anon
                ):
                    return await _busy_response(path)(scope, receive, send)
                original_receive = receive
                buffered = [first]

                async def receive():
                    return buffered.pop() if buffered else await original_receive()

                source = None
            else:
                _pending_by_source[source] = _pending_by_source.get(source, 0) + 1
                _pending_total[0] += 1
                if anonymous:
                    _pending_anonymous[0] += 1
        state["pending"] = source is not None
        began = time.monotonic()

        def _body_finished():
            if state["pending"]:
                state["pending"] = False
                _pending_total[0] = max(0, _pending_total[0] - 1)
                if anonymous:
                    _pending_anonymous[0] = max(0, _pending_anonymous[0] - 1)
                left = _pending_by_source.get(source, 1) - 1
                if left > 0:
                    _pending_by_source[source] = left
                else:
                    _pending_by_source.pop(source, None)

        async def _timed_receive():
            if not state["pending"]:
                return await receive()
            deadline = began + BODY_GRACE_SECONDS + state["total"] / BODY_MIN_RATE
            wait = min(BODY_IDLE_SECONDS, deadline - time.monotonic())
            try:
                if wait <= 0:
                    raise TimeoutError
                message = await asyncio.wait_for(receive(), wait)
            except TimeoutError:
                state["slow"] = True
                _body_finished()
                raise BodyTooSlow() from None
            if message.get("type") != "http.request" or not message.get("more_body", False):
                _body_finished()
            return message

        async def limited_receive():
            if state["exceeded"]:
                raise BodyTooLarge()
            if state["slow"]:
                raise BodyTooSlow()
            message = await _timed_receive()
            if message.get("type") == "http.request":
                state["total"] += len(message.get("body") or b"")
                if state["total"] > anon:
                    if state["cap"] is None:
                        state["cap"] = await _cap_off_loop(scope)
                    if state["total"] > state["cap"]:
                        state["exceeded"] = True
                        raise BodyTooLarge()
            return message

        def _refusal():
            if state["slow"]:
                return _too_slow_response(path)
            return _too_large_response(path, state["cap"] or anon)

        async def guarded_send(message):
            if state["exceeded"] or state["slow"]:
                if not state["started"]:
                    # The route caught the aborted read and answered something else (a
                    # 400 from the JSON parser, say). The honest answer is the 413 (408).
                    state["started"] = True
                    await _refusal()(scope, receive, send)
                elif not state.get("replaced"):
                    raise BodyTooLarge()
                state["replaced"] = True
                return  # drop the route's own answer
            if message.get("type") == "http.response.start":
                state["started"] = True
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except (BodyTooLarge, BodyTooSlow):
            if not state["started"]:
                state["started"] = True
                await _refusal()(scope, receive, send)
            elif not state.get("replaced"):
                raise
        except Exception:
            if (state["exceeded"] or state["slow"]) and not state["started"]:
                state["started"] = True
                await _refusal()(scope, receive, send)
                return
            raise
        finally:
            _body_finished()
