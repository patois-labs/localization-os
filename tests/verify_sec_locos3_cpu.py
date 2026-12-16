"""Security regressions, 2026-12 review run 3, cpu group (resource exhaustion).
Offline; throwaway LOC_TMS_DATA_DIR; ASCII-only prints.

  1046 the CSRF check finds an urlencoded csrf_token in the raw bytes (no decoded copy of
       the whole form before the role gate) and needs a declared length within the cap.
  1066 qa.number_findings indexes target numbers by shape and value (near-linear).
  1057 the image erase ring is sampled from its border strips (O(perimeter)).
  1075 the Idempotency-Key lookup matches key and fingerprint in SQL and runs off the
       event loop.
  1078 run streams hold at most half the stream workers, at most 4 per person, and
       write keep-alives so a stream whose client left frees its worker.
  1073 a signed-in viewer keeps the anonymous body cap; a big JSON body is parsed off the
       event loop.
  1138 the Jev accounting-negative regex is linear on long whitespace runs.
  1125 llm_json.loads stops its tolerant scan at the first unclosed opener; a too-deep
       value is a JSONDecodeError, not a RecursionError.
  1122 image fit-to-box wraps each line by galloping over word counts (few measures).

Each timing test uses an input the old code took seconds on and checks it now runs in
well under that.

Run directly (python tests/verify_sec_locos3_cpu.py) or through test_verify_suites.py.
Final line: "SEC LOCOS3 CPU OK".
"""

import os
import sys
import time
import types

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos3_cpu_")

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


def _timed(fn, *a, **kw):
    t = time.perf_counter()
    out = fn(*a, **kw)
    return out, time.perf_counter() - t


def test_1046_csrf_urlencoded_no_amplified_copy():
    _ran("test_1046_csrf_urlencoded_no_amplified_copy")
    import asyncio
    import tracemalloc

    from starlette.requests import Request

    from app import config
    from app.main import _csrf_ok

    def req(body: bytes | None, length=None, header=""):
        sent = {"done": False}

        async def receive():
            if body is None:
                raise AssertionError("1046 the CSRF check read the body")
            if sent["done"]:
                return {"type": "http.disconnect"}
            sent["done"] = True
            return {"type": "http.request", "body": body, "more_body": False}

        headers = [(b"content-type", b"application/x-www-form-urlencoded")]
        if length is not None:
            headers.append((b"content-length", str(length).encode()))
        if header:
            headers.append((b"x-csrf-token", header.encode()))
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/customers/new",
            "query_string": b"",
            "headers": headers,
            "session": {"csrf": "tok-123"},
        }
        return Request(scope, receive)

    def check(body, **kw):
        kw.setdefault("length", len(body) if body is not None else None)
        return asyncio.run(_csrf_ok(req(body, **kw)))

    _ok(check(b"csrf_token=tok-123&name=a") is True, "1046 token first")
    _ok(check(b"name=a+b&csrf_token=tok%2D123&x=1") is True, "1046 token in the middle, quoted")
    _ok(check(b"name=a&csrf_token=tok-123") is True, "1046 token last")
    _ok(check(b"name=a&xcsrf_token=tok-123") is False, "1046 a suffix-named field is not it")
    _ok(check(b"name=a&csrf_token=bad") is False, "1046 a wrong token is refused")
    _ok(check(b"name=a") is False, "1046 no token is refused")
    _ok(check(None, length=None) is False, "1046 no declared length is refused unread")
    _ok(
        check(None, length=config.REQUEST_MAX_BODY_BYTES + 1) is False,
        "1046 an over-cap declared length is refused unread",
    )
    _ok(check(b"name=a", length=None, header="tok-123") is True, "1046 the header still passes")

    # 4 MiB with one astral character: parse_qs over the decoded body peaked near 13x.
    body = b"csrf_token=bad&x=" + "\U0001f600".encode() + b"a" * (4 * 1024 * 1024)
    tracemalloc.start()
    try:
        out = check(body)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    _ok(out is False, "1046 the big bad-token form is refused")
    # The cached body itself (one copy, as every route read) and nothing else.
    _ok(peak < 2 * len(body), f"1046 CSRF check peak {peak} bytes for a 4 MiB form")
    print(f"  1046 CSRF urlencoded token found in raw bytes (peak {peak // 1024} KiB) OK")


def test_1066_number_findings_near_linear():
    _ran("test_1066_number_findings_near_linear")
    from app.services import qa, quality_common

    # 1000 source numbers against 1000 non-matching target numbers took seconds (S x T
    # pairs, _shape per pair); n=2000 took over 20 s.
    _out, dt = _timed(quality_common.number_violation, "1 " * 1000, "7.5 " * 1000, "de-DE")
    _ok(dt < 1.0, f"1066 number check took {dt:.2f}s")
    # Same matches as before: lowest unused target per source token, shape first.
    f = qa.number_findings("1,234.56 and 25", "25 und 1.234,56", "de-DE", "en-US")
    _ok(f == [], f"1066 a locale re-rendering stays silent: {f}")
    f = qa.number_findings("25 items", "25.000 articulos", "es-ES", "en-US")
    _ok(f and f[0]["kind"] == "value", f"1066 a changed value is still major: {f}")
    print(f"  1066 number findings near-linear ({dt:.2f}s for 1000 x 1000) OK")


def test_1057_ring_median_is_perimeter_bound():
    _ran("test_1057_ring_median_is_perimeter_bound")
    import io

    from PIL import Image

    from app.services import image_localization as il

    # Full-frame regions on a 3000x3000 PNG: the old ring sample walked every pixel of
    # each box in Python (1.6 s per region here, about 1 s at 25 MP on a faster box).
    buf = io.BytesIO()
    Image.new("RGB", (3000, 3000), (30, 120, 200)).save(buf, format="PNG")
    regions = [
        {"id": i, "reading_order_index": i, "bbox_axis_aligned": [0, 0, 3000, 3000]}
        for i in range(3)
    ]
    texts = {str(i): "x" for i in range(3)}
    (out, flags), dt = _timed(il.compose_overlay, buf.getvalue(), regions, texts)
    _ok(len(flags) == 3 and out, "1057 every region composed")
    _ok(dt < 1.5, f"1057 3 full-frame regions took {dt:.2f}s")
    # The ring is still the band around the box: a box inset from a two-color frame
    # samples the frame color, not the interior.
    im = Image.new("RGB", (40, 40), (0, 0, 0))
    im.paste((250, 250, 250), (5, 5, 35, 35))
    _ok(il._ring_median_color(im, (8, 8, 32, 32)) == (250, 250, 250), "1057 ring color")
    _ok(il._ring_median_color(im, (3, 3, 37, 37)) == (0, 0, 0), "1057 ring color outer")
    print(f"  1057 ring median samples only the border strips ({dt:.2f}s for 3 regions) OK")


def test_1075_idempotency_lookup_indexed_and_off_loop():
    _ran("test_1075_idempotency_lookup_indexed_and_off_loop")
    import asyncio
    import json
    import threading
    from datetime import datetime

    from sqlmodel import Session

    from app.db import engine
    from app.models import Job, JobStatus
    from app.web import background_calls as bc
    from app.web import deps

    actor = "user:sec1075"
    now = datetime.utcnow()
    kept = {"http_status": 400, "ctype": "json", "body": "x" * 200}
    with Session(engine) as s:
        for i in range(20000):
            s.add(
                Job(
                    kind=bc.KIND,
                    created_by=actor,
                    created_at=now,
                    status=JobStatus.COMPLETED,
                    payload={"route": "POST /api/x", "fp": f"fp{i}", "idem": f"idem{i}"},
                    result=kept,
                )
            )
        s.commit()
    # 20,000 kept rows of one caller: the old lookup loaded every one into Python.
    (job, why), dt = _timed(bc._find, actor, "idem-new", "fp-new", True)
    _ok(job is None and why == "", "1075 a new key finds nothing")
    _ok(dt < 0.3, f"1075 a miss over 20k kept rows took {dt:.2f}s")
    (job, why), _ = _timed(bc._find, actor, "idem123", "fp123", False)
    _ok(job is not None and why == "idem" and job.payload["fp"] == "fp123", "1075 a kept key")
    (job, _why), _ = _timed(bc._find, "user:other", "idem123", "fp123", False)
    _ok(job is None, "1075 another caller never matches")

    # The lookup runs in a worker thread, not on the event loop.
    seen = []
    real_find, real_identity = bc._find, deps.api_identity

    def spy(*a, **kw):
        seen.append(threading.current_thread() is threading.main_thread())
        return real_find(*a, **kw)

    async def inner(scope, receive, send):
        hdrs = [(b"content-type", b"application/json")]
        await send({"type": "http.response.start", "status": 200, "headers": hdrs})
        await send({"type": "http.response.body", "body": b"{}"})

    bc._find = spy
    deps.api_identity = lambda request: {"kind": "user", "actor": actor, "scopes": "api"}
    try:
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/translate/text",
            "raw_path": b"/api/translate/text",
            "root_path": "",
            "query_string": b"",
            "headers": [
                (b"idempotency-key", b"sec1075-k1"),
                (b"content-type", b"application/json"),
            ],
        }
        got = {}

        async def receive():
            return {"type": "http.request", "body": json.dumps({}).encode(), "more_body": False}

        async def send(message):
            if message["type"] == "http.response.start":
                got["status"] = message["status"]

        asyncio.run(bc.BackgroundCallMiddleware(inner)(scope, receive, send))
        asyncio.run(bc.BackgroundCallMiddleware(inner)(scope, receive, send))
    finally:
        bc._find, deps.api_identity = real_find, real_identity
    _ok(got.get("status") == 200, f"1075 the call still answers: {got}")
    _ok(seen and not any(seen), f"1075 the lookup ran on the event loop thread: {seen}")
    print(f"  1075 idempotency lookup filtered in SQL, off the loop ({dt:.3f}s at 20k) OK")


def test_1078_run_streams_cannot_starve_offload():
    _ran("test_1078_run_streams_cannot_starve_offload")
    import asyncio
    import threading

    from sqlmodel import Session

    from app import config
    from app.db import engine
    from app.models import Document, Project, RunStatus, TransMode, Workflow, WorkflowRun
    from app.services import orchestrator
    from app.web import deps, streaming, workflows

    # (1) Observers hold at most half the stream workers: with 4 workers, two silent
    # observer streams leave offload_parse (uploads, engine calls, SAML, body caps) working.
    real_workers, real_wait = config.STREAM_WORKERS, config.STREAM_WAIT_S
    config.STREAM_WORKERS, config.STREAM_WAIT_S = 4, 0.3
    release = threading.Event()

    def silent():
        release.wait(10)
        yield b"x"

    async def scenario():
        statuses = []

        async def open_stream(uid):
            async def receive():
                await asyncio.sleep(30)
                return {"type": "http.disconnect"}

            async def send(message):
                if message["type"] == "http.response.start":
                    statuses.append(message["status"])

            resp = streaming.StreamingResponse(silent(), observer=True)
            # #1247: one person holds few streams; three people here, one stream each.
            scope = {"type": "http", "asgi": {"spec_version": "2.4"}, "session": {"uid": uid}}
            await resp(scope, receive, send)

        tasks = [asyncio.create_task(open_stream(uid)) for uid in (1, 2, 3)]
        await asyncio.sleep(0.8)
        try:
            parsed = await deps.offload_parse(lambda: "parsed")
        except deps.WorkerBusy:
            parsed = "busy"
        release.set()
        await asyncio.gather(*tasks)
        return statuses, parsed

    try:
        statuses, parsed = asyncio.run(scenario())
    finally:
        config.STREAM_WORKERS, config.STREAM_WAIT_S = real_workers, real_wait
    _ok(parsed == "parsed", f"1078 offload_parse got {parsed} while streams were open")
    _ok(sorted(statuses) == [200, 200, 503], f"1078 a third observer is shed: {statuses}")

    # (2) A silent run stream writes keep-alives, so a client that left is noticed.
    with Session(engine) as s:
        p = Project(name="sec1078", source_locale="en-US")
        s.add(p)
        s.commit()
        s.refresh(p)
        d = Document(project_id=p.id, filename="sec1078.txt", mode=TransMode.SEGMENTED)
        w = Workflow(name="sec1078", scope="global", source_locale="en-US", target_locale="de")
        s.add(d)
        s.add(w)
        s.commit()
        run = WorkflowRun(
            workflow_id=w.id, document_id=d.id, target_locale="de", status=RunStatus.RUNNING
        )
        s.add(run)
        s.commit()
        rid = run.id
    obs = orchestrator.observe_run(rid, poll_interval=0.05, max_seconds=5, heartbeat_s=0.3)
    got, t0 = [], time.perf_counter()
    for _run, ev in obs:
        got.append(ev)
        if ev is None:
            break
    obs.close()
    dt = time.perf_counter() - t0
    _ok(got and got[-1] is None and dt < 2.0, f"1078 no keep-alive from a silent run: {got}")

    # (3) At most RUN_STREAMS_PER_PRINCIPAL open streams per person; a closed one frees.
    counter = workflows._StreamCounter()
    n = workflows.RUN_STREAMS_PER_PRINCIPAL
    _ok(all(counter.take("user:1") for _ in range(n)), "1078 the first streams open")
    _ok(not counter.take("user:1"), "1078 one more stream for the same person is refused")
    _ok(counter.take("user:2"), "1078 another person still opens a stream")
    body = workflows._ReleasingStream((x for x in ()), lambda: counter.give("user:1"))
    body.close()
    body.close()
    _ok(counter.take("user:1") and not counter.take("user:1"), "1078 a close frees one place")
    print(f"  1078 run streams: half the workers, keep-alive ({dt:.2f}s), per-person cap OK")


def test_1073_json_body_cap_and_parse_off_loop():
    _ran("test_1073_json_body_cap_and_parse_off_loop")
    import asyncio
    import json
    import threading
    import types as _types

    from starlette.requests import Request

    from app import config
    from app.models import Role
    from app.services import apikeys, security, settings
    from app.web import api_cli_common, body_limit

    viewer = security.create_user("sec1073-v@x.test", "V", Role.VIEWER, "sec1073-pw-123456")
    writer = security.create_user("sec1073-w@x.test", "W", Role.TRANSLATOR, "sec1073-pw-123456")
    vkey = apikeys.create_key(viewer.id, "sec1073", scopes="api docs admin")[1]
    wkey = apikeys.create_key(writer.id, "sec1073", scopes="api docs")[1]

    def scope_for(key, path):
        return {
            "type": "http",
            "method": "POST",
            "path": path,
            "query_string": b"",
            "headers": [(b"x-loc-token", key.encode()), (b"content-type", b"application/json")],
        }

    async def unread():
        raise AssertionError("1073 the body was read before the admin gate")

    settings.set_many({"security_auth_required": "1"})
    settings.invalidate_cache()
    try:
        anon = config.REQUEST_MAX_ANON_BODY_BYTES
        cap_v = body_limit.body_cap(scope_for(vkey, "/api/admin/config"))
        # #1246: the upload cap stays on the base64 import routes (JSON elsewhere is 4 MiB).
        cap_w = body_limit.body_cap(scope_for(wkey, "/api/projects/1/tm/import"))
        _ok(cap_v == anon, f"1073 a viewer key keeps the anonymous cap ({cap_v})")
        _ok(cap_w >= config.REQUEST_MAX_BODY_BYTES, f"1073 a writer keeps the upload cap ({cap_w})")
    finally:
        settings.set_many({"security_auth_required": "0"})
        settings.invalidate_cache()

    # A JSON body over the inline limit is parsed in a worker thread, not on the loop.
    seen = []
    real_json = api_cli_common.json

    def loads(raw):
        seen.append(threading.current_thread() is threading.main_thread())
        return real_json.loads(raw)

    api_cli_common.json = _types.SimpleNamespace(loads=loads, dumps=real_json.dumps)
    try:
        for size in (100, api_cli_common.JSON_INLINE_MAX * 4):
            body = json.dumps({"enabled": True, "pad": "x" * size}).encode()

            async def receive(body=body):
                return {"type": "http.request", "body": body, "more_body": False}

            got = asyncio.run(api_cli_common._json(Request(scope_for(wkey, "/api/x"), receive)))
            _ok(got.get("enabled") is True, "1073 the body still parses")
    finally:
        api_cli_common.json = real_json
    _ok(seen == [True, False], f"1073 small inline, big off the loop: {seen}")
    print("  1073 viewer keeps the small body cap; admin gate first; big JSON parsed off-loop OK")


def test_1138_jev_accounting_regex_linear():
    _ran("test_1138_jev_accounting_regex_linear")
    from app.services import qe_jev_numbers, qe_jev_structural

    # "($1" plus 30,000 spaces: the old overlapping classes backtracked for seconds.
    _out, dt = _timed(qe_jev_structural.findings, "($1" + " " * 30000 + "x", "hola", "en", "es")
    _ok(dt < 1.5, f"1138 Jev structural findings took {dt:.2f}s")  # old: about 4.6 s
    rx = qe_jev_numbers._ACCOUNTING_RE
    for text, amount in (("($1,200.50)", "1,200.50"), ("( 1 200 USD )", "1 200"), ("(3  €)", "3")):
        m = rx.search(text)
        _ok(m and (m[1] or m[2]).strip() == amount, f"1138 accounting amount in {text!r}")
    _ok(rx.search("($1 x)") is None, "1138 no amount, no match")
    print(f"  1138 Jev accounting regex linear ({dt:.3f}s on a 30k space run) OK")


def test_1125_llm_json_tolerant_scan_linear():
    _ran("test_1125_llm_json_tolerant_scan_linear")
    from app.services import llm_json

    # 6,000 unclosed '{': the old scan re-matched from every opener (about 3 s).
    for text in ("{" * 6000, "Here: " + "[" * 6000):
        t0 = time.perf_counter()
        try:
            llm_json.loads(text)
            _fail("1125 an unclosed run must not parse")
        except ValueError:
            pass
        dt = time.perf_counter() - t0
        _ok(dt < 0.3, f"1125 tolerant scan of 6k unclosed openers took {dt:.2f}s")
    try:
        llm_json.loads("[" * 16000)
        _fail("1125 a too-deep array must not parse")
    except ValueError:
        pass  # was RecursionError, which callers do not catch
    got = llm_json.loads('Here is the JSON:\n```json\n{"errors": []}\n```\nThanks')
    _ok(got == {"errors": []}, f"1125 a wrapped verdict still parses: {got}")
    try:
        llm_json.loads('Reviewed tags []\n{"errors":[{"d": "x"')
        _fail("1125 a truncated payload must still fail closed")
    except ValueError:
        pass
    print(f"  1125 llm_json tolerant scan linear ({dt:.3f}s on 6k unclosed) OK")


def test_1122_image_fit_wrap_not_quadratic():
    _ran("test_1122_image_fit_wrap_not_quadratic")
    import itertools

    from app.services import image_localization as il

    # 250 one-letter words in wide boxes: the old wrap re-measured the whole line after
    # every word, at every step of the size search (about 2 s per region on a faster Linux box, 11 s
    # here for the 4000x400 box).
    text = " ".join(["a"] * 250)
    il._fit_text_to_box_cached.cache_clear()
    t0 = time.perf_counter()
    for w, h in ((4000, 400), (1000, 200)):
        fit = il.fit_text_to_box(text, w, h)
        _ok(" ".join(fit["lines"]) == text, "1122 every word is typeset")
    dt = time.perf_counter() - t0
    _ok(dt < 2.5, f"1122 two wide-box fits took {dt:.2f}s")
    font = il._load_font("a", 20)
    lines = il._wrap("the quick brown fox jumps over the lazy dog", font, 120)
    _ok(lines and all(il._line_width(font, ln) <= 120 for ln in lines), f"1122 wrap: {lines}")
    for a, b in itertools.pairwise(lines):  # greedy: the next word did not fit
        nxt = b.split(" ")[0]
        _ok(il._line_width(font, a + " " + nxt) > 120, f"1122 not greedy: {lines}")
    print(f"  1122 image fit-to-box wrap uses a few measures per line ({dt:.2f}s) OK")


def main():
    test_1046_csrf_urlencoded_no_amplified_copy()
    test_1066_number_findings_near_linear()
    test_1057_ring_median_is_perimeter_bound()
    test_1075_idempotency_lookup_indexed_and_off_loop()
    test_1078_run_streams_cannot_starve_offload()
    test_1073_json_body_cap_and_parse_off_loop()
    test_1138_jev_accounting_regex_linear()
    test_1125_llm_json_tolerant_scan_linear()
    test_1122_image_fit_wrap_not_quadratic()
    defined = {
        n
        for n, v in globals().items()
        if n.startswith("test_") and isinstance(v, types.FunctionType)
    }
    missing = sorted(defined - set(_RAN))
    _ok(not missing, f"tests defined but not run: {missing}")
    print("SEC LOCOS3 CPU OK")


if __name__ == "__main__":
    main()
