"""Run 6 streams regressions. Offline, with a throwaway database."""

import ast
import asyncio
import gzip
import importlib
import inspect
import json
import os
import sys
import threading
import time
import tracemalloc
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
from tests._bootstrap import init_env

init_env("loctms_sec_locos6_streams_")
from app.db import init_db

init_db()
import httpx
from starlette.requests import Request

from app.web import deps

RAN = set()


def _node(file, name):
    tree = ast.parse((ROOT / file).read_bytes())
    return next(
        n
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name
    )


def _long_door(file, name, service):
    node = _node(file, name)
    assert isinstance(node, ast.AsyncFunctionDef), name
    calls = [n for n in ast.walk(node) if isinstance(n, ast.Call)]
    assert any(ast.unparse(c.func) == "deps.offload_long" for c in calls), name
    # A direct service call is only safe inside the nested worker function.
    for child in node.body:
        if not isinstance(child, ast.FunctionDef):
            assert not any(
                isinstance(n, ast.Call) and ast.unparse(n.func) == service for n in ast.walk(child)
            ), name


def test_1542_peer_cannot_reset_tokens():
    from app.services.providers_common import BoundedReplyTransport

    class Wire(httpx.SyncByteStream):
        def __iter__(self):
            yield gzip.compress(b"[{},\n\n{},\n\n{},\n\n{}]")

    for cap, streaming, status in ((4, False, 200), (6, False, 200), (4, True, 400)):

        def reply(request, status=status):
            return httpx.Response(
                status,
                headers={"content-type": "text/event-stream", "content-encoding": "gzip"},
                stream=Wire(),
            )

        with httpx.Client(
            transport=BoundedReplyTransport(
                httpx.MockTransport(reply), lambda: 10, max_tokens=cap, per_event=streaming
            )
        ) as client:
            try:
                client.get("https://engine.test").json()
            except RuntimeError as exc:
                assert "JSON values" in str(exc)
            else:
                raise AssertionError("peer reset the whole-document count")


def test_1548_anonymous_reserve_and_fresh_login():
    from app.web import body_limit as b

    async def scenario():
        gate = asyncio.Event()

        async def app(scope, receive, send):
            await receive()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        async def call(ip, *, signed=False, stalled=False):
            scope = {
                "type": "http",
                "path": "/auth/login",
                "method": "POST",
                "headers": [(b"content-length", b"1")],
                "client": (ip, 1),
                "session": {"uid": 99} if signed else {},
            }

            async def receive():
                if stalled:
                    await gate.wait()
                return {"type": "http.request", "body": b"x", "more_body": False}

            result = []

            async def send(msg):
                if msg["type"] == "http.response.start":
                    result.append(msg["status"])

            await b.BodyLimitMiddleware(app)(scope, receive, send)
            return result[0]

        tasks = [asyncio.create_task(call(f"192.0.2.{i}", stalled=True)) for i in range(8)]
        await asyncio.sleep(0.1)
        try:
            assert b._pending_total[0] <= 4, "anonymous bodies consumed the reserve"
            assert await call("198.51.100.1", signed=True) == 200
            assert await call("198.51.100.2") == 200
        finally:
            gate.set()
            await asyncio.gather(*tasks)
        assert b._pending_total[0] == b._pending_anonymous[0] == 0

    with patch.object(b, "PENDING_BODIES_ANONYMOUS", 4), patch.object(b, "PENDING_BODIES_TOTAL", 8):
        asyncio.run(scenario())


def test_1548_claimed_identity_is_verified():
    """An Authorization header or cookie is only a claim: stalled bodies that claim an
    identity they do not have stay in the anonymous share, and a verified caller still
    gets a pending-body place from the reserve for a body that is still arriving."""
    from app.web import body_limit as b

    async def scenario():
        gate = asyncio.Event()

        async def app(scope, receive, send):
            await receive()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        async def call(ip, headers, *, stalled=False):
            scope = {
                "type": "http",
                "path": "/api/projects/1/keys",
                "method": "POST",
                "headers": [(b"content-length", b"1"), *headers],
                "client": (ip, 1),
                "session": {},
            }

            async def receive():
                if stalled:
                    await gate.wait()
                return {"type": "http.request", "body": b"x", "more_body": False}

            result = []

            async def send(msg):
                if msg["type"] == "http.response.start":
                    result.append(msg["status"])

            await b.BodyLimitMiddleware(app)(scope, receive, send)
            return result[0]

        spoof = [(b"authorization", b"Bearer junk")]
        tasks = [asyncio.create_task(call(f"192.0.2.{i}", spoof, stalled=True)) for i in range(8)]
        await asyncio.sleep(0.2)
        try:
            assert b._pending_total[0] <= 4, "unverified claims consumed the reserve"
            real = [(b"x-loc-token", b"lsu_valid")]
            verified = asyncio.create_task(call("198.51.100.1", real, stalled=True))
            await asyncio.sleep(0.2)
            assert b._pending_total[0] == 5, "a verified caller got no reserved place"
        finally:
            gate.set()
            await asyncio.gather(*tasks)
        assert await verified == 200
        assert b._pending_total[0] == b._pending_anonymous[0] == 0

    def signed_in(scope, path):
        return dict(scope["headers"]).get(b"x-loc-token") == b"lsu_valid"

    with (
        patch.object(b, "PENDING_BODIES_ANONYMOUS", 4),
        patch.object(b, "PENDING_BODIES_TOTAL", 8),
        patch.object(b, "_signed_in", signed_in),
    ):
        asyncio.run(scenario())


def test_1551_1616_images_use_long_admission():
    for name, service in [
        ("images_upload", "il.ingest_image"),
        ("api_images_upload", "il.ingest_image"),
        ("api_image_translate", "il.translate_image"),
        ("image_translate", "il.translate_image"),
    ]:
        _long_door("app/web/images.py", name, service)


def test_1552_bulk_keys_cap_and_event_loop():
    m = importlib.import_module("app.web.keys_hub2")
    from app import config

    async def scenario():
        rows = [{"name": f"k{i}"} for i in range(2000)]
        threads = []

        def create(*args, **kwargs):
            threads.append(threading.get_ident())
            time.sleep(0.0002)
            return SimpleNamespace(id=len(threads))

        with ExitStack() as stack:
            for name, value in {
                "_api_flag_block": None,
                "_api_gate": ({"actor": "test"}, None),
                "_api_write_block": None,
                "_api_project": (SimpleNamespace(id=1), None),
                "_api_sees_hidden_keys": True,
                "_api_scope": {},
            }.items():
                stack.enter_context(patch.object(m, name, return_value=value))
            stack.enter_context(
                patch.object(m.connected_projects, "is_connected", return_value=False)
            )
            stack.enter_context(
                patch.object(m, "_json_body", AsyncMock(return_value={"keys": rows}))
            )
            stack.enter_context(
                patch.object(m.keys_svc, "active_locales", return_value=["fr", "de"])
            )
            stack.enter_context(patch.object(m.keys_svc, "get_key", return_value=None))
            stack.enter_context(patch.object(m.keys_svc, "create_key", side_effect=create))
            request = Request({"type": "http", "headers": [], "session": {"uid": 1}})
            with patch.object(config, "MAX_DOCUMENT_ROWS", 3999):
                response = await m.api_keys_upsert(1, request, None)
                assert response.status_code == 413
                assert not threads
            with patch.object(config, "MAX_DOCUMENT_ROWS", 10000):
                loop_thread = threading.get_ident()
                gaps = []
                done = False

                async def ticker():
                    last = time.perf_counter()
                    while not done:
                        await asyncio.sleep(0.02)
                        now = time.perf_counter()
                        gaps.append(now - last)
                        last = now

                tick = asyncio.create_task(ticker())
                await asyncio.sleep(0)
                try:
                    response = await m.api_keys_upsert(1, request, None)
                finally:
                    done = True
                    await tick
                assert response.status_code == 200
                assert len(threads) == 2000 and loop_thread not in threads
                assert max(gaps) < 0.1, max(gaps)

    asyncio.run(scenario())
    _long_door("app/web/keys_hub2.py", "api_keys_translate", "keys_svc.launch_translation")


def test_1558_pdf_releases_before_ocr_and_bounds_phase():
    from app.filters import pdf_filter as p
    from app.filters.base import InputLimitError

    held = threading.Semaphore(1)

    class Backend:
        npages = 2

        def __init__(self, data):
            assert held.acquire(blocking=False)
            self.closed = False

        def preflight(self, *args):
            return {"objs": 0, "text": "", "w": 20, "h": 20}

        def extract(self, *args):
            return {"text": ""}, b"png"

        def close(self):
            if not self.closed:
                held.release()
                self.closed = True

    calls = []

    def ocr(*args, **kwargs):
        other = Backend(b"")
        other.close()
        calls.append(kwargs["timeout_s"])
        time.sleep(0.02)
        return "recognized text"

    with patch.object(p, "_open_backend", Backend), patch.object(p.ocr, "ocr_image", ocr):
        assert len(p.PdfFilter().parse(b"pdf").units) == 2
        assert calls[1] < calls[0]
        with patch.object(p, "PDF_OCR_TOTAL_S", 0.01):
            try:
                p.PdfFilter().parse(b"pdf")
            except InputLimitError:
                pass
            else:
                raise AssertionError("OCR exceeded its phase budget")


def test_1594_unknown_encoding_is_transport_failure():
    from app.services.providers_common import BoundedReplyTransport

    transport = BoundedReplyTransport(
        httpx.MockTransport(
            lambda request: httpx.Response(200, headers={"content-encoding": "br"})
        ),
        lambda: 10,
    )
    with httpx.Client(transport=transport) as client:
        try:
            client.post("https://vendor.test")
        except httpx.DecodingError:
            pass
        else:
            raise AssertionError("unsupported encoding did not become an HTTP error")


def test_1601_generator_close_cancels_queued_work():
    # Execute the actual fanout block with controlled work and emission, without an engine.
    from concurrent.futures import ThreadPoolExecutor, as_completed

    from app.services import ai_optout

    node = _node("app/services/translate_hub2.py", "_pretranslate_stream_impl")
    branch = next(
        n
        for n in ast.walk(node)
        if isinstance(n, ast.If) and ast.unparse(n.test) == "pending and fb is None"
    )
    body = ast.unparse(branch)
    scope = {
        "ThreadPoolExecutor": ThreadPoolExecutor,
        "as_completed": as_completed,
        "_mt_workers": lambda: 2,
        "pending": list(range(40)),
        "fb": None,
    }
    calls, saved = [], []

    def run(item):
        calls.append(item)
        time.sleep(0.02)
        return item

    scope.update(_run_item=run, _emit=lambda item, result: saved.append(item))
    exec("def stream():\n" + "\n".join("    " + line for line in body.splitlines()), scope)
    with patch.object(ai_optout, "submit", side_effect=lambda pool, fn, arg: pool.submit(fn, arg)):
        gen = scope["stream"]()
        next(gen)
        next(gen)
        gen.close()
    assert len(calls) <= 5, calls
    assert set(saved) == set(calls), (saved, calls)


def test_1604_local_test_has_probe_deadline():
    from app.services import providers_common as common
    from app.services import providers_part2 as p2
    from app.services import providers_part3 as p3

    source = _node("app/services/providers_part3.py", "local_complete")
    call = next(
        n
        for n in ast.walk(source)
        if isinstance(n, ast.Call) and ast.unparse(n.func) == "_local_client"
    )
    kw = {k.arg: k.value for k in call.keywords}
    assert ast.unparse(kw["total_s"]) == "ENGINE_PROBE_TOTAL_S"
    assert p3.ENGINE_PROBE_TOTAL_S == common.ENGINE_PROBE_TOTAL_S
    with patch.object(
        p2, "local_engine_client_kwargs", wraps=common.local_engine_client_kwargs
    ) as build:
        client = p2._local_client(
            "https://engine.test/v1",
            "dummy",
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})),
            total_s=common.ENGINE_PROBE_TOTAL_S,
            max_tokens=common.ENGINE_LIST_MAX_TOKENS,
        )
        client.close()
        assert build.call_args.kwargs["total_s"] == common.ENGINE_PROBE_TOTAL_S


def test_1605_judge_try_admission_across_engines():
    from app.services import jev_inspector as j
    from app.services import ratelimit

    with patch.object(ratelimit, "check", return_value=(True, 0)), ExitStack() as stack:
        for i in range(4):
            stack.enter_context(
                j._try_slot(
                    SimpleNamespace(id=900 + i), SimpleNamespace(priced=False), f"caller{i}", 1
                )
            )
        try:
            with j._try_slot(SimpleNamespace(id=905), SimpleNamespace(priced=False), "fifth", 1):
                raise AssertionError("one org exceeded its Try share")
        except j.TryBusy:
            pass
    assert not j._TRY_COUNTS
    _long_door("app/web/admin_jev.py", "setup_ai_engine_inspect_try", "jev_inspector.try_it")


def test_1607_astral_upload_refused_before_widening():
    from app.web.api_cli_common import UploadJsonShapeError, _loads_flat

    big = b"A" * (5 * 1024 * 1024)
    # A raw astral character, and the same character as a \u escape pair (an ASCII body),
    # in the large value: refused before the value is built at four bytes a character.
    for tail in ("\U0001f600".encode(), b"\\ud83d\\ude00"):
        raw = b'{"data_b64":"' + big + tail + b'"}'
        tracemalloc.start()
        try:
            try:
                _loads_flat(raw)
            except UploadJsonShapeError:
                pass
            else:
                raise AssertionError("large value widened by a non-Latin-1 character")
            assert tracemalloc.get_traced_memory()[1] < len(raw) * 2.5
        finally:
            tracemalloc.stop()
    # A non-Latin file name next to a large base64 value (httpx sends it unescaped) still
    # parses, and the body text stays one byte a character.
    name = "глоссарий\U0001f600.csv"
    raw = json.dumps({"data_b64": big.decode(), "filename": name}, ensure_ascii=False).encode()
    tracemalloc.start()
    try:
        assert _loads_flat(raw) == {"data_b64": big.decode(), "filename": name}
        assert tracemalloc.get_traced_memory()[1] < len(raw) * 2.5
    finally:
        tracemalloc.stop()


def test_1611_disabled_webhook_pays_dummy_work():
    from app.services import connectors
    from app.services.connectors import store
    from app.services.connectors import webhooks as w

    results = []
    for conn in (None, SimpleNamespace(kind="jira", org_id=1)):
        with (
            patch.object(store, "get", return_value=conn),
            patch.object(store, "dec_secret") as dec,
            patch.object(connectors, "kind_enabled", return_value=False),
            patch.object(w.access, "org_active", return_value=True) as active,
            patch.object(w, "_dummy_encrypted_token", return_value="dummy"),
            patch.object(w.hmac, "new", wraps=w.hmac.new) as mac,
        ):
            result = w.handle_intake(999, b"body", {}, enqueue=lambda *args: None)
            assert dec.call_count == mac.call_count == active.call_count == 1
            results.append(result.as_dict())
    assert results[0] == results[1]


def test_1612_unadmitted_session_and_revocation():
    from sqlmodel import Session

    from app import config
    from app.db import engine
    from app.kernel import security
    from app.models import Role, User
    from app.web import auth_mfa as a
    from app.web import body_limit as b

    request = Request(
        {"type": "http", "method": "GET", "path": "/", "headers": [], "session": {"uid": 1}}
    )
    with Session(engine) as session:
        user = User(email="streams6@example.test", name="Streams", role=Role.TRANSLATOR)
        session.add(user)
        session.commit()
        session.refresh(user)
        session.expunge(user)
    security.login(request, user)
    original_cookie = dict(request.session)
    with (
        patch.object(security, "auth_required", return_value=True),
        patch.object(a.mfa, "required_for", return_value=True),
        patch.object(a.audit, "log"),
        patch.object(a, "_ip", return_value=""),
    ):
        assert security.session_user(request) is not None
        assert not b._signed_in(request.scope, "/images/upload")
        request.scope["path"] = "/images/upload"
        assert b.body_cap(request.scope) == config.REQUEST_MAX_ANON_BODY_BYTES
        a.end_unverified_session(request, user, "/")
        assert not request.session
        request.scope["session"] = original_cookie
        assert security.session_user(request) is None, "the ended cookie was replayable"


def test_1613_tmx_form_fields_are_small():
    from starlette.exceptions import HTTPException

    async def scenario():
        chunk = b"x" * 65536

        async def receive():
            return {"type": "http.request", "body": chunk, "more_body": True}

        request = Request(
            {
                "type": "http",
                "headers": [(b"content-type", b"multipart/form-data; boundary=test")],
                "app": object(),
            },
            receive,
        )

        async def stream():
            yield b'--test\r\nContent-Disposition: form-data; name="large"\r\n\r\n'
            for _ in range(16):
                yield chunk
            yield b"\r\n--test--\r\n"

        request.stream = stream
        try:
            async for _form in deps.tmx_form(request):
                raise AssertionError("large resident field accepted")
        except HTTPException as exc:
            assert exc.status_code == 400

    tracemalloc.start()
    try:
        asyncio.run(scenario())
        assert tracemalloc.get_traced_memory()[1] < 2 * 1024 * 1024
    finally:
        tracemalloc.stop()
    node = _node("app/web/api_cli_projects_2.py", "_api_tm_import_background")
    assert "max_part_size=64 * 1024" in ast.unparse(node)
    web = ast.unparse(_node("app/web/projects_glossary.py", "tm_import"))
    # the capped form is read only after the ring check (a foreign project is 404 first)
    assert "tmx_form(request)" in web, web
    assert web.index("_visibility_block") < web.index("tmx_form(request)"), web


def test_1619_base64_decode_off_loop():
    from app.web import api_cli_common as c

    loop_thread = threading.get_ident()
    threads = []

    def decode(raw):
        threads.append(threading.get_ident())
        return b"decoded"

    with patch.object(c.base64, "b64decode", decode):
        assert asyncio.run(c._b64("eA==")) == b"decoded"
        assert asyncio.run(c._b64(["eA=="])) is None
    assert threads and loop_thread not in threads
    for file, name in [
        ("keys_hub2", "api_keys_import"),
        ("keys", "api_key_image_attach"),
        ("api_cli_customers", "api_customer_pairs_import"),
    ]:
        # Every direct base64 decode in these handlers must have been removed.
        source = (ROOT / f"app/web/{file}.py").read_text(encoding="utf-8")
        assert "data = base64.b64decode(" not in source, name
    # The admin SRX validate/upload twins decode through the bounded pool too.
    for name in ("api_srx_validate", "api_srx_upload"):
        body = ast.unparse(_node("app/web/api_cli_admin_1.py", name))
        assert "await deps.offload_parse(_decode_b64" in body, name
        assert "= _decode_b64(" not in body, name


def test_1627_duplicate_returns_refused_before_pass():
    from app.services import vendor_return_hub as v

    started, release = threading.Event(), threading.Event()
    calls = []

    def work(*args, **kwargs):
        calls.append(1)
        started.set()
        assert release.wait(3)
        return {}

    leg = SimpleNamespace(id=777)
    with patch.object(v, "_admit_return", work):
        thread = threading.Thread(target=v.admit_return, args=(None, leg, {}))
        thread.start()
        assert started.wait(2)
        try:
            for _ in range(7):
                try:
                    v.admit_return(None, leg, {})
                except v.ReturnStateError:
                    pass
                else:
                    raise AssertionError("duplicate entered expensive work")
        finally:
            release.set()
            thread.join()
    assert len(calls) == 1 and not v._ADMITTING
    node = _node("app/web/api_discovery_common.py", "vendor_return_callback")
    assert "long_hold(holder, org)" in ast.unparse(node)


def main():
    tests = [v for n, v in globals().items() if n.startswith("test_") and inspect.isfunction(v)]
    failures = []
    for test in tests:
        try:
            test()
            print("PASS", test.__name__)
        except Exception as exc:
            failures.append(test.__name__)
            print("FAIL", test.__name__, ascii(str(exc)))
        finally:
            RAN.add(test.__name__)
    assert {
        n for n, v in globals().items() if n.startswith("test_") and inspect.isfunction(v)
    } == RAN
    assert not failures, failures
    print("SEC LOCOS6 STREAMS OK")


if __name__ == "__main__":
    main()
