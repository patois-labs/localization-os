"""Security regressions, 2026-12 review run 4, streams group (event loop and stream workers).
Offline; throwaway LOC_TMS_DATA_DIR; ASCII-only prints.

  1249 every StreamingResponse (TM export, translate-stream, ...) is a long holder: only
       the long half of the stream pool, so stalled readers never starve offload_parse.
  1247 one principal holds at most long_caps()[0] streams; the next one gets 429.
  1334 under multi-org one org holds at most long_caps()[1] long places; others still fit.
  1335 a stream whose client left releases its tokens within one item, even when send()
       returns at once after the disconnect (uvicorn).
  1243 wait=true launches are capped long holders (over the cap: waited:false), and a
       wait whose client left stops draining and gives its tokens back.
  1321 the /api context and style A/B doors (and /api/jobs/run) use offload_long: capped
       per principal, 429 over the cap.
  1242 no route parses a body with request.json() or a FastAPI Body() on the event loop;
       the databricks export gates before it reads the body.
  1246 a writer's non-upload body is capped at REQUEST_MAX_JSON_BODY_BYTES; multipart
       uploads and the base64 import routes keep the upload cap.
  1320 /api approve, propagation, apply-tm, add/remove-locale, apply-langset, TM
       bulk-delete and scrub-hedges run their DB work off the event loop; scrub-hedges pages
       plain columns instead of loading every TM row.
  1326 the hourly api_task result trim reads each old row once (SQL filter, id batches),
       so a pass over already-trimmed rows costs almost nothing.

Run directly (python tests/verify_sec_locos4_streams.py) or through test_verify_suites.py.
Final line: "SEC LOCOS4 STREAMS OK".
"""

import os
import sys
import time
import types

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos4_streams_")

from app.db import init_db

init_db()
_RAN: list[str] = []


def _ran(name):
    _RAN.append(name)


def _fail(msg):
    print("FAIL:", ascii(msg))
    sys.exit(1)


def _ok(cond, msg):
    if not cond:
        _fail(msg)


class _Cfg:
    """Patch config.STREAM_WORKERS / STREAM_WAIT_S for a block."""

    def __init__(self, workers, wait):
        self.values = (workers, wait)

    def __enter__(self):
        from app import config

        self.saved = (config.STREAM_WORKERS, config.STREAM_WAIT_S)
        config.STREAM_WORKERS, config.STREAM_WAIT_S = self.values

    def __exit__(self, *args):
        from app import config

        config.STREAM_WORKERS, config.STREAM_WAIT_S = self.saved


def _scope(uid=None, ident=None):
    scope = {"type": "http", "asgi": {"spec_version": "2.3"}, "headers": [], "state": {}}
    if uid is not None:
        scope["session"] = {"uid": uid}
    if ident is not None:
        scope["state"]["resolved_api_identity"] = ident
    return scope


async def _open_streams(scopes, release, *, hold_s=10):
    """Open one silent sync-generator StreamingResponse per scope; return the statuses."""
    import asyncio

    from app.web import streaming

    statuses = []

    def silent():
        release.wait(hold_s)
        yield b"x"

    async def one(scope):
        async def receive():
            await asyncio.sleep(60)
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                statuses.append(message["status"])

        await streaming.StreamingResponse(silent())(scope, receive, send)

    return statuses, [asyncio.create_task(one(s)) for s in scopes]


def test_1249_streams_leave_half_the_pool():
    _ran("test_1249_streams_leave_half_the_pool")
    import asyncio
    import threading

    from app.web import deps

    release = threading.Event()

    async def scenario():
        statuses, tasks = await _open_streams([_scope(uid=100 + i) for i in range(4)], release)
        await asyncio.sleep(0.8)
        try:
            parsed = await deps.offload_parse(lambda: "parsed")
        except deps.WorkerBusy:
            parsed = "busy"
        release.set()
        await asyncio.gather(*tasks)
        return statuses, parsed

    with _Cfg(4, 0.3):
        statuses, parsed = asyncio.run(scenario())
    _ok(parsed == "parsed", f"1249 offload_parse got {parsed} while 4 streams were open")
    _ok(sorted(statuses) == [200, 200, 503, 503], f"1249 only the long half streams: {statuses}")
    print(f"  1249 non-observer streams hold at most half the pool: {sorted(statuses)}")


def test_1247_per_principal_stream_cap():
    _ran("test_1247_per_principal_stream_cap")
    import asyncio
    import threading

    from app.web import streaming

    release = threading.Event()
    per_principal = streaming.long_caps()[0]

    async def scenario():
        scopes = [_scope(uid=7) for _ in range(per_principal + 1)] + [_scope(uid=8)]
        statuses, tasks = await _open_streams(scopes, release)
        await asyncio.sleep(0.5)
        release.set()
        await asyncio.gather(*tasks)
        return statuses

    with _Cfg(32, 0.3):
        statuses = asyncio.run(scenario())
        per_principal = streaming.long_caps()[0]
    _ok(per_principal == 4, f"1247 default per-principal cap is 4, got {per_principal}")
    _ok(
        sorted(statuses) == [200] * (per_principal + 1) + [429],
        f"1247 one person's extra stream is refused, another person's is not: {statuses}",
    )
    print(f"  1247 per-principal cap {per_principal}: {sorted(statuses)}")


def test_1334_per_org_long_cap():
    _ran("test_1334_per_org_long_cap")
    import asyncio
    import threading
    from unittest.mock import patch

    from app.services import access
    from app.web import streaming

    release = threading.Event()

    def ident(uid, org):
        return {
            "kind": "user",
            "actor": f"u{uid}",
            "user": types.SimpleNamespace(id=uid),
            "org_id": org,
        }

    async def scenario():
        # org A: 4 users x 2 streams; then one stream from org B.
        scopes = [_scope(ident=ident(200 + u, 1)) for u in range(4) for _ in range(2)]
        statuses, tasks = await _open_streams(scopes, release)
        await asyncio.sleep(0.5)
        other, other_tasks = await _open_streams([_scope(ident=ident(300, 2))], release)
        await asyncio.sleep(0.5)
        release.set()
        await asyncio.gather(*tasks, *other_tasks)
        return statuses, other

    with _Cfg(8, 0.3), patch.object(access, "multi_org_active", lambda: True):
        _, per_org = streaming.long_caps()
        statuses, other = asyncio.run(scenario())
    _ok(other == [200], f"1334 org B still gets a run stream: {other}")
    _ok(statuses.count(200) == per_org, f"1334 org A holds at most {per_org}: {statuses}")
    print(f"  1334 per-org cap {per_org} (of {8 // 2}): org B admitted")


def test_1335_disconnect_releases_tokens():
    _ran("test_1335_disconnect_releases_tokens")
    import asyncio

    from app.web import streaming

    def ticking():
        end = time.monotonic() + 5
        while time.monotonic() < end:
            time.sleep(0.05)
            yield b": keep-alive\n\n"

    async def scenario():
        t0 = time.monotonic()

        async def receive():
            await asyncio.sleep(0.4)
            return {"type": "http.disconnect"}

        async def send(message):  # uvicorn after a disconnect: returns, never suspends
            return None

        await streaming.StreamingResponse(ticking())(_scope(uid=55), receive, send)
        took = time.monotonic() - t0
        borrowed = (
            streaming.stream_limiter().statistics().borrowed_tokens,
            streaming.observer_limiter().statistics().borrowed_tokens,
        )
        return took, borrowed

    with _Cfg(4, 0.3):
        took, borrowed = asyncio.run(scenario())
    _ok(took < 2.0, f"1335 the stream ran {took:.2f}s after the client left at 0.4s")
    _ok(borrowed == (0, 0), f"1335 tokens still held after the disconnect: {borrowed}")
    print(f"  1335 a left client frees its stream in {took:.2f}s")


def _running_run():
    from sqlmodel import Session

    from app.db import engine
    from app.models import Document, Project, RunStatus, TransMode, Workflow, WorkflowRun

    with Session(engine) as s:
        p = Project(name="sec1243", source_locale="en-US")
        s.add(p)
        s.commit()
        s.refresh(p)
        d = Document(project_id=p.id, filename="sec1243.txt", mode=TransMode.SEGMENTED)
        w = Workflow(name="sec1243", scope="global", source_locale="en-US", target_locale="de")
        s.add(d)
        s.add(w)
        s.commit()
        run = WorkflowRun(
            workflow_id=w.id, document_id=d.id, target_locale="de", status=RunStatus.RUNNING
        )
        s.add(run)
        s.commit()
        return run.id


def test_1243_wait_true_is_capped_and_released():
    _ran("test_1243_wait_true_is_capped_and_released")
    import asyncio
    import json
    import threading
    from unittest.mock import patch

    from starlette.requests import Request

    from app.web import api_cli_common as common
    from app.web import streaming

    release = threading.Event()
    admitted = []
    user = types.SimpleNamespace(id=4242)
    ident = {"kind": "user", "actor": "t@x", "user": user, "org_id": None}

    def request_for(disconnect_after=None):
        body = json.dumps({"wait": True}).encode()
        sent = []
        gone_at = None if disconnect_after is None else time.monotonic() + disconnect_after

        async def receive():  # like uvicorn: a left client's disconnect is ready at once
            if not sent:
                sent.append(True)
                return {"type": "http.request", "body": body, "more_body": False}
            wait = 60 if gone_at is None else gone_at - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            return {"type": "http.disconnect"}

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/workflows/1/run",
            "headers": [],
            "query_string": b"",
            "state": {"resolved_api_identity": ident},
        }
        return Request(scope, receive)

    def blocking():
        release.wait(10)
        return "done"

    @common._stream_wait_route
    async def handler(request: Request):
        admitted.append(request.state.stream_wait_admitted)
        if request.state.stream_wait_admitted:
            await streaming.run_sync(blocking)
        return common.JSONResponse({"ok": True})

    run_id = _running_run()

    @common._stream_wait_route
    async def drain_handler(request: Request):
        summary = await streaming.run_sync(common._drain_run_to_terminal, run_id)
        return common.JSONResponse({"ok": True, **summary})

    async def scenario():
        tasks = [asyncio.create_task(handler(request=request_for())) for _ in range(6)]
        await asyncio.sleep(0.6)
        borrowed = streaming.stream_limiter().statistics().borrowed_tokens
        release.set()
        await asyncio.gather(*tasks)
        t0 = time.monotonic()
        out = await drain_handler(request=request_for(disconnect_after=0.3))
        took = time.monotonic() - t0
        left = streaming.stream_limiter().statistics().borrowed_tokens
        return borrowed, took, left, json.loads(out.body)

    with (
        _Cfg(32, 0.3),
        patch.object(common, "_gate", lambda request: (ident, None, None)),
        patch.object(common, "_write_block", lambda ident: None),
        patch.object(common, "_WAIT_DISCONNECT_CHECK_S", 0.1),
        patch.object(common, "_WAIT_POLL_CEILING_S", 6.0),
    ):
        borrowed, took, left, out = asyncio.run(scenario())
    cap = 4
    _ok(admitted.count(True) == cap, f"1243 one person holds {cap} waits: {admitted}")
    _ok(admitted.count(False) == 2, f"1243 waits over the cap answer waited:false: {admitted}")
    _ok(borrowed <= cap, f"1243 waits borrowed {borrowed} stream tokens")
    _ok(took < 3.0, f"1243 a wait kept draining {took:.2f}s after its client left")
    _ok(left == 0, f"1243 tokens still held after the wait ended: {left}")
    _ok(out.get("run_id") == run_id, f"1243 the left wait still answered: {out}")
    print(f"  1243 waits capped at {cap}, a left wait ended in {took:.2f}s")


def test_1321_ab_and_jobs_are_capped_long_holders():
    _ran("test_1321_ab_and_jobs_are_capped_long_holders")
    import asyncio
    import threading
    from pathlib import Path

    from app.web import deps

    for path, needle in (
        ("app/web/api_cli_misc_5.py", "deps.offload_long(  # #1321"),
        ("app/web/api_cli_misc_2.py", "deps.offload_long(  # #1321"),
        ("app/web/api_cli_misc_3.py", "offload_long(  # #1243"),
    ):
        _ok(needle in Path(path).read_text(encoding="utf-8"), f"1321 {path} not capped")

    release = threading.Event()

    class Req:
        scope = _scope(uid=909)

    async def scenario():
        async def one():
            try:
                return await deps.offload_long(Req(), release.wait, 10)
            except deps.TooManyHeld as exc:
                return deps.busy_response(exc).status_code

        tasks = [asyncio.create_task(one()) for _ in range(5)]
        await asyncio.sleep(0.5)
        release.set()
        return await asyncio.gather(*tasks)

    with _Cfg(32, 0.3):
        got = asyncio.run(scenario())
    _ok(sorted(got, key=str) == sorted([True] * 4 + [429], key=str), f"1321 A/B cap: {got}")
    print(f"  1321 long offloads capped per person: {got}")


def _auth_on():
    from app.services import settings

    settings.set_many({"security_auth_required": "1"})
    settings.invalidate_cache()


def _auth_off():
    from app.services import settings

    settings.set_many({"security_auth_required": "0"})
    settings.invalidate_cache()


_KEYS: dict = {}


def _writer_key():
    if "w" not in _KEYS:
        from app.models import Role
        from app.services import apikeys, security

        user = security.create_user("sec4-w@x.test", "W", Role.TRANSLATOR, "sec4-pw-1234567")
        _KEYS["w"] = apikeys.create_key(user.id, "sec4", scopes="api docs admin")[1]
    return _KEYS["w"]


def test_1242_no_json_parse_on_the_loop():
    _ran("test_1242_no_json_parse_on_the_loop")
    import ast
    import asyncio
    import json
    import threading
    from pathlib import Path

    from starlette.requests import Request

    from app.web import deps

    calls, bodies = [], []
    for path in sorted(Path("app/web").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "json"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "request"
            ):
                calls.append(f"{path}:{node.lineno}")
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "Body":
                bodies.append(f"{path}:{node.lineno}")
    _ok(not calls, f"1242 request.json() parses on the event loop: {calls}")
    _ok(not bodies, f"1242 a FastAPI Body() parses on the event loop: {bodies}")

    # deps.request_json parses a big body in a worker thread, a small one inline.
    seen = []
    real = json.loads

    def loads(raw):
        seen.append(threading.current_thread() is threading.main_thread())
        return real(raw)

    from app.web import api_cli_common

    api_cli_common.json.loads = loads
    try:
        for size in (100, 200_000):
            body = json.dumps({"pad": "x" * size}).encode()

            async def receive(body=body):
                return {"type": "http.request", "body": body, "more_body": False}

            scope = {"type": "http", "method": "POST", "path": "/x", "headers": []}
            got = asyncio.run(deps.request_json(Request(scope, receive)))
            _ok(len(got["pad"]) == size, "1242 the body still parses")
    finally:
        api_cli_common.json.loads = real
    _ok(seen == [True, False], f"1242 small inline, big off the loop: {seen}")
    print("  1242 no on-loop JSON parse")


def test_1246_json_body_cap_for_writers():
    _ran("test_1246_json_body_cap_for_writers")
    from fastapi.testclient import TestClient

    from app import config
    from app.main import app
    from app.web import body_limit

    key = _writer_key()

    def scope(path, ctype=b"application/json", method="POST"):
        return {
            "type": "http",
            "method": method,
            "path": path,
            "query_string": b"",
            "headers": [(b"x-loc-token", key.encode()), (b"content-type", ctype)],
        }

    json_cap = config.REQUEST_MAX_JSON_BODY_BYTES
    upload = config.REQUEST_MAX_BODY_BYTES
    _auth_on()
    try:
        got = {
            "projects": body_limit.body_cap(scope("/api/projects")),
            "text": body_limit.body_cap(scope("/api/projects", ctype=b"text/plain")),
            "tm import": body_limit.body_cap(scope("/api/projects/3/tm/import")),
            "keys import": body_limit.body_cap(scope("/api/projects/3/keys/import")),
            "key image": body_limit.body_cap(scope("/api/keys/9/images")),
            "multipart": body_limit.body_cap(
                scope("/api/documents", ctype=b"multipart/form-data; boundary=x")
            ),
        }
        want = {
            "projects": json_cap,
            "text": json_cap,
            "tm import": upload,
            "keys import": upload,
            "key image": upload,
            "multipart": upload,
        }
        _ok(json_cap <= 4 * 1024 * 1024, f"1246 JSON cap is small: {json_cap}")
        _ok(got == want, f"1246 body caps by route: {got}")
        big = b'{"name":"","x":[' + b"[]," * ((json_cap + 1024) // 3) + b"[]]}"
        with TestClient(app) as client:
            resp = client.post(
                "/api/projects",
                content=big,
                headers={"X-Loc-Token": key, "Content-Type": "application/json"},
            )
    finally:
        _auth_off()
    _ok(resp.status_code == 413, f"1246 a writer's big JSON body: {resp.status_code}")
    print(f"  1246 writer JSON cap {json_cap} B; uploads keep {upload} B; big body 413")


def test_1320_blocking_api_work_off_the_loop():
    _ran("test_1320_blocking_api_work_off_the_loop")
    import asyncio
    import threading
    from unittest.mock import patch

    import httpx
    from sqlmodel import Session

    from app.db import engine
    from app.main import app
    from app.models import Document, Project, Role, Segment, SegmentTM, TransMode
    from app.services import apikeys, content, security, segment_review, tm_module

    admin = security.create_user("sec4-1320@x.test", "A", Role.ADMIN, "sec4-pw-1234567")
    key = apikeys.create_key(admin.id, "sec4-1320", scopes="api docs")[1]
    with Session(engine) as s:
        p = Project(name="sec1320", source_locale="en-US")
        s.add(p)
        s.commit()
        s.refresh(p)
        d = Document(project_id=p.id, filename="sec1320.txt", mode=TransMode.SEGMENTED)
        s.add(d)
        s.commit()
        s.refresh(d)
        seg = Segment(document_id=d.id, idx=0, source_text="Hi", target_locale="de")
        s.add(seg)
        hedge = "I'm sorry, but I can't help with that."
        for i in range(2500):
            text = hedge if i % 1000 == 0 else f"Hallo {i}"
            s.add(
                SegmentTM(
                    project_id=p.id,
                    source_locale="en-US",
                    target_locale="de",
                    source_text=f"Hello {i}",
                    source_hash=f"sec1320-{i}",
                    target_text=text,
                )
            )
        s.commit()
        pid, sid = p.id, seg.id

    # The paged scan finds the hedges across pages.
    with Session(engine) as s:
        res = tm_module.scrub_hedges(s, visible_pids=[pid], project_id=pid)
    _ok(res["matched"] == 3 and not res["applied"], f"1320 paged scrub dry run: {res['matched']}")

    threads = []

    def slow(result):
        def fake(*args, **kwargs):
            threads.append(threading.current_thread() is threading.main_thread())
            time.sleep(0.4)
            return result

        return fake

    approve_out = {
        "status": "approved",
        "tm_written": False,
        "tm_skipped": None,
        "propagated": [],
        "propagation_refused": [],
    }
    calls = [
        (f"/api/segments/{sid}/approve", {}),
        (f"/api/projects/{pid}/add-locale", {"locale": "fr-FR"}),
        ("/api/tm/scrub-hedges", {"project": pid}),
    ]

    async def scenario():
        gaps, stop = [], asyncio.Event()

        async def ticker():
            last = time.monotonic()
            while not stop.is_set():
                await asyncio.sleep(0.01)
                now = time.monotonic()
                gaps.append(now - last)
                last = now

        tick = asyncio.create_task(ticker())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"X-Loc-Token": key},
        ) as client:
            codes = [(await client.post(path, json=body)).status_code for path, body in calls]
        stop.set()
        await tick
        return codes, max(gaps)

    with (
        patch.object(segment_review, "approve_and_write_tm", slow(approve_out)),
        patch.object(content, "add_target_locale", slow(1)),
        patch.object(tm_module, "scrub_hedges", slow({"matched": 0})),
    ):
        codes, gap = asyncio.run(scenario())
    _ok(codes == [200, 200, 200], f"1320 routes answered: {codes}")
    _ok(threads == [False, False, False], f"1320 work ran on the event loop thread: {threads}")
    _ok(gap < 0.3, f"1320 the event loop stalled {gap:.2f}s")
    print(f"  1320 approve/add-locale/scrub off the loop (max loop gap {gap:.2f}s)")


def test_1326_trim_reads_each_row_once():
    _ran("test_1326_trim_reads_each_row_once")
    from datetime import datetime, timedelta

    from sqlmodel import Session, select

    from app.db import engine
    from app.models import Job, JobStatus
    from app.web import background_calls as bg

    old = datetime.utcnow() - bg.RESULT_KEEP - timedelta(days=1)
    rows = [
        {
            "kind": bg.KIND,
            "status": JobStatus.COMPLETED,
            "payload": {"route": "/api/x"},
            "result": {"http_status": 404, "response_expired": True},
            "progress_done": 1,
            "progress_total": 1,
            "message": "HTTP 404",
            "error": "",
            "created_by": "sec1326@x.test",
            "created_at": old,
            "finished_at": old,
        }
        for _ in range(20000)
    ]
    rows.append({**rows[0], "result": {"http_status": 200, "response": {"ok": True}}})
    with Session(engine) as s:
        s.execute(Job.__table__.insert(), rows)
        s.commit()
    t0 = time.perf_counter()
    first = bg.trim_old_results(force=True)
    t1 = time.perf_counter() - t0
    t0 = time.perf_counter()
    second = bg.trim_old_results(force=True)
    t2 = time.perf_counter() - t0
    with Session(engine) as s:
        kept = s.exec(select(Job).where(Job.kind == bg.KIND).order_by(Job.id.desc())).first()
    _ok(first == 1 and second == 0, f"1326 bodies trimmed: {first}, then {second}")
    _ok(kept.result == {"http_status": 200, "response_expired": True}, f"1326 {kept.result}")
    _ok(t2 < 0.2, f"1326 a pass over 20k already-trimmed rows took {t2:.2f}s")
    print(f"  1326 trim: first pass {t1:.2f}s, next pass {t2:.3f}s over 20k old rows")


def main():
    test_1249_streams_leave_half_the_pool()
    test_1247_per_principal_stream_cap()
    test_1334_per_org_long_cap()
    test_1335_disconnect_releases_tokens()
    test_1243_wait_true_is_capped_and_released()
    test_1321_ab_and_jobs_are_capped_long_holders()
    test_1242_no_json_parse_on_the_loop()
    test_1246_json_body_cap_for_writers()
    test_1320_blocking_api_work_off_the_loop()
    test_1326_trim_reads_each_row_once()
    defined = {
        n
        for n, v in globals().items()
        if n.startswith("test_") and isinstance(v, types.FunctionType)
    }
    missing = sorted(defined - set(_RAN))
    _ok(not missing, f"tests defined but not run: {missing}")
    print("SEC LOCOS4 STREAMS OK")


if __name__ == "__main__":
    main()
