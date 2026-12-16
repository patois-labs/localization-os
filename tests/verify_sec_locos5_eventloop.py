"""Security regressions, 2026-12 review run 5, eventloop group (blocking work and body caps).
Offline; throwaway LOC_TMS_DATA_DIR; ASCII-only prints.

  1408 a multipart Content-Type lifts the body cap only on a route that takes a file: a JSON
       body sent as multipart to /api/documents/{id}/translate gets the 4 MiB JSON cap.
  1407 a JSON body over REQUEST_MAX_JSON_BODY_BYTES (base64 import routes only) must be a
  1483 flat object of fields: a body of tiny containers is a 413 before it is built, with
       bounded memory; a real base64 body still parses like json.loads.
  1411 keys/import and the key image API parse their body through api_cli_common._loads
       (off the event loop), never json.loads inline.
  1386 a duplicate key image is refused from the raw-bytes hash before any decode, and both
       attach routes run the render in the bounded worker pool.

Run directly (python tests/verify_sec_locos5_eventloop.py) or through test_verify_suites.py.
Final line: "SEC LOCOS5 EVENTLOOP OK".
"""

import os
import sys
import types

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos5_eventloop_")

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

        user = security.create_user("sec5-w@x.test", "W", Role.TRANSLATOR, "sec5-pw-1234567")
        _KEYS["w"] = apikeys.create_key(user.id, "sec5", scopes="api docs admin keys")[1]
    return _KEYS["w"]


def _func(path, name):
    import ast
    from pathlib import Path

    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    _fail(f"{name} not found in {path}")


def _calls(node):
    import ast

    out = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            out.append(ast.unparse(sub.func))
    return out


def test_1408_multipart_cap_follows_the_route():
    _ran("test_1408_multipart_cap_follows_the_route")
    from fastapi.testclient import TestClient

    from app import config
    from app.main import app
    from app.web import body_limit

    key = _writer_key()
    mp = b"multipart/form-data; boundary=x"

    def scope(path, ctype=mp, method="POST"):
        return {
            "type": "http",
            "method": method,
            "path": path,
            "root_path": "",
            "query_string": b"",
            "headers": [(b"x-loc-token", key.encode()), (b"content-type", ctype)],
        }

    json_cap = config.REQUEST_MAX_JSON_BODY_BYTES
    upload = config.REQUEST_MAX_BODY_BYTES
    _auth_on()
    try:
        got = {
            "translate": body_limit.body_cap(scope("/api/documents/5/translate")),
            "projects": body_limit.body_cap(scope("/api/projects")),
            "upload doc": body_limit.body_cap(scope("/api/documents")),
            "tm import": body_limit.body_cap(scope("/api/projects/3/tm/import")),
            "key image api": body_limit.body_cap(scope("/api/keys/9/images")),
        }
        want = {
            "translate": json_cap,
            "projects": json_cap,
            "upload doc": upload,
            "tm import": upload,
            "key image api": upload,
        }
        _ok(got == want, f"1408 multipart caps by route: {got}")
        # Web (session) upload routes: the route decides, a File() or a hand-read file part.
        web = {
            p: body_limit._upload_route(scope(p), p)
            for p in (
                "/projects/3/keys/9/images",
                "/vendors/1/dispatches/2/return",
                "/projects/3/documents",
                "/projects/3/segments/9/comment",
                "/settings/languages",
            )
        }
        _ok(list(web.values()) == [True, True, True, False, False], f"1408 web routes: {web}")
        big = b'{"targets":["fr-FR"],"pad":[' + b"{}," * ((json_cap + 4096) // 3) + b"{}]}"
        with TestClient(app) as client:
            resp = client.post(
                "/api/documents/999999/translate",
                content=big,
                headers={"X-Loc-Token": key, "Content-Type": "multipart/form-data; boundary=x"},
            )
    finally:
        _auth_off()
    _ok(resp.status_code == 413, f"1408 a JSON body sent as multipart: {resp.status_code}")
    print(f"  1408 multipart JSON to translate: {resp.status_code}; upload routes keep {upload} B")


def test_1407_large_json_must_be_flat():
    _ran("test_1407_large_json_must_be_flat")
    import asyncio
    import base64
    import json
    import time
    import tracemalloc

    from fastapi import HTTPException
    from fastapi.testclient import TestClient

    from app import config
    from app.main import app
    from app.web import api_cli_common

    size = 6 * 1024 * 1024
    _ok(size > config.REQUEST_MAX_JSON_BODY_BYTES, "1407 the test body is over the JSON cap")
    nested = b'{"source":"en-US","target":"fr-FR","x":[' + b"[]," * (size // 3) + b"[]]}"

    tracemalloc.start()
    t0 = time.perf_counter()
    try:
        asyncio.run(api_cli_common._loads(nested))
        status = 200
    except HTTPException as exc:
        status = exc.status_code
    took = time.perf_counter() - t0
    _cur, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    _ok(status == 413, f"1407 nested big body: {status}")
    # json.loads of this body peaks near 140 MB; the flat parser stops at the first "[".
    _ok(peak < 3 * len(nested), f"1407 peak {peak} B for a {len(nested)} B body")
    _ok(took < 1.0, f"1407 refusal took {took:.2f}s")

    many = b"{" + b",".join(b'"k%d":1' % i for i in range(400_000)) + b"}"
    try:
        asyncio.run(api_cli_common._loads(many + b" " * size))
        status = 200
    except HTTPException as exc:
        status = exc.status_code
    _ok(status == 413, f"1407 a big object of many fields: {status}")

    blob = base64.b64encode(os.urandom(5 * 1024 * 1024)).decode()
    good = json.dumps({"tmx_b64": blob, "source": "en-US", "n": 1.5, "ok": True}).encode()
    _ok(len(good) > config.REQUEST_MAX_JSON_BODY_BYTES, "1407 the good body is big")
    _ok(asyncio.run(api_cli_common._loads(good)) == json.loads(good), "1407 flat body parses")

    from sqlmodel import Session

    from app.db import engine
    from app.services import content

    with Session(engine) as s:
        pid = content.project_create(s, "Sec5 tm", source_locale="en-US", target_locales="fr-FR").id
    from app.models import Role
    from app.services import apikeys, security

    admin = security.create_user("sec5-a@x.test", "A", Role.ADMIN, "sec5-pw-1234567")
    akey = apikeys.create_key(admin.id, "sec5a", scopes="api docs")[1]
    _auth_on()
    try:
        with TestClient(app) as client:
            resp = client.post(
                f"/api/projects/{pid}/tm/import",
                content=nested,
                headers={"X-Loc-Token": akey, "Content-Type": "application/json"},
            )
    finally:
        _auth_off()
    _ok(resp.status_code == 413, f"1407 tm/import nested body: {resp.status_code}")
    print(f"  1407 nested 6 MiB body: 413 in {took:.3f}s, peak {peak // 1024} KiB")


def test_1411_key_routes_parse_off_the_loop():
    _ran("test_1411_key_routes_parse_off_the_loop")
    for path, name in (
        ("app/web/keys_hub2.py", "api_keys_import"),
        ("app/web/keys.py", "api_key_image_add"),
    ):
        calls = _calls(_func(path, name))
        inline = [c for c in calls if c.endswith("json.loads") or c == "loads"]
        _ok(not inline, f"1411 {name} parses inline: {inline}")
        _ok("_loads" in calls, f"1411 {name} does not use api_cli_common._loads: {calls}")
    print("  1411 keys/import and key image API parse through _loads")


def test_1386_key_image_dedup_before_render():
    _ran("test_1386_key_image_dedup_before_render")
    import io

    from PIL import Image
    from sqlmodel import Session

    from app.db import engine
    from app.models import Project, ProjectType, StringKey
    from app.services import content, key_images
    from app.services import keys as keys_svc

    with Session(engine) as s:
        p = content.project_create(
            s,
            "Sec5 keys",
            source_locale="en-US",
            target_locales="de-DE",
            project_type=ProjectType.KEY_BASED,
        )
        project = s.get(Project, p.id)
        kid = keys_svc.create_key(s, project, "k::sec5", namespace="app", base_value="Hi").id

    buf = io.BytesIO()
    Image.new("RGB", (40, 40), (10, 20, 30)).save(buf, format="PNG")
    data = buf.getvalue()
    with Session(engine) as s:
        key_images.attach_image(s, s.get(StringKey, kid), data, uploaded_by="t")

    renders = []
    real = key_images.validate_and_render

    def counting(raw):
        renders.append(len(raw))
        return real(raw)

    key_images.validate_and_render = counting
    try:
        with Session(engine) as s:
            try:
                key_images.attach_image(s, s.get(StringKey, kid), data, uploaded_by="t")
                refused = False
            except key_images.KeyImageError:
                refused = True
    finally:
        key_images.validate_and_render = real
    _ok(refused, "1386 a duplicate image was accepted")
    _ok(renders == [], f"1386 the duplicate was rendered first: {renders}")

    for path, name in (
        ("app/web/keys_hub2.py", "key_image_add"),
        ("app/web/keys.py", "api_key_image_add"),
    ):
        node = _func(path, name)
        calls = _calls(node)
        _ok("deps.offload_blocking" in calls, f"1386 {name} does not offload: {calls}")
        _ok("key_images.attach_image" not in calls, f"1386 {name} attaches inline")
    print("  1386 duplicate refused before render; both attach routes offload")


def test_1406_idempotent_finish_off_the_loop():
    _ran("test_1406_idempotent_finish_off_the_loop")
    import asyncio
    import json
    import time
    import uuid

    from fastapi.testclient import TestClient

    from app.main import app
    from app.models import Job
    from app.web import background_calls as bc

    # The cost no longer scales with the ids a caller puts in the body: one IN query per
    # kind, and past MAX_TOUCHED_REFS the answer is released to no one (fail closed).
    ids = list(range(1, 501))
    near = {"document_ids": ids, "doc_ids": [i + 500 for i in ids], "mission_id": ids[:400]}
    t0 = time.perf_counter()
    bc._touched_projects("POST /api/workflows/1/run", None, near)
    took = time.perf_counter() - t0
    _ok(took < 0.5, f"1406 1400 ids took {took:.2f}s")
    heavy = {f"o{i}": {"document_ids": [i * 500 + j for j in ids]} for i in range(32)}
    try:
        bc._touched_projects("POST /api/workflows/1/run", None, heavy)
        over = False
    except bc.TooManyRefs:
        over = True
    _ok(over, "1406 a body naming 16000 ids is not refused")
    _ok(bc._ref_ids(["99999999999999999999", 2**40, -3, 7]) == [7], "1406 only DB-safe ids")

    jid = bc._insert("x@x.test", "POST /api/workflows/1/run", "fp", "idem-1406", False, "api")
    bc._finish(jid, 200, b'{"ok": true}', "application/json", json.dumps(heavy).encode())
    from sqlmodel import Session

    from app.db import engine

    with Session(engine) as s:
        job = s.get(Job, jid)
    _auth_on()
    try:
        _ok(bc._project_hidden({"user": object()}, job), "1406 an unrecorded answer replays")
    finally:
        _auth_off()

    # The synchronous Idempotency-Key branch runs _finish off the event loop.
    on_loop = []
    real = bc._finish

    def spy(*args, **kwargs):
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)
        return real(*args, **kwargs)

    key = _writer_key()
    bc._finish = spy
    _auth_on()
    try:
        with TestClient(app) as client:
            resp = client.post(
                "/api/workflows/1/run",
                content=json.dumps(near).encode(),
                headers={
                    "X-Loc-Token": key,
                    "Content-Type": "application/json",
                    "Idempotency-Key": uuid.uuid4().hex,
                },
            )
    finally:
        bc._finish = real
        _auth_off()
    _ok(on_loop == [False], f"1406 _finish ran on the loop: {on_loop} ({resp.status_code})")
    print(f"  1406 1400 ids resolved in {took:.3f}s; 16000 refused; _finish off the loop")


def _on_loop() -> bool:
    import asyncio

    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


def _admin_key():
    if "a" not in _KEYS:
        from app.models import Role
        from app.services import apikeys, security

        user = security.create_user("sec5-adm@x.test", "Adm", Role.ADMIN, "sec5-pw-1234567")
        _KEYS["a"] = apikeys.create_key(user.id, "sec5adm", scopes="api docs admin")[1]
    return _KEYS["a"]


def test_1404_vendor_egress_off_the_loop():
    _ran("test_1404_vendor_egress_off_the_loop")
    import ast
    import time

    from fastapi.testclient import TestClient
    from starlette.responses import JSONResponse

    from app.main import app
    from app.services import egress, vendor_return
    from app.web import api_cli_vendors

    # Every vendor client has a wall-clock budget, not only per-read timeouts. Since the
    # run-5 integration the ops group's bounded seam carries it: egress.bounded_reply_kwargs
    # (total_s, also a byte cap), and the two dispatch senders share _send_for_status.
    def _deadline_kws(path, name):
        return [
            k.arg
            for sub in ast.walk(_func(path, name))
            if isinstance(sub, ast.Call)
            and ast.unparse(sub.func).endswith(("guarded_transport_kwargs", "bounded_reply_kwargs"))
            for k in sub.keywords
        ]

    for path, name in (
        ("app/services/vendor_return.py", "poll_leg"),
        ("app/services/vendor_dispatch_hub.py", "_send_for_status"),
    ):
        kws = _deadline_kws(path, name)
        _ok("remaining" in kws or "total_s" in kws, f"1404 {name} has no total deadline: {kws}")
    for name in ("_native_send", "post_signed_message"):
        calls = {
            ast.unparse(sub.func)
            for sub in ast.walk(_func("app/services/vendor_dispatch_hub.py", name))
            if isinstance(sub, ast.Call)
        }
        _ok("_send_for_status" in calls, f"1404 {name} bypasses the bounded sender: {calls}")
    left = egress.total_deadline(0.05)
    time.sleep(0.08)
    _ok(left() == 0.0, "1404 the deadline runs out")

    seen = {}
    real_poll, real_leg = vendor_return.poll_due_legs, api_cli_vendors._leg_or_404

    def poll(*a, **k):
        seen["poll"] = _on_loop()
        return {"polled": 0, "admitted": 0, "results": []}

    def leg(s, did, org_id):
        seen[f"leg{did}"] = _on_loop()
        return None, JSONResponse({"ok": False, "error": "not found"}, status_code=404)

    vendor_return.poll_due_legs = poll
    api_cli_vendors._leg_or_404 = leg
    key = _admin_key()
    _auth_on()
    try:
        with TestClient(app) as client:
            h = {"X-Loc-Token": key, "Content-Type": "application/json"}
            client.post("/api/vendors/poll", content=b"{}", headers=h)
            for i, verb in enumerate(("approve-quote", "decline-quote", "reject-rework")):
                client.post(f"/api/vendors/dispatches/{i + 1}/{verb}", content=b"{}", headers=h)
    finally:
        vendor_return.poll_due_legs, api_cli_vendors._leg_or_404 = real_poll, real_leg
        _auth_off()
    want = {"poll": False, "leg1": False, "leg2": False, "leg3": False}
    _ok(seen == want, f"1404 vendor API work on the loop: {seen}")

    for name in (
        "vendor_dispatch_approve_quote",
        "vendor_dispatch_decline_quote",
        "vendor_dispatch_reject_rework",
    ):
        calls = _calls(_func("app/web/vendors.py", name))
        _ok("deps.offload_long" in calls, f"1404 web {name} does not offload: {calls}")
    print("  1404 vendor clients have total deadlines; API and web vendor routes off the loop")


def test_1488_vendor_return_admission_off_the_loop():
    _ran("test_1488_vendor_return_admission_off_the_loop")
    from fastapi.testclient import TestClient

    from app.main import app
    from app.services import vendor_return

    seen = {}
    real_manual, real_auth = vendor_return.admit_manual, vendor_return.authenticate_callback

    def manual(*a, **k):
        seen["manual"] = _on_loop()
        return {"ok": True}

    def auth(*a, **k):
        seen["webhook"] = _on_loop()
        raise vendor_return.ReturnAuthError("no")

    vendor_return.admit_manual = manual
    vendor_return.authenticate_callback = auth
    _auth_on()
    try:
        with TestClient(app) as client:
            client.post(
                "/api/vendors/returns",
                content=b'{"claim_token": "x", "payload": {}}',
                headers={"X-Loc-Token": _admin_key(), "Content-Type": "application/json"},
            )
            client.post("/webhooks/vendor-returns", content=b"{}")
    finally:
        vendor_return.admit_manual, vendor_return.authenticate_callback = real_manual, real_auth
        _auth_off()
    _ok(seen == {"manual": False, "webhook": False}, f"1488 return admission on the loop: {seen}")
    calls = _calls(_func("app/web/vendors.py", "vendor_dispatch_return"))
    _ok("deps.offload_long" in calls, f"1488 web return does not offload: {calls}")
    _ok("vendor_return.admit_manual" not in calls, "1488 web return admits inline")
    print("  1488 signed webhook, API and web vendor returns admit off the loop")


def test_1411_no_inline_body_json_parse():
    _ran("test_1411_no_inline_body_json_parse")
    import ast
    from pathlib import Path

    # Small, bounded parses that may stay inline: the <= 64 KiB branch of _loads itself,
    # the route's own answer, a context field capped at CONTEXT_JSON_MAX_CHARS and the
    # OAuth registration form capped at _MAX_FORM.
    allowed = {
        ("api_cli_common.py", "_loads"),
        ("api_cli_common.py", "wrapped"),
        ("api_part2.py", "api_upload_document"),
        ("mcp_oauth_as.py", "oauth_register"),
    }

    class Scan(ast.NodeVisitor):
        def __init__(self, fname):
            self.fname, self.stack, self.hits = fname, [], []

        def visit_AsyncFunctionDef(self, node):
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        def visit_FunctionDef(self, node):
            saved, self.stack = self.stack, []
            self.generic_visit(node)
            self.stack = saved

        def visit_Call(self, node):
            name = ast.unparse(node.func)
            inline = self.stack and name.split(".")[-1] == "loads" and "json" in name
            if inline and (self.fname, self.stack[-1]) not in allowed:
                self.hits.append(f"{self.fname}:{node.lineno} {self.stack[-1]}")
            self.generic_visit(node)

    hits = []
    for py in sorted(Path("app/web").glob("*.py")):
        scan = Scan(py.name)
        scan.visit(ast.parse(py.read_text(encoding="utf-8")))
        hits += scan.hits
    _ok(not hits, f"1411 json.loads inline in an async route: {hits}")
    print("  1411 no async route parses a request body with json.loads inline")


def test_1490_editor_ai_in_flight_cap():
    _ran("test_1490_editor_ai_in_flight_cap")
    from types import SimpleNamespace

    from app.web import deps

    def req(uid):
        return SimpleNamespace(scope={"type": "http", "session": {"uid": uid}, "state": {}})

    a1, a2, a3 = (deps.editor_ai_admit(req(9001)) for _ in range(3))
    other = deps.editor_ai_admit(req(9002))
    _ok(a1 is not None and a2 is not None, "1490 the first two calls are admitted")
    _ok(a3 is None, "1490 a third concurrent call from one user is admitted")
    _ok(other is not None, "1490 another user is refused")
    a1.release()
    again = deps.editor_ai_admit(req(9001))
    _ok(again is not None, "1490 a released place is not given back")
    for slot in (a2, other, again):
        slot.release()
    many = [deps.editor_ai_admit(req(9100 + i)) for i in range(deps.EDITOR_AI_TOTAL + 1)]
    _ok(many[-1] is None and all(many[:-1]), "1490 the process-wide cap does not hold")
    for slot in many[:-1]:
        slot.release()
    _ok(not deps._editor_ai_counts, f"1490 places leak: {deps._editor_ai_counts}")
    _ok(deps.editor_ai_busy_response().status_code == 429, "1490 the refusal is a 429")

    for path, name in (
        ("app/web/documents.py", "segment_alternates"),
        ("app/web/documents.py", "segment_tag_repair"),
        ("app/web/documents_document_level_context_o.py", "glossary_suggest"),
    ):
        calls = _calls(_func(path, name))
        _ok("deps.editor_ai_admit" in calls, f"1490 {name} has no in-flight cap")
    print("  1490 editor AI helpers: 2 per user, 8 per process in flight, 429 over")


def test_1552_bulk_key_routes_are_long_workers():
    _ran("test_1552_bulk_key_routes_are_long_workers")
    for name in ("api_keys_upsert", "api_keys_translate"):
        calls = _calls(_func("app/web/keys_hub2.py", name))
        _ok("deps.offload_long" in calls, f"1552 {name} has no long-work admission")


def main():
    test_1552_bulk_key_routes_are_long_workers()
    test_1408_multipart_cap_follows_the_route()
    test_1407_large_json_must_be_flat()
    test_1411_key_routes_parse_off_the_loop()
    test_1386_key_image_dedup_before_render()
    test_1406_idempotent_finish_off_the_loop()
    test_1404_vendor_egress_off_the_loop()
    test_1488_vendor_return_admission_off_the_loop()
    test_1411_no_inline_body_json_parse()
    test_1490_editor_ai_in_flight_cap()
    defined = {
        n
        for n, v in globals().items()
        if n.startswith("test_") and isinstance(v, types.FunctionType)
    }
    missing = sorted(defined - set(_RAN))
    _ok(not missing, f"tests defined but not run: {missing}")
    print("SEC LOCOS5 EVENTLOOP OK")


if __name__ == "__main__":
    main()
