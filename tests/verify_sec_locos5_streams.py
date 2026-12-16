"""Security regressions, 2026-12 review run 5, streams group (long holders and body slots).
Offline; throwaway LOC_TMS_DATA_DIR; ASCII-only prints.

  1496 under multi-org one member holds at most half of the org's long share, so a second
       member of the same org is still admitted.
  1497 a session user's org (multi-org) is read on a worker thread, never on the event
       loop, for StreamingResponse and offload_long.
  1410 a translate-stream refused before its body started (429/503) releases its live Job
       reservation: no RUNNING row, nothing charged, the locale is free again.
  1403 the #1320 _off_loop doors (approve, add-locale, scrub-hedges, ...) are capped long
       holders: 429 over the cap.
  1489 /api/translate/text is a capped long holder.
  1405 1485 no async route runs a connector run, a remote connector call or an engine text
       call through the uncapped offload_blocking or a bare stream_slot.
  1492 the web context and style A/B forms are capped long holders, off the sync pool.
  1409 pending request bodies are counted per address bucket (an IPv6 /64 is one source)
       and under a process-wide cap below --limit-concurrency.

Run directly (python tests/verify_sec_locos5_streams.py) or through test_verify_suites.py.
Final line: "SEC LOCOS5 STREAMS OK".
"""

import ast
import os
import sys
import threading
import types
from pathlib import Path
from unittest.mock import patch

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos5_streams_")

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


def _ident(uid, org):
    return {
        "kind": "user",
        "actor": f"u{uid}",
        "user": types.SimpleNamespace(id=uid),
        "org_id": org,
    }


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


def _no_caps():
    """Every long holder refused as over its cap (429)."""
    return patch("app.web.streaming.long_caps", lambda: (0, 0))


def test_1496_member_cannot_fill_org_share():
    _ran("test_1496_member_cannot_fill_org_share")
    import asyncio

    from app.services import access
    from app.web import streaming

    release = threading.Event()

    async def scenario(per_principal):
        mine = [_scope(ident=_ident(400, 7)) for _ in range(per_principal + 1)]
        statuses, tasks = await _open_streams(mine, release)
        await asyncio.sleep(0.5)
        other, other_tasks = await _open_streams([_scope(ident=_ident(401, 7))], release)
        await asyncio.sleep(0.5)
        release.set()
        await asyncio.gather(*tasks, *other_tasks)
        return statuses, other

    with _Cfg(32, 0.3), patch.object(access, "multi_org_active", lambda: True):
        per_principal, per_org = streaming.long_caps()
        statuses, other = asyncio.run(scenario(per_principal))
    _ok(per_principal < per_org, f"1496 caps ({per_principal}, {per_org}): member = org")
    _ok(
        sorted(statuses) == [200] * per_principal + [429],
        f"1496 member A stops at its own cap: {statuses}",
    )
    _ok(other == [200], f"1496 member B of the same org still admitted: {other}")
    with _Cfg(32, 0.3):
        single = streaming.long_caps()[0]
    _ok(single == 4, f"1496 single-org per-person cap unchanged at 4, got {single}")
    print(f"  1496 caps under multi-org ({per_principal}, {per_org}): member B admitted")


def test_1497_session_org_read_off_the_loop():
    _ran("test_1497_session_org_read_off_the_loop")
    import asyncio

    from app.services import access
    from app.web import deps, streaming

    seen = []

    def fake_org(uid):
        seen.append(threading.current_thread() is threading.main_thread())
        return 3

    def one_item():
        yield b"x"

    async def scenario():
        async def receive():
            await asyncio.sleep(5)
            return {"type": "http.disconnect"}

        async def send(message):
            return None

        await streaming.StreamingResponse(one_item())(_scope(uid=500), receive, send)

        class Req:
            scope = _scope(uid=501)

        return await deps.offload_long(Req(), lambda: "done")

    with (
        _Cfg(8, 0.3),
        patch.object(access, "multi_org_active", lambda: True),
        patch.object(streaming, "_session_org", fake_org),
    ):
        out = asyncio.run(scenario())
    _ok(out == "done", f"1497 offload_long ran: {out}")
    _ok(seen == [False, False], f"1497 session org read on the event loop thread: {seen}")
    print("  1497 a session user's org is read on a worker thread for streams and offload_long")


_DOC: dict = {}


def _doc():
    """A one-segment document (auth off: the routes run as the system admin)."""
    if not _DOC:
        from sqlmodel import Session

        from app.db import engine
        from app.models import Document, Project, Segment, TransMode

        with Session(engine) as s:
            p = Project(name="sec5-streams", source_locale="en-US", target_locales=["de-DE"])
            s.add(p)
            s.commit()
            s.refresh(p)
            d = Document(project_id=p.id, filename="sec5.txt", mode=TransMode.SEGMENTED)
            s.add(d)
            s.commit()
            s.refresh(d)
            s.add(
                Segment(document_id=d.id, idx=0, source_text="Hello world", target_locale="de-DE")
            )
            s.commit()
            _DOC.update(pid=p.id, did=d.id)
    return _DOC


def test_1410_refused_stream_releases_reservation():
    _ran("test_1410_refused_stream_releases_reservation")
    from fastapi.testclient import TestClient
    from sqlmodel import Session, select

    from app.db import engine
    from app.main import app
    from app.models import Job, JobStatus
    from app.services import jobs
    from app.web.api_discovery import _active_translate_locales

    did = _doc()["did"]

    def rows():
        with Session(engine) as s:
            return [
                (j.status, jobs._charge(j.result))
                for j in s.exec(select(Job).where(Job.kind == "translate_document")).all()
                if (j.payload or {}).get("document_id") == did
            ]

    before = len(rows())
    with _no_caps():
        r = TestClient(app).post(f"/documents/{did}/translate-stream", data={"locale": "de-DE"})
    _ok(r.status_code == 429, f"1410 the refused stream answers 429: {r.status_code}")
    got = rows()[before:]
    _ok(len(got) == 1, f"1410 one reservation row was opened: {got}")
    _ok(got[0] == (JobStatus.FAILED, 0), f"1410 the refused row is released: {got}")
    busy = _active_translate_locales(did)
    _ok(not busy, f"1410 the locale stays busy after a refusal: {busy}")

    # 503 (the long half full) releases the same way.
    class _Full:
        """A long half with no free token."""

        async def acquire_on_behalf_of(self, token):
            import anyio

            await anyio.sleep(3600)

        def release_on_behalf_of(self, token):
            return None

    with _Cfg(8, 0.2), patch("app.web.streaming.observer_limiter", lambda: _Full()):
        r = TestClient(app).post(f"/documents/{did}/translate-stream", data={"locale": "de-DE"})
    _ok(r.status_code == 503, f"1410 a full long half answers 503: {r.status_code}")
    got = rows()[before + 1 :]
    _ok(got == [(JobStatus.FAILED, 0)], f"1410 the 503 row is released: {got}")

    # An admitted stream still settles through its own generator.
    r = TestClient(app).post(f"/documents/{did}/translate-stream", data={"locale": "de-DE"})
    _ok(r.status_code == 200 and '"done"' in r.text, f"1410 admitted stream: {r.status_code}")
    last = rows()[-1]
    _ok(last[0] == JobStatus.COMPLETED, f"1410 the admitted stream settled: {last}")
    print("  1410 a refused translate-stream (429 and 503) leaves no RUNNING row and no charge")


_KEYS: dict = {}


def _key(role="admin"):
    if role not in _KEYS:
        from app.services import apikeys, security

        user = security.create_user(f"sec5-{role}@x.test", role, role, "sec5-pw-1234567")
        _KEYS[role] = apikeys.create_key(user.id, f"sec5-{role}", scopes="api docs admin")[1]
    return _KEYS[role]


def test_1403_off_loop_doors_are_long_holders():
    _ran("test_1403_off_loop_doors_are_long_holders")
    from fastapi.testclient import TestClient

    from app.main import app
    from app.services import tm_module

    pid = _doc()["pid"]
    c = TestClient(app, headers={"X-Loc-Token": _key()})
    with patch.object(tm_module, "scrub_hedges", lambda *a, **k: {"matched": 0}):
        with _no_caps():
            capped = c.post("/api/tm/scrub-hedges", json={"project": pid})
        free = c.post("/api/tm/scrub-hedges", json={"project": pid})
    _ok(capped.status_code == 429, f"1403 scrub-hedges over the cap: {capped.status_code}")
    _ok(capped.json().get("code") == "too_many_streams", f"1403 body: {capped.text[:200]}")
    _ok(free.status_code == 200, f"1403 scrub-hedges under the cap: {free.status_code}")
    src = Path("app/web/api_cli_common.py").read_text(encoding="utf-8")
    _ok("return await deps.offload_long(request, work)" in src, "1403 _off_loop is not capped")
    print("  1403 _off_loop doors are capped long holders (429 over the cap)")


def test_1489_translate_text_is_long_holder():
    _ran("test_1489_translate_text_is_long_holder")
    from fastapi.testclient import TestClient

    from app.main import app

    c = TestClient(app, headers={"X-Loc-Token": _key()})
    body = {"text": "Hello", "target_locale": "de-DE", "source_locale": "en-US", "provider": "mock"}
    with _no_caps():
        r = c.post("/api/translate/text", json=body)
    _ok(r.status_code == 429, f"1489 translate/text over the cap: {r.status_code} {r.text[:200]}")
    print("  1489 /api/translate/text is a capped long holder")


# Work whose duration depends on a remote system, an engine or caller-sized input.
_LONG_TARGETS = {
    "connector_run_recorded",
    "translate_now_recorded",
    "_translate_text_blocking",
    "evaluate",
    "evaluate_rules",
    "jira_count",
    "salesforce_rediscover_fields",
    "notion_resolve_link",
    "helpscout_resolve_link",
    "wordpress_resolve_link",
    "servicenow_resolve_link",
    "register_airtable_webhook",
    "unregister_airtable_webhook",
    "check_airtable_webhook_health",
    "airtable_create_records",
    "airtable_delete_records",
    "schema_fields",
    "browse_containers_unsaved",
}


def test_1405_1485_no_long_work_on_the_uncapped_pool():
    _ran("test_1405_1485_no_long_work_on_the_uncapped_pool")
    hits = []
    for f in sorted(Path("app/web").rglob("*.py")):
        tree = ast.parse(f.read_bytes())
        for n in ast.walk(tree):
            if not isinstance(n, ast.Call) or not n.args:
                continue
            leaf = n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
            if leaf not in ("offload_blocking", "offload_parse"):
                continue
            first = n.args[0]
            target = first.attr if isinstance(first, ast.Attribute) else getattr(first, "id", "")
            if target in _LONG_TARGETS:
                hits.append(f"{f.as_posix()}:{n.lineno} {target}")
    _ok(not hits, "1405 long work on the uncapped stream pool: " + "; ".join(hits))

    # The web airtable translate-pending run is async and capped too.
    from app.web import connectors

    fn = connectors.connection_airtable_webhook_translate_pending
    import inspect

    _ok(inspect.iscoroutinefunction(fn), "1405 web airtable translate-pending is a sync route")

    # long_slot: a refusal is a 429 (over the cap) or a 503, never a run.
    import asyncio

    from app.web import deps, streaming

    async def refused():
        async with streaming.long_slot(_scope(uid=600)) as why:
            return why

    with _no_caps():
        why = asyncio.run(refused())
    _ok(why == "too_many_streams", f"1485 long_slot over the cap: {why}")
    _ok(deps.refusal_response(why).status_code == 429, "1485 refusal_response is not 429")
    with _Cfg(8, 0.3):
        why = asyncio.run(refused())
    _ok(why is None, f"1485 long_slot under the cap: {why}")
    print("  1405 1485 connector, text and meta-eval runs only on the capped long half")


def test_1405_hardening_web_connector_remote_doors():
    _ran("test_1405_hardening_web_connector_remote_doors")
    import inspect

    from fastapi.testclient import TestClient

    from app.main import app
    from app.web import connectors

    doors = {
        "connection_test": "test",
        "connection_pull": "pull",
        "connection_push": "push",
        "connection_salesforce_rediscover_fields": "salesforce/rediscover-fields",
        "connection_airtable_webhook_register": "airtable-webhook/register",
        "connection_airtable_webhook_unregister": "airtable-webhook/unregister",
        "connection_airtable_webhook_health": "airtable-webhook/health",
    }
    c = TestClient(app)
    for name, tail in doors.items():
        _ok(
            inspect.iscoroutinefunction(getattr(connectors, name)),
            f"1405 web {name} still runs inline on the sync-route pool",
        )
        with _no_caps():
            r = c.post(f"/connectors/connection/987654/{tail}", follow_redirects=False)
        _ok(r.status_code == 429, f"1405 web {tail} over the cap: {r.status_code}")
        _ok(r.json().get("code") == "too_many_streams", f"1405 web {tail} body: {r.text[:120]}")
    print("  1405 web connector remote doors: capped")


def test_1492_web_ab_forms_are_long_holders():
    _ran("test_1492_web_ab_forms_are_long_holders")
    import inspect

    from fastapi.testclient import TestClient

    from app.main import app
    from app.web import documents_document_level_context_o as docs_web

    did = _doc()["did"]
    c = TestClient(app)
    for kind in ("context", "style"):
        fn = getattr(docs_web, f"document_{kind}_ab")
        _ok(inspect.iscoroutinefunction(fn), f"1492 web {kind} A/B still a sync route")
        with _no_caps():
            r = c.post(f"/documents/{did}/{kind}-ab", data={"locale": "de-DE"})
        _ok(r.status_code == 429, f"1492 web {kind} A/B over the cap: {r.status_code}")
    print("  1492 web context and style A/B forms are capped long holders")


def test_1409_pending_bodies_bucketed_and_capped():
    _ran("test_1409_pending_bodies_bucketed_and_capped")
    import asyncio

    from app.web import body_limit

    async def body_app(scope, receive, send):
        while True:
            m = await receive()
            if m.get("type") != "http.request" or not m.get("more_body"):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    def scope(ip):
        return {
            "type": "http",
            "method": "POST",
            "path": "/auth/login",
            "raw_path": b"/auth/login",
            "root_path": "",
            "scheme": "http",
            "query_string": b"",
            "headers": [(b"content-length", b"1000"), (b"host", b"127.0.0.1")],
            "client": (ip, 40000),
            "server": ("127.0.0.1", 8000),
        }

    def stalled(gate):
        sent = [False]

        async def receive():
            if not sent[0]:
                sent[0] = True
                return {"type": "http.request", "body": b"x", "more_body": True}
            await gate.wait()
            return {"type": "http.request", "body": b"", "more_body": False}

        return receive

    async def run(mw, sc, receive):
        out = []

        async def send(m):
            if m["type"] == "http.response.start":
                out.append(m["status"])

        await mw(sc, receive, send)
        return out

    _ok(
        body_limit.PENDING_BODIES_TOTAL < 256 and body_limit.PENDING_BODIES_PER_SOURCE <= 16,
        "1409 pending caps leave no room under --limit-concurrency 256",
    )
    mw = body_limit.BodyLimitMiddleware(body_app)

    async def scenario(ips):
        gate = asyncio.Event()
        held = [asyncio.create_task(run(mw, scope(ip), stalled(gate))) for ip in ips]
        await asyncio.sleep(0.1)
        extra = await asyncio.wait_for(run(mw, scope("10.77.0.9"), stalled(asyncio.Event())), 2)
        gate.set()
        return extra, await asyncio.gather(*held)

    saved = body_limit.PENDING_BODIES_PER_SOURCE, body_limit.PENDING_BODIES_TOTAL
    try:
        # one IPv6 /64 is one source, whatever the interface ids
        body_limit.PENDING_BODIES_PER_SOURCE, body_limit.PENDING_BODIES_TOTAL = 3, 100
        gate_ips = [f"2001:db8:5:5::{i:x}" for i in range(1, 4)]

        async def v6():
            gate = asyncio.Event()
            held = [asyncio.create_task(run(mw, scope(ip), stalled(gate))) for ip in gate_ips]
            await asyncio.sleep(0.1)
            fourth = await asyncio.wait_for(
                run(mw, scope("2001:db8:5:5::ffff"), stalled(asyncio.Event())), 2
            )
            gate.set()
            return fourth, await asyncio.gather(*held)

        fourth, rest = asyncio.run(v6())
        _ok(fourth == [429], f"1409 a fourth address in the same /64 was admitted: {fourth}")
        _ok(all(r == [200] for r in rest), f"1409 held v6 bodies: {rest}")

        # the process-wide cap holds across distinct addresses
        body_limit.PENDING_BODIES_PER_SOURCE, body_limit.PENDING_BODIES_TOTAL = 16, 4
        extra, rest = asyncio.run(scenario([f"10.77.0.{i}" for i in range(1, 5)]))
        _ok(extra == [429], f"1409 a fifth pending body past the global cap: {extra}")
        _ok(all(r == [200] for r in rest), f"1409 held bodies: {rest}")
        _ok(
            not body_limit._pending_by_source and body_limit._pending_total[0] == 0,
            "1409 a pending count leaked",
        )
    finally:
        body_limit.PENDING_BODIES_PER_SOURCE, body_limit.PENDING_BODIES_TOTAL = saved
    print("  1409 pending bodies: IPv6 /64 is one source, process-wide cap below the slots")


def main():
    test_1496_member_cannot_fill_org_share()
    test_1497_session_org_read_off_the_loop()
    test_1410_refused_stream_releases_reservation()
    test_1403_off_loop_doors_are_long_holders()
    test_1489_translate_text_is_long_holder()
    test_1405_1485_no_long_work_on_the_uncapped_pool()
    test_1405_hardening_web_connector_remote_doors()
    test_1492_web_ab_forms_are_long_holders()
    test_1409_pending_bodies_bucketed_and_capped()
    defined = {
        n
        for n, v in globals().items()
        if n.startswith("test_") and isinstance(v, types.FunctionType)
    }
    missing = sorted(defined - set(_RAN))
    _ok(not missing, f"tests defined but not run: {missing}")
    print("SEC LOCOS5 STREAMS OK")


if __name__ == "__main__":
    main()
