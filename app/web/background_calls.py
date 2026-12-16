"""Background calls and idempotency keys for the slow /api spend routes (#728, #744, #747).

Documented in: docs/architecture/surfaces-and-parity.md

Every billing /api route (and connector pull/push) honours two OPTIONAL request headers. A
request that sends neither is passed through untouched, byte for byte.

* ``Prefer: respond-async`` (RFC 7240). The route runs in the background and the caller gets
  ``202 {"ok": true, "job_id": N, "status_url": "/api/jobs/N", "status": "running"}`` at
  once. ``GET /api/jobs/N`` (MCP ``job_status``, CLI ``job status N``) reports ``running``
  until the route finishes, then ``completed`` (HTTP status below 400) or ``failed``, with
  ``result = {"http_status": S, "response": <the route's own JSON body>}``. Why: an MCP
  client or a short-timeout script used to give up on a sync route (a HubSpot sync of 3 posts
  x 3 languages took about 5 minutes) while the server kept working, then retried and paid
  twice (#728). A second identical background request from the same caller while the first
  is still running gets the LIVE job back (``"existing": true``), never a second run. At most
  MAX_BACKGROUND run at once (more: 503 ``background_busy``), and one account or org holds only
  its share of them (more: 429 ``background_share_full``, #996).
* ``Idempotency-Key: <1-255 visible ASCII characters>``. The first request with a key runs
  and its final response is kept for 24 hours on its ``api_task`` Job row (so it survives a
  restart). A repeat with the same key and the same request replays that response (header
  ``Idempotent-Replayed: true``) without running anything (a multipart upload is compared with
  its random boundary removed); while the first is still running
  a background repeat gets the live job (202) and a synchronous repeat gets 409
  ``idempotency_in_progress`` naming the job; the same key on a DIFFERENT request is 422
  ``idempotency_key_reused``. Keys are per caller (the API key's account and its scopes,
  #837) and per route, so
  one key may cover an upload and the translate call that follows it. Responses that a
  retry should be allowed to redo (408, 409, 423, 425, 429 and every 5xx, e.g. a busy
  worker) are not kept. Why: the 2026-07-28 MCP revision dropped stream resumability, so a
  client whose stream breaks MUST re-issue the call (#744).

The work itself is the unchanged route: the same identity, gates, validation, audit rows and
spend controls run, inside this process, on a worker thread with its own event loop (so a
slow route does not hold the main loop either). The Job row is bookkeeping only: it carries
no project_id / document_id, so reports and budget meters (which read those payload keys) never
count it, and its cost stays on the rows the route itself writes. A restart while a
background call runs fails its row ("interrupted by a server restart"); the route's own state
(connector sync log, run rows) says how far it got. Cancelling the HTTP request of a
synchronous call does not stop the server work either; that is why both headers exist.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import json
import logging
import re
import threading
from datetime import datetime, timedelta

from sqlmodel import Session, select
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.db import engine
from app.models import Job, JobStatus
from app.web.route_path import route_path

#: The Job.kind of a background or idempotent /api call. Not a jobs.HANDLERS kind: the row is
#: never queued (it is inserted RUNNING and finished by this module).
KIND = "api_task"

#: The routes these headers apply to: registry.SPEND_ROUTES (every billing route an MCP spend
#: tool or the CLI calls) plus connector pull and the document upload submit_translation makes
#: before its translate call. verify_mcp_background_calls pins that every SPEND_ROUTES path
#: matches one of these.
ROUTES: tuple[re.Pattern, ...] = tuple(
    re.compile(p)
    for p in (
        r"/api/documents",
        r"/api/documents/\d+/translate",
        r"/api/translate/text",
        r"/api/workflows/\d+/run",
        r"/api/workflows/\d+/run-batch",
        r"/api/workflows/author",
        r"/api/batches/\d+/rerun",
        r"/api/batches/\d+/retry-failed",
        r"/api/glossaries/\d+/extract",
        r"/api/projects/\d+/keys/translate",
        r"/api/images/\d+/translate",
        r"/api/style-guides/\d+/ab",
        r"/api/context/ab",
        r"/api/connectors/\d+/(?:pull|push|sync|retry)",
        r"/api/projects/\d+/runs",
        r"/api/connectors/\d+/[a-z0-9_]+/translate",
        r"/api/vendors/dispatches/\d+/(?:approve-quote|reject-rework)",
    )
)

IDEMPOTENCY_WINDOW = timedelta(hours=24)
_KEY_RE = re.compile(r"[\x21-\x7e]{1,255}")
#: Statuses a retry must be free to redo, so they are never replayed.
_NOT_REPLAYED = frozenset({408, 409, 423, 425, 429})
#: At most this many background calls run at once; more answer a retryable 503.
MAX_BACKGROUND = 8
_SLOTS = threading.BoundedSemaphore(MAX_BACKGROUND)
#: Fair shares of those slots (#996): one account holds at most this many at once, and one
#: org (multi-org installs; org_id is None with the gate off) at most MAX_BACKGROUND_PER_ORG,
#: so a single key or tenant can never take every slot and lock the others out. Over its
#: share a caller gets 429 + Retry-After; nothing is started.
MAX_BACKGROUND_PER_ACTOR = 3
MAX_BACKGROUND_PER_ORG = 6
#: Running background calls per ("actor", account) and ("org", org_id); guarded by _LOCK.
_RUNNING: dict[tuple[str, object], int] = {}
#: One process-wide lock around find-then-insert, so two identical requests cannot both
#: miss each other (the same guard jobs.submit_unique uses).
_LOCK = threading.Lock()
#: The largest response kept for a replay or a job result (bigger ones keep the status only).
_MAX_KEPT_BYTES = 1024 * 1024
#: A finished row keeps its response body this long (job_status / GET /api/jobs/{id} read it),
#: then the body is dropped and only the status stays. Bounds what api_task rows hold even
#: when the install's retention sweep is off (retention_days defaults to 0).
RESULT_KEEP = timedelta(days=7)
_TRIM_EVERY_S = 3600.0
_last_trim = [0.0]


def covered(method: str, path: str) -> bool:
    return method == "POST" and any(p.fullmatch(path) for p in ROUTES)


def wants_async(headers) -> bool:
    for part in (headers.get("prefer") or "").split(","):
        if part.split(";")[0].strip().lower() == "respond-async":
            return True
    return False


def _sha(*parts) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(p if isinstance(p, bytes) else str(p).encode("utf-8", "surrogatepass"))
        h.update(b"\x00")
    return h.hexdigest()


def _normalized(headers, body: bytes) -> bytes:
    """The body as fingerprinted: a multipart body with its random boundary replaced, so a
    re-issued upload of the same file and fields is the same request."""
    ctype = headers.get("content-type") or ""
    m = re.search(r"boundary=\"?([^\";]+)", ctype)
    if ctype.lower().startswith("multipart/") and m:
        return body.replace(m.group(1).encode("latin-1", "replace"), b"BOUNDARY")
    return body


def _error(status: int, code: str, message: str, **extra) -> JSONResponse:
    return JSONResponse({"ok": False, "code": code, "error": message, **extra}, status_code=status)


def _accepted(jid: int, existing: bool) -> JSONResponse:
    body = {"ok": True, "job_id": jid, "status_url": f"/api/jobs/{jid}", "status": "running"}
    if existing:
        body["existing"] = True
    return JSONResponse(body, status_code=202, headers={"Preference-Applied": "respond-async"})


def _find(actor: str, idem: str | None, fingerprint: str, is_async: bool) -> tuple[Job | None, str]:
    """(job, why): the live or kept job this request maps to, or (None, "").

    Only this caller's rows are read (both the key and the fingerprint already include the
    caller, so another caller's row could never match; the filter keeps the scan small).
    #1075: the key and fingerprint are matched in SQL, so only rows that carry them are
    loaded; it used to load every row of the caller from the last 24 hours (payload and
    kept answer included) and filter them in Python, which one key could grow to seconds."""
    now = datetime.utcnow()
    mine = (
        Job.kind == KIND,
        Job.created_by == actor,
        Job.created_at >= now - IDEMPOTENCY_WINDOW,
    )
    with Session(engine) as s:
        if idem:
            rows = s.exec(
                select(Job)
                .where(*mine, Job.payload["idem"].as_string() == idem)
                .order_by(Job.id.desc())
            ).all()
            for job in rows:
                if (job.payload or {}).get("idem") != idem:
                    continue
                if job.status != JobStatus.RUNNING and "http_status" not in (job.result or {}):
                    continue  # ended without a kept answer (e.g. a restart): free to run again
                return job, "idem"
        if not is_async:
            return None, ""
        rows = s.exec(
            select(Job)
            .where(
                *mine,
                Job.status == JobStatus.RUNNING,
                Job.payload["fp"].as_string() == fingerprint,
            )
            .order_by(Job.id.desc())
        ).all()
    for job in rows:
        p = job.payload or {}
        if job.status == JobStatus.RUNNING and p.get("fp") == fingerprint and p.get("async"):
            return job, "inflight"
    return None, ""


def _owner_stamp() -> dict:
    from app.kernel import jobs

    return jobs.web_owner_stamp()


def _scope_key(ident) -> str:
    """The caller key's grants, normalized ("api" is always implied), as one sorted string."""
    from app.kernel import apikeys

    return " ".join(sorted(apikeys.scope_set(str((ident or {}).get("scopes") or "")) | {"api"}))


def _role_of(ident) -> str:
    """The calling account's CURRENT role ("" for a credential with no user row)."""
    return str(getattr((ident or {}).get("user"), "role", "") or "")


def _role_dropped(ident, job) -> bool:
    """#1169: True when the caller's current role ranks below the role the kept answer was
    produced under (a demotion since the call): the route's role gate never runs again on a
    replay or a job read, so the answer is withheld instead."""
    from app.models import Role

    recorded = (job.payload or {}).get("role")
    if not isinstance(recorded, str) or recorded not in Role.RANK:
        return False
    return Role.RANK.get(_role_of(ident), -1) < Role.RANK[recorded]


def response_withheld(ident, job) -> bool:
    """True when `job` is an api_task row whose kept response must not go to `ident`: the
    reading key lacks a grant the creating key had (security, #837).
    The route gated the original call on its key's scopes (docs, keys, admin ...); a
    narrower key of the same account, or a manager's key, must not read the answer through
    GET /api/jobs/{id}. Rows from before the scopes were recorded are withheld too."""
    if getattr(job, "kind", None) != KIND:
        return False
    recorded = (job.payload or {}).get("scopes")
    if not isinstance(recorded, str):
        return True
    if not set(recorded.split()) <= set(_scope_key(ident).split()):
        return True
    return _role_dropped(ident, job) or _project_hidden(ident, job)


#: Path ids a covered route resolves to a project (kind, regex on the route path).
_PATH_REFS: tuple = (
    ("project", re.compile(r"/api/projects/(\d+)(?:/|$)")),
    ("document", re.compile(r"/api/(?:documents|images)/(\d+)/")),
    ("connection", re.compile(r"/api/connectors/(\d+)/")),
)


#: #1325: JSON keys (request body or answer) that name what a call touched, and their kind.
_BODY_REFS: tuple = (
    ("project_id", "project"),
    ("document_id", "document"),
    ("doc_id", "document"),
    ("document_ids", "document"),
    ("doc_ids", "document"),
    ("run_id", "run"),
)


def _ref_ids(value) -> list[int]:
    """The ids in one JSON value: an int, a digit string, or a list of those."""
    items = value if isinstance(value, list) else [value]
    out = []
    for v in items[:500]:
        if isinstance(v, bool):
            continue
        if isinstance(v, int):
            n = v
        elif isinstance(v, str) and v.strip().isdigit() and len(v.strip()) <= 12:
            n = int(v.strip())
        else:
            continue
        if 0 < n < 2**31:  # a DB-safe id; anything else names no row
            out.append(n)
    return out


def _body_refs(body) -> list[tuple[str, int]]:
    """Refs named at the top level of a JSON object, and one level down (an answer's `run`)."""
    refs: list[tuple[str, int]] = []
    if not isinstance(body, dict):
        return refs
    for obj in [body] + [v for v in body.values() if isinstance(v, dict)]:
        for key, kind in _BODY_REFS:
            refs.extend((kind, rid) for rid in _ref_ids(obj.get(key)))
    return refs


#: #1406: the most distinct ids _touched_projects resolves. A call that names more cannot
#: record them all, so its kept answer is released to no one (TOUCHED_UNKNOWN).
MAX_TOUCHED_REFS = 2000
TOUCHED_UNKNOWN = "touched_unknown"


class TooManyRefs(Exception):
    """A finished call named more than MAX_TOUCHED_REFS ids (#1406)."""


def _touched_projects(route: str, body, request_body=None) -> list[int]:
    """The projects a finished call touched, as far as its path, its request body and its own
    JSON answer name them (a project, document or connection id in the path; #1325: a project,
    document or run id in the request body or the answer, top level or one level
    down). Best effort; an unresolvable id is simply not recorded."""
    from app.models import Connection, Document, WorkflowRun

    refs: list[tuple[str, int]] = []
    path = route.split(" ", 1)[-1]
    for kind, rx in _PATH_REFS:
        m = rx.match(path)
        if m:
            refs.extend((kind, rid) for rid in _ref_ids(m.group(1)))
    refs.extend(_body_refs(body))
    refs.extend(_body_refs(request_body))
    refs = list(dict.fromkeys(refs))
    if len(refs) > MAX_TOUCHED_REFS:
        raise TooManyRefs(len(refs))
    out: list[int] = []
    if not refs:
        return out
    # #1406: one IN query per kind (in chunks), never a lookup per id.
    by_kind: dict[str, list[int]] = {}
    for kind, rid in refs:
        by_kind.setdefault(kind, []).append(rid)
    models = {
        "document": Document,
        "connection": Connection,
    }
    resolved: dict[tuple[str, int], int | None] = {}

    def lookup(s, model, column, ids):
        found = {}
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            for rid, value in s.exec(select(model.id, column).where(model.id.in_(chunk))).all():
                found[int(rid)] = value
        return found

    with Session(engine) as s:
        for rid in by_kind.get("project", []):
            resolved[("project", rid)] = rid
        for kind, model in models.items():
            for rid, pid in lookup(s, model, model.project_id, by_kind.get(kind, [])).items():
                resolved[(kind, rid)] = pid
        run_docs = lookup(s, WorkflowRun, WorkflowRun.document_id, by_kind.get("run", []))
        doc_pids = lookup(
            s, Document, Document.project_id, sorted({d for d in run_docs.values() if d})
        )
        for rid, did in run_docs.items():
            resolved[("run", rid)] = doc_pids.get(did)
    for ref in refs:
        pid = resolved.get(ref)
        if pid is not None and int(pid) not in out:
            out.append(int(pid))
    return out


def _project_hidden(ident, job) -> bool:
    """True when the row records a project the caller can no longer see (#837): a kept
    answer is released only under the caller's CURRENT project visibility, so a creator
    removed from the project, or a manager outside it, does not read it."""
    pids = (job.payload or {}).get("touched_projects") or []
    unknown = bool((job.payload or {}).get(TOUCHED_UNKNOWN))
    if not pids and not unknown:
        return False
    from app.kernel import access, security

    if not security.auth_required():
        return False
    if unknown:
        return True  # #1406: too many ids to record: fail closed
    user = (ident or {}).get("user")
    if user is None:
        return True
    with Session(engine) as s:
        return any(not access.can_view_project(s, user, pid) for pid in pids)


def _insert(
    actor: str,
    label: str,
    fingerprint: str,
    idem: str | None,
    is_async: bool,
    scopes: str = "api",
    role: str = "",
) -> int:
    now = datetime.utcnow()
    with Session(engine) as s:
        job = Job(
            kind=KIND,
            payload={
                "route": label,
                "fp": fingerprint,
                "idem": idem,
                "async": is_async,
                "scopes": scopes,
                # #1169: the role the route's gate saw, so a demoted caller never reads it
                "role": role,
                **_owner_stamp(),
            },
            created_by=actor,
            status=JobStatus.RUNNING,
            started_at=now,
            progress_done=0,
            progress_total=1,
            message=f"Running {label}" + (" in the background" if is_async else ""),
        )
        from app.kernel import jobs as _jobs

        # #1168: stamped at insert, so a kept answer never follows its creator to another org
        job.org_id = _jobs.job_org_id(job)
        s.add(job)
        s.commit()
        s.refresh(job)
        return job.id


def _decode(raw: bytes, ctype: str):
    if len(raw) > _MAX_KEPT_BYTES:
        return None, True
    if "json" in ctype:
        try:
            return json.loads(raw), False
        except ValueError:
            pass
    return raw.decode("utf-8", "replace"), False


def _finish(jid: int, status: int, raw: bytes, ctype: str, request: bytes = b"") -> None:
    body, too_big = _decode(raw, ctype)
    replayable = status < 500 and status not in _NOT_REPLAYED and not too_big
    error = ""
    if status >= 400:
        if isinstance(body, dict):
            error = str(body.get("error") or body.get("message") or body.get("detail") or "")
        error = (f"HTTP {status}: {error}" if error else f"HTTP {status}")[:500]
    result: dict = {"http_status": status}
    if too_big:
        result["response_truncated"] = True
    elif isinstance(body, (dict, list)):
        result["response"] = body
    else:
        result["response_text"] = body
    with Session(engine) as s:
        job = s.get(Job, jid)
        if job is None:
            return
        job.status = JobStatus.COMPLETED if status < 400 else JobStatus.FAILED
        job.finished_at = datetime.utcnow()
        job.progress_done = 1
        job.message = f"HTTP {status}"
        job.error = error
        job.result = result
        try:
            try:
                # Ids sit at the top of a small JSON body; a large upload body is not reparsed.
                request_body = json.loads(request) if 0 < len(request) <= 1_000_000 else None
            except ValueError:
                request_body = None
            touched = _touched_projects(
                str((job.payload or {}).get("route") or ""), body, request_body
            )
        except TooManyRefs:
            touched = []
            job.payload = {**(job.payload or {}), TOUCHED_UNKNOWN: True}
        except Exception:
            touched = []
        if touched:
            job.payload = {**(job.payload or {}), "touched_projects": touched}
        if not replayable:
            payload = dict(job.payload or {})
            payload["idem"] = None  # a retry with this key may run again
            job.payload = payload
        s.add(job)
        s.commit()


async def _finish_off_loop(jid: int, status: int, raw: bytes, ctype: str, request: bytes) -> None:
    """#1406: `_finish` in the bounded worker pool, never on the event loop. It must run (the
    row is RUNNING until it does), so with no worker free it waits for one again; only after
    FINISH_ATTEMPTS waits does it run inline, and says so in the log."""
    import anyio

    from app.web import deps

    with anyio.CancelScope(shield=True):
        for _attempt in range(FINISH_ATTEMPTS):
            try:
                await deps.offload_blocking(_finish, jid, status, raw, ctype, request)
                return
            except deps.WorkerBusy:
                continue
        logging.getLogger(__name__).warning(
            "background call %s: no worker came free; finishing it inline", jid
        )
        _finish(jid, status, raw, ctype, request)


#: #1406: how many times _finish_off_loop waits for a free worker before finishing inline.
FINISH_ATTEMPTS = 20


def _replay(job: Job) -> Response:
    res = job.result or {}
    status = int(res.get("http_status") or 200)
    headers = {"Idempotent-Replayed": "true", "X-Loc-Job-Id": str(job.id)}
    if "response" in res:
        return JSONResponse(res["response"], status_code=status, headers=headers)
    return Response(
        res.get("response_text") or "", status_code=status, headers=headers, media_type="text/plain"
    )


async def _run(app, scope, body: bytes) -> tuple[int, str, bytes]:
    """Run the downstream app once for this request and capture its response."""
    delivered = False

    async def receive():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        # Nothing more will come, and the work must not read a missing client as a cancel.
        await asyncio.Event().wait()

    state = {"status": 500, "ctype": "", "chunks": []}

    async def send(message):
        if message["type"] == "http.response.start":
            state["status"] = int(message["status"])
            for k, v in message.get("headers") or []:
                if k.lower() == b"content-type":
                    state["ctype"] = v.decode("latin-1").lower()
        elif message["type"] == "http.response.body":
            state["chunks"].append(message.get("body") or b"")

    await app(scope, receive, send)
    return state["status"], state["ctype"], b"".join(state["chunks"])


def _share_keys(actor: str, org_id) -> list[tuple[str, object]]:
    keys: list[tuple[str, object]] = [("actor", actor)]
    if org_id is not None:
        keys.append(("org", org_id))
    return keys


def _over_share(keys) -> str:
    """Which fair share (#996) a new background call would exceed, or "". Caller holds _LOCK."""
    for key in keys:
        cap = MAX_BACKGROUND_PER_ACTOR if key[0] == "actor" else MAX_BACKGROUND_PER_ORG
        if _RUNNING.get(key, 0) >= cap:
            return f"{cap} background calls of this {'account' if key[0] == 'actor' else 'org'}"
    return ""


def _take_share(keys) -> None:
    for key in keys:
        _RUNNING[key] = _RUNNING.get(key, 0) + 1


def _free_slot(keys) -> None:
    """Give back the global slot and the caller's shares of it."""
    with _LOCK:
        for key in keys:
            left = _RUNNING.get(key, 0) - 1
            if left > 0:
                _RUNNING[key] = left
            else:
                _RUNNING.pop(key, None)
    _SLOTS.release()


def _background(app, scope, body: bytes, jid: int, ctx: contextvars.Context, keys=()) -> None:
    """Thread body: run the route on a private event loop, record the outcome, free the slot."""

    async def main():
        try:
            status, ctype, raw = await _run(app, scope, body)
        except Exception as exc:  # the route crashed: record it, never lose the row
            _finish(jid, 500, json.dumps({"error": type(exc).__name__}).encode(), "json", body)
            return
        _finish(jid, status, raw, ctype, body)

    try:
        ctx.run(asyncio.run, main())
    finally:
        _free_slot(keys)


def _claim(actor, label, fingerprint, idem, is_async, scopes, keys, role=""):
    """(job, why, jid, refusal): the existing job this call maps to, or the id of the new
    one this call now owns, or a ready refusal. Blocking: run off the event loop (#1075)."""
    with contextlib.suppress(Exception):
        trim_old_results()
    # S3c gate MED-1: two identical requests on two web processes must not both miss each
    # other either; the cross-process lock is bucketed by key (a no-op in the `all` role).
    from app.kernel import leader

    bucket = int((idem or fingerprint)[:8], 16) % 64
    with leader.mutex(f"bgcall:{bucket}"), _LOCK:
        job, why = _find(actor, idem, fingerprint, is_async)
        if job is not None:
            return job, why, None, None
        over = _over_share(keys) if is_async else ""
        if over:
            response = _error(
                429,
                "background_share_full",
                f"{over} are already running. Retry when one finishes; nothing was started.",
            )
            response.headers["Retry-After"] = "30"
            return None, "", None, response
        if is_async and not _SLOTS.acquire(blocking=False):
            response = _error(
                503,
                "background_busy",
                f"{MAX_BACKGROUND} background calls are already running. Retry "
                "shortly; nothing was started.",
            )
            response.headers["Retry-After"] = "30"
            return None, "", None, response
        try:
            jid = _insert(actor, label, fingerprint, idem, is_async, scopes, role)
        except BaseException:
            if is_async:
                _SLOTS.release()
            raise
        if is_async:
            _take_share(keys)
        return None, "", jid, None


class BackgroundCallMiddleware:
    """Pure ASGI. Sits innermost (just outside the router), so every outer guard (body caps,
    CSRF/auth audit, feature gate, AI scope, capacity) has already run on the request."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        method = scope.get("method", "")
        path = route_path(scope)
        if not covered(method, path):
            return await self.app(scope, receive, send)
        request = Request(scope)
        is_async = wants_async(request.headers)
        raw_key = request.headers.get("idempotency-key")
        if not is_async and raw_key is None:
            return await self.app(scope, receive, send)  # the untouched default
        from app.web import deps

        ident = deps.api_identity(request)
        if not ident or ident.get("kind") != "user":
            # No per-user caller to own a job: the route answers (401/403) as it always did.
            return await self.app(scope, receive, send)
        if raw_key is not None and not _KEY_RE.fullmatch(raw_key):
            return await _error(
                400,
                "idempotency_key_invalid",
                "Idempotency-Key must be 1 to 255 visible ASCII characters.",
            )(scope, receive, send)
        chunks = []
        while True:
            message = await receive()
            if message["type"] != "http.request":
                return None  # the client left before the body arrived: nothing ran
            chunks.append(message.get("body") or b"")
            if not message.get("more_body"):
                break
        body = b"".join(chunks)
        actor = str(ident.get("actor") or "")
        # The caller as the route sees it: the account, its org, and (embedded trust mode
        # only) the person it acts for, so two people behind one trust principal never
        # share a job or a kept answer.
        # The key's scopes are part of it too (#837): a kept answer replays only to a key
        # with the same grants the route checked, never to a narrower key of the account.
        scopes = _scope_key(ident)
        # #1169: and the account's current role, so after a demotion a resend misses the
        # kept answer and the route runs afresh under its own role gate.
        role = _role_of(ident)
        caller = (actor, ident.get("org_id"), ident.get("on_behalf_of") or "", scopes, role)
        label = f"POST {path}"
        query = scope.get("query_string") or b""
        fingerprint = _sha(*caller, method, path, query, _normalized(request.headers, body))
        # Per caller AND per route: one key may cover a tool that POSTs twice (an upload,
        # then its translate), and a key can never reach another account's answers.
        idem = _sha("idem", *caller, path, raw_key) if raw_key is not None else None
        keys = _share_keys(actor, ident.get("org_id"))
        # #1075: the database work and the process lock run in a bounded worker (the reviewed
        # offload pool; a 503 to retry when none is free), never on the
        # event loop, so one caller's lookups cannot stall every other request.
        # Shielded: a claim that inserted a row and took a slot must be seen through.
        import anyio

        try:
            with anyio.CancelScope(shield=True):
                job, why, jid, refusal = await deps.offload_blocking(
                    _claim, actor, label, fingerprint, idem, is_async, scopes, keys, role
                )
        except deps.WorkerBusy:
            return await deps.busy_response()(scope, receive, send)
        if refusal is not None:
            return await refusal(scope, receive, send)
        if job is not None:
            if why == "idem" and (job.payload or {}).get("fp") != fingerprint:
                response = _error(
                    422,
                    "idempotency_key_reused",
                    "This Idempotency-Key was already used for a different request in the "
                    "last 24 hours. Use a new key for a new request.",
                    job_id=job.id,
                )
            elif job.status == JobStatus.RUNNING:
                if is_async:
                    response = _accepted(job.id, existing=True)
                else:
                    response = _error(
                        409,
                        "idempotency_in_progress",
                        f"The first request with this Idempotency-Key is still running as job "
                        f"{job.id}. Check GET /api/jobs/{job.id} instead of sending it again.",
                        job_id=job.id,
                        status_url=f"/api/jobs/{job.id}",
                    )
            elif _role_dropped(ident, job) or _project_hidden(ident, job):
                # #837: the caller can no longer see the project the kept answer touched.
                # #1169: or was demoted below the role the answer was produced under.
                response = _error(404, "not_found", "not found")
            else:
                response = _replay(job)
            return await response(scope, receive, send)
        run_scope = dict(scope)
        if is_async:
            ctx = contextvars.copy_context()
            try:
                threading.Thread(
                    target=_background,
                    args=(self.app, run_scope, body, jid, ctx, keys),
                    name=f"loc-bgcall-{jid}",
                    daemon=True,
                ).start()
            except Exception:
                _free_slot(keys)
                _finish(jid, 503, b'{"error": "could not start the background call"}', "json")
                raise
            return await _accepted(jid, existing=False)(scope, receive, send)
        # Synchronous call with an Idempotency-Key: run it here, keep the answer, send it.
        # #1406: _finish (a JSON parse of both bodies and the touched-project lookups) runs
        # off the event loop, shielded like _claim so the kept answer is always written.
        try:
            status, ctype, raw = await _run(self.app, run_scope, body)
        except Exception:
            await _finish_off_loop(jid, 500, b'{"error": "internal error"}', "json", body)
            raise
        await _finish_off_loop(jid, status, raw, ctype, body)
        headers = {"X-Loc-Job-Id": str(jid)}
        if ctype:
            headers["Content-Type"] = ctype
        return await Response(raw, status_code=status, headers=headers)(scope, receive, send)


#: #1326: appended to the message of an api_task row the trim has seen, so each old row is
#: read once (a SQL filter), never again on every hourly pass; and rows per batch.
TRIMMED_NOTE = " (response expired)"
_TRIM_BATCH = 500


def trim_old_results(force: bool = False) -> int:
    """Drop the response body of api_task rows finished more than RESULT_KEEP ago (at most
    once an hour unless forced). The row, its status and http_status stay; its message gets
    TRIMMED_NOTE. Rows already seen are filtered out in SQL and the rest are read in id
    batches, so a pass costs what it trims, not every old row ever kept (#1326). Returns the
    count of bodies dropped."""
    import time

    from sqlalchemy import or_

    if not force and time.monotonic() - _last_trim[0] < _TRIM_EVERY_S:
        return 0
    _last_trim[0] = time.monotonic()
    cutoff = datetime.utcnow() - RESULT_KEEP
    n, last = 0, 0
    with Session(engine) as s:
        while True:
            batch = s.exec(
                select(Job)
                .where(
                    Job.kind == KIND,
                    Job.status != JobStatus.RUNNING,
                    Job.finished_at < cutoff,
                    Job.id > last,
                    or_(Job.message.is_(None), Job.message.notlike(f"%{TRIMMED_NOTE}")),
                )
                .order_by(Job.id)
                .limit(_TRIM_BATCH)
            ).all()
            for job in batch:
                res = job.result or {}
                if "response" in res or "response_text" in res:
                    job.result = {"http_status": res.get("http_status"), "response_expired": True}
                    n += 1
                job.message = (job.message or "") + TRIMMED_NOTE
                s.add(job)
            if batch:
                s.commit()
            if len(batch) < _TRIM_BATCH:
                return n
            last = batch[-1].id


def fail_interrupted() -> int:
    """Boot only: fail every api_task row a restart cut off (no process can still run it).
    With several web processes (S3c, ADR 0097) a row a LIVE peer web process is running is
    left alone: only rows whose owning process is gone are failed."""
    from app.kernel import jobs

    gone = jobs.owner_gone_fn()
    n = 0
    now = datetime.utcnow()
    with Session(engine) as s:
        for job in s.exec(
            select(Job).where(Job.kind == KIND, Job.status == JobStatus.RUNNING)
        ).all():
            if not gone(job.payload):
                continue
            job.status = JobStatus.FAILED
            job.error = (
                "Interrupted by a server restart. The work may have partly run: check the "
                "connection, run or document before sending it again."
            )
            job.finished_at = now
            payload = dict(job.payload or {})
            payload["idem"] = None
            job.payload = payload
            s.add(job)
            n += 1
        if n:
            s.commit()
    return n
