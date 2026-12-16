"""Security round locos4, auth group: offline regressions.

  #1236  the SMTP relay (smtp_host/port/tls/user/password) and app_base_url are host-only
         over /api even with confirm; a write that moves smtp_host or smtp_port clears the
         stored smtp_password unless the same write supplies one.
  #1241  without remote_admin_enabled an admin-scope key cannot hand out an administrator
         account (create or invite role admin, promote to admin, reset an admin's password
         or two-step sign-in), so it cannot reach the Security page's identity anchors.
  #1244  POST /api/apikeys/issue never mints a key with a scope the calling key lacks, or
         one that outlives the calling key's expiry.
  #1250  a request body that stalls is answered 408 within the read deadline, and one
         source may hold only a bounded number of incomplete bodies (429 beyond that).
  #1323  POST /api/users/{uid}/unlock needs the admin scope; a docs key changes nothing.
  #1324  the OIDC and connector OAuth callbacks name only standard OAuth/OIDC error codes.
  #1329/#1337  /reports/run?kind=, /search?group= and /workflows/{id}/plan?locale= refuse
         without quoting the request value.
  #1333  Trados package, SDLTM and glossary CSV refusals never quote free text from the file.
  #1349  with the login wall on, an anonymous request for a switched-off feature's page gets
         the same sign-in 303 as any other page (no 404 that maps the switches).
  #1318  on a published loopback install with the wall on, the Security page cannot clear
         app_base_url, so a second save cannot switch the wall off.
  #1304  the SCIM token cannot turn a disabled local-password account (an admin included)
         back on; SCIM-provisioned passwordless accounts keep their lifecycle.
  #1295  the shared overflow login-throttle buckets are keyed with the install secret, so
         names colliding with a target's bucket cannot be computed offline.
  #1338  the nginx sample tells host-nginx operators to trust the compose bridge gateway.

Run standalone: python tests/verify_sec_locos4_auth.py  ->  prints "SEC LOCOS4 AUTH OK".
"""

import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos4_auth_")

import logging

for _n in ("httpx", "httpcore"):
    logging.getLogger(_n).setLevel(logging.WARNING)

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.db import engine, init_db
from app.main import app
from app.models import Role, User
from app.services import apikeys, security, settings
from tests._csrf import session_data

_RAN: set[str] = set()
ADMIN = "admin@sec4auth.test"
ADMIN_PW = "granite meadow falcon 2026"  # pregate: allow-secret throwaway fixture login


def _user(email: str) -> User:
    with Session(engine) as s:
        return s.exec(select(User).where(User.email == email)).first()


def _csrf(c) -> str:
    tok = session_data(c).get("csrf")
    if not tok:
        c.get("/auth/login")
        tok = session_data(c).get("csrf") or ""
    assert tok, "no CSRF token"
    return tok


def _reset_lockout() -> None:
    security._failures.clear()
    security._locked_until.clear()


def _login(email: str = ADMIN, pw: str = ADMIN_PW):
    _reset_lockout()
    c = TestClient(app)
    c.get("/auth/login")
    r = c.post(
        "/auth/login",
        data={"email": email, "password": pw, "next": "/", "csrf_token": _csrf(c)},
        follow_redirects=False,
    )
    return c, r


def _key(email: str = ADMIN, scopes: str = "api docs admin") -> dict:
    _row, raw = apikeys.create_key(_user(email).id, "sec4-auth", scopes=scopes)
    return {"X-Loc-Token": raw}


# --- #1236 ---------------------------------------------------------------------------------
def test_smtp_relay_host_only():
    _RAN.add("test_smtp_relay_host_only")
    settings.set_many(
        {
            "remote_admin_enabled": "1",
            "smtp_host": "smtp.corp.test",
            "smtp_port": "587",
            "smtp_user": "relay@corp.test",
            "smtp_tls": "1",
        }
    )
    settings.set_secret("smtp_password", "HOST-SMTP-SECRET-123")
    settings.invalidate_cache()
    watched = ("smtp_host", "smtp_port", "smtp_user", "smtp_tls", "app_base_url")
    before = {k: settings.get(k) for k in watched}
    hdr, api = _key(), TestClient(app)
    cases = [
        ("/api/admin/smtp", {"smtp_host": "attacker.example", "confirm": True}),
        ("/api/admin/smtp", {"smtp_port": "2525", "confirm": True}),
        ("/api/admin/smtp", {"smtp_tls": "0", "confirm": True}),
        ("/api/admin/smtp", {"smtp_user": "x@attacker.example", "confirm": True}),
        ("/api/admin/smtp", {"smtp_password": "attacker-pass", "confirm": True}),
    ]
    for key in (*watched, "smtp_password"):
        cases.append(("/api/admin/config", {"settings": {key: "x"}, "confirm": True}))
    cases.append(
        (
            "/api/admin/config",
            {"settings": {"app_base_url": "https://attacker.example"}, "confirm": True},
        )
    )
    for path, body in cases:
        r = api.post(path, headers=hdr, json=body)
        assert r.status_code == 400, (path, body, r.status_code, r.text[:200])
        assert "LOCAL-ONLY" in r.json().get("error", ""), (path, r.text[:200])
    settings.invalidate_cache()
    assert {k: settings.get(k) for k in watched} == before, "a relay write landed"
    assert settings.read_secret_setting("smtp_password") == "HOST-SMTP-SECRET-123"
    # the sender address stays writable here
    r = api.post("/api/admin/smtp", headers=hdr, json={"smtp_from": "tms@corp.test"})
    assert r.status_code == 200 and settings.get("smtp_from") == "tms@corp.test", r.text[:200]
    # defence in depth: a host write that moves the relay without a password clears it
    settings.set_many({"smtp_host": "smtp.other.test"})
    settings.invalidate_cache()
    assert not settings.read_secret_setting("smtp_password"), "the password followed the host"
    settings.set_secret("smtp_password", "HOST-SMTP-SECRET-123")
    settings.set_many({"smtp_port": "465"})
    settings.invalidate_cache()
    assert not settings.read_secret_setting("smtp_password"), "the password followed the port"
    # ... a write that keeps the destination, or supplies its own password, keeps it
    settings.set_secret("smtp_password", "HOST-SMTP-SECRET-123")
    settings.set_many({"smtp_host": "smtp.other.test", "smtp_user": "relay2@corp.test"})
    settings.invalidate_cache()
    assert settings.read_secret_setting("smtp_password") == "HOST-SMTP-SECRET-123"
    settings.set_many({"remote_admin_enabled": "0"})
    print("  #1236 SMTP relay and app_base_url refused over /api; a move clears the password: ok")


# --- #1241 ---------------------------------------------------------------------------------
def test_admin_key_cannot_hand_out_admin_accounts():
    _RAN.add("test_admin_key_cannot_hand_out_admin_accounts")
    settings.set_many({"remote_admin_enabled": "0"})
    settings.invalidate_cache()
    hdr, api = _key(), TestClient(app)
    other = security.create_user("other.admin@sec4auth.test", "O", Role.ADMIN, ADMIN_PW)
    plain = security.create_user("plain@sec4auth.test", "P", Role.TRANSLATOR, ADMIN_PW)
    evil_pw = "attacker chosen passphrase 77"  # pregate: allow-secret throwaway fixture
    cases = [
        (
            "post",
            "/api/users",
            {"email": "evil@sec4auth.test", "role": "admin", "password": evil_pw},
        ),
        ("post", "/api/users/invite", {"email": "evil2@sec4auth.test", "role": "admin"}),
        ("post", f"/api/users/{plain.id}/role", {"role": "admin"}),
        ("post", f"/api/users/{other.id}/reset-password", {"password": evil_pw}),
        ("delete", f"/api/users/{other.id}/mfa", None),
    ]
    for method, path, body in cases:
        kw = {"headers": hdr}
        if body is not None:
            kw["json"] = body
        r = getattr(api, method)(path, **kw)
        assert r.status_code == 404, (path, r.status_code, r.text[:200])
    assert security.get_by_email("evil@sec4auth.test") is None
    assert _user("plain@sec4auth.test").role == Role.TRANSLATOR
    c, r = _login("other.admin@sec4auth.test", evil_pw)
    assert not session_data(c).get("uid"), "the reset password signed in"
    # non-admin grants keep working with the admin scope
    r = api.post(
        "/api/users", headers=hdr, json={"email": "tr@sec4auth.test", "role": "translator"}
    )
    assert r.status_code == 200, r.text[:200]
    r = api.post(f"/api/users/{plain.id}/reset-password", headers=hdr, json={"password": evil_pw})
    assert r.status_code == 200, r.text[:200]
    # with remote administration turned on at the host, the admin grant is allowed
    settings.set_many({"remote_admin_enabled": "1"})
    r = api.post(f"/api/users/{plain.id}/role", headers=hdr, json={"role": "admin"})
    assert r.status_code == 200, r.text[:200]
    settings.set_many({"remote_admin_enabled": "0"})
    print("  #1241 an admin key without remote admin cannot hand out an admin account: ok")


# --- #1244 ---------------------------------------------------------------------------------
def test_minted_key_never_exceeds_its_parent():
    _RAN.add("test_minted_key_never_exceeds_its_parent")
    from datetime import datetime, timedelta

    uid = _user(ADMIN).id
    _parent_row, parent = apikeys.create_key(
        uid, "short-lived", scopes="api docs", expires_at=datetime.utcnow() + timedelta(days=1)
    )
    hdr, api = {"X-Loc-Token": parent}, TestClient(app)
    n_before = len(apikeys.list_keys(uid))
    r = api.post("/api/apikeys/issue", headers=hdr, json={"name": "child", "scopes": "docs keys"})
    assert r.status_code == 403 and "keys" in r.json()["error"], (r.status_code, r.text[:200])
    r = api.post("/api/apikeys/issue", headers=hdr, json={"name": "child", "scopes": "docs"})
    assert r.status_code == 400 and "expire" in r.json()["error"], (r.status_code, r.text[:200])
    r = api.post(
        "/api/apikeys/issue",
        headers=hdr,
        json={"name": "child", "scopes": "docs", "expires_in_days": 30},
    )
    assert r.status_code == 400, (r.status_code, r.text[:200])
    assert len(apikeys.list_keys(uid)) == n_before, "a refused mint created a key"
    # no expiry from an expiring parent, even for a narrower child
    r = api.post("/api/apikeys/issue", headers=hdr, json={"name": "ok", "scopes": "api"})
    assert r.status_code == 400, r.text[:200]
    # a narrower child from a parent without expiry is still allowed
    _row, forever = apikeys.create_key(uid, "no-expiry", scopes="api docs")
    r = api.post(
        "/api/apikeys/issue",
        headers={"X-Loc-Token": forever},
        json={"name": "ok", "scopes": "docs"},
    )
    assert r.status_code == 200, r.text[:200]
    r = api.post(
        "/api/apikeys/issue",
        headers={"X-Loc-Token": forever},
        json={"name": "wider", "scopes": "docs keys"},
    )
    assert r.status_code == 403, r.text[:200]
    print("  #1244 a key minted over /api never has wider scopes or a later expiry: ok")


# --- #1250 ---------------------------------------------------------------------------------
def test_slow_body_times_out_and_is_bounded_per_source():
    _RAN.add("test_slow_body_times_out_and_is_bounded_per_source")
    import asyncio
    import time

    from app.web import body_limit

    async def body_app(scope, receive, send):
        while True:  # read the whole body, like the CSRF check on a form POST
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

    def stalled_receive(gate):
        sent = [False]

        async def receive():
            if not sent[0]:
                sent[0] = True
                return {"type": "http.request", "body": b"x", "more_body": True}
            await gate.wait()  # one byte, then silence
            return {"type": "http.request", "body": b"", "more_body": False}

        return receive

    async def run(mw, sc, receive):
        out = []

        async def send(m):
            if m["type"] == "http.response.start":
                out.append(m["status"])

        await mw(sc, receive, send)
        return out

    saved = (
        getattr(body_limit, "BODY_IDLE_SECONDS", None),
        getattr(body_limit, "BODY_GRACE_SECONDS", None),
    )
    saved_cap = getattr(body_limit, "PENDING_BODIES_PER_SOURCE", None)
    body_limit.BODY_IDLE_SECONDS, body_limit.BODY_GRACE_SECONDS = 0.3, 0.6
    mw = body_limit.BodyLimitMiddleware(body_app)
    try:

        async def slow_case():
            gate = asyncio.Event()
            t0 = time.monotonic()
            got = await asyncio.wait_for(run(mw, scope("10.9.9.1"), stalled_receive(gate)), 5)
            return got, time.monotonic() - t0

        try:
            got, took = asyncio.run(slow_case())
        except TimeoutError:
            raise AssertionError(
                "a one-byte body held the request open (no read deadline)"
            ) from None
        assert got == [408], got
        assert took < 2, took
        assert not getattr(body_limit, "_pending_by_source", {}), "a pending count leaked"

        body_limit.PENDING_BODIES_PER_SOURCE = 2
        body_limit.BODY_IDLE_SECONDS, body_limit.BODY_GRACE_SECONDS = 30.0, 60.0

        async def per_source():
            gate = asyncio.Event()
            held = [
                asyncio.create_task(run(mw, scope("10.9.9.2"), stalled_receive(gate)))
                for _ in range(2)
            ]
            await asyncio.sleep(0.05)
            third = await asyncio.wait_for(
                run(mw, scope("10.9.9.2"), stalled_receive(asyncio.Event())), 2
            )
            other = asyncio.create_task(run(mw, scope("10.9.9.3"), stalled_receive(gate)))
            await asyncio.sleep(0.05)
            gate.set()
            return third, await asyncio.gather(*held, other)

        try:
            third, rest = asyncio.run(per_source())
        except TimeoutError:
            raise AssertionError("one source held every slot (no per-source bound)") from None
        assert third == [429], third
        assert all(r == [200] for r in rest), rest
        assert not getattr(body_limit, "_pending_by_source", {}), "a pending count leaked"
    finally:
        body_limit.BODY_IDLE_SECONDS, body_limit.BODY_GRACE_SECONDS = saved
        body_limit.PENDING_BODIES_PER_SOURCE = saved_cap
    # an ordinary form POST is unaffected
    r = TestClient(app).post("/auth/login", data={"email": "x@y.test", "password": "z"})
    assert r.status_code in (200, 303, 400, 401, 403), r.status_code
    print("  #1250 a stalled body gets 408 fast; one source holds a bounded number: ok")


# --- #1323 ---------------------------------------------------------------------------------
def test_unlock_needs_admin_scope():
    _RAN.add("test_unlock_needs_admin_scope")
    from app.models import LoginThrottle

    victim = security.create_user("locked.1323@sec4auth.test", "L", Role.ADMIN, ADMIN_PW)
    for _ in range(25):
        _login("locked.1323@sec4auth.test", "wrong password guess 1323")

    def rows():
        with Session(engine) as s:
            return sorted(
                (r.key, r.attempts, r.locked_until) for r in s.exec(select(LoginThrottle)).all()
            )

    before = rows()
    api = TestClient(app)
    r = api.post(f"/api/users/{victim.id}/unlock", headers=_key(scopes="api docs"))
    assert r.status_code == 403, (r.status_code, r.text[:200])
    assert rows() == before, "a docs key changed the lockout"
    # #1610: an admin target needs remote administration on; off, it is the same 404.
    r = api.post(f"/api/users/{victim.id}/unlock", headers=_key())
    assert r.status_code == 404, (r.status_code, r.text[:200])
    assert rows() == before, "an admin unlock went through with remote admin off"
    settings.set_many({"remote_admin_enabled": "1"})
    try:
        r = api.post(f"/api/users/{victim.id}/unlock", headers=_key())
    finally:
        settings.set_many({"remote_admin_enabled": "0"})
    assert r.status_code == 200, (r.status_code, r.text[:200])
    print("  #1323 unlock needs the admin scope (docs key 403, admin key 200): ok")


# --- #1324 ---------------------------------------------------------------------------------
def test_oauth_callbacks_name_only_standard_error_codes():
    _RAN.add("test_oauth_callbacks_name_only_standard_error_codes")
    from urllib.parse import unquote

    phrase = "your_account_is_locked_call_helpdesk_at_evilcorp_dot_com"
    settings.set_many(
        {"sso_enabled": "1", "sso_issuer": "https://idp.sec4.test", "sso_client_id": "c"}
    )
    settings.invalidate_cache()
    try:
        anon = TestClient(app)
        r = anon.get(f"/auth/oidc/callback?error={phrase}", follow_redirects=False)
        assert phrase not in r.text, "a snake_case phrase was shown as the IdP's words"
        r = anon.get("/auth/oidc/callback?error=access_denied", follow_redirects=False)
        assert "access_denied" in r.text, r.text[:300]
    finally:
        settings.set_many({"sso_enabled": "0", "sso_issuer": "", "sso_client_id": ""})
        settings.invalidate_cache()
    c, r = _login()
    r = c.get(f"/connectors/oauth/callback?error={phrase}", follow_redirects=False)
    assert r.status_code == 303, r.status_code
    assert phrase not in unquote(r.headers["location"]), r.headers["location"]
    r = c.get("/connectors/oauth/callback?error=access_denied", follow_redirects=False)
    assert "access_denied" in unquote(r.headers["location"]), r.headers["location"]
    print("  #1324 OAuth callbacks name only standard error codes: ok")


# --- #1329 / #1337 -------------------------------------------------------------------------
def test_get_refusals_do_not_echo_query_text():
    _RAN.add("test_get_refusals_do_not_echo_query_text")
    from app.models import Document, Project, Workflow

    lure = "Your licence expired call 555 0100 to renew"
    with Session(engine) as s:
        p = Project(name="sec4-1329", source_lang="en", target_langs="fr")
        s.add(p)
        s.commit()
        s.refresh(p)
        d = Document(project_id=p.id, filename="a.txt", fmt="txt")
        w = Workflow(name="sec4-1329-wf")
        s.add(d)
        s.add(w)
        s.commit()
        s.refresh(d)
        s.refresh(w)
        doc_id, wf_id = d.id, w.id
    c, _r = _login()
    for url in (
        f"/reports/run?kind={lure}",
        f"/search?q=hello&group={lure}",
        f"/workflows/{wf_id}/plan?doc_id={doc_id}&locale={lure}",
    ):
        r = c.get(url, follow_redirects=False)
        assert lure.lower() not in r.text.lower(), (url, r.status_code)
    assert "Unknown search group" in c.get(f"/search?q=hello&group={lure}").text
    r = c.get(f"/workflows/{wf_id}/plan?doc_id={doc_id}&locale={lure}")
    assert r.status_code == 400 and "not on document" in r.text, r.status_code
    print("  #1329/#1337 report kind, search group and plan locale are not echoed: ok")


# --- #1333 ---------------------------------------------------------------------------------
def test_upload_refusals_do_not_echo_file_text():
    _RAN.add("test_upload_refusals_do_not_echo_file_text")
    import io
    import sqlite3
    import tempfile
    import zipfile

    from app.filters import sdl_package
    from app.filters.base import InputLimitError
    from app.services import glossary_common, tm_sdltm

    lure = "Call 555 0100 now"
    # 1. a Trados package whose .sdlproj names a sentence as its target language
    fx = os.path.join(_ROOT, "tests", "fixtures", "formats", "sdlpackage", "demo.sdlproj")
    with open(fx, "rb") as fh:
        proj = fh.read().replace(b"\r\n", b"\n")
    for tag in (b"de-DE", b"fr-FR"):
        proj = proj.replace(
            b'TargetLanguageCode="' + tag + b'"', b'TargetLanguageCode="' + lure.encode() + b'"'
        )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("demo.sdlproj", proj)
        z.writestr("en-US/guide.docx", b"PK not really a docx")
    try:
        sdl_package.inspect(buf.getvalue(), "x.sdlppx")
    except InputLimitError as exc:
        assert lure.lower() not in str(exc).lower(), str(exc)
    else:
        raise AssertionError("a package with no usable target was accepted")
    # 2. an SDLTM whose language columns carry a sentence
    fd, path = tempfile.mkstemp(suffix=".sdltm")
    os.close(fd)
    try:
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE translation_memories (source_language, target_language)")
        conn.execute("INSERT INTO translation_memories VALUES (?, ?)", (lure, "de-DE"))
        conn.execute(
            "CREATE TABLE translation_units (id INTEGER PRIMARY KEY, source_segment, "
            "target_segment)"
        )
        conn.commit()
        conn.close()
        with open(path, "rb") as fh:
            data = fh.read()
    finally:
        os.unlink(path)
    langs = tm_sdltm.read_sdltm_units(data)["tm_languages"]
    assert lure not in " ".join(langs), langs
    assert langs[1] == "de-DE", langs
    # 3. a glossary CSV whose header is a sentence
    for header, want in ((lure + ",target", "target"), ("source,target", "source, target")):
        try:
            list(glossary_common._csv_rows((header + "\nhello,hallo\n").encode()))
        except glossary_common.GlossaryCsvHeaderError as exc:
            assert lure not in str(exc) and want in str(exc), str(exc)
        else:
            raise AssertionError("a CSV without source_term was accepted")
    print("  #1333 Trados package, SDLTM and glossary CSV refusals quote no file text: ok")


# --- #1349 ---------------------------------------------------------------------------------
def test_switched_off_feature_hidden_behind_the_wall():
    _RAN.add("test_switched_off_feature_hidden_behind_the_wall")
    settings.set_many({"security_auth_required": "1", "reports_enabled": "0"})
    settings.invalidate_cache()
    try:
        anon = TestClient(app)
        off = anon.get("/reports", follow_redirects=False)
        unknown = anon.get("/no-such-page-1349", follow_redirects=False)
        assert off.status_code == unknown.status_code == 303, (off.status_code, unknown.status_code)
        assert off.headers["location"].startswith("/auth/login"), off.headers
        # a signed-in caller still gets the feature gate's 404
        c, _r = _login()
        assert c.get("/reports", follow_redirects=False).status_code == 404
    finally:
        settings.set_many({"reports_enabled": "1"})
        settings.invalidate_cache()
    print("  #1349 an anonymous probe of a switched-off feature gets the sign-in 303: ok")


# --- #1318 ---------------------------------------------------------------------------------
def test_published_wall_lock_survives_clearing_base_url():
    _RAN.add("test_published_wall_lock_survives_clearing_base_url")
    from app import config

    assert not config.IS_SERVER and config.loopback_bind()
    settings.set_many({"security_auth_required": "1", "app_base_url": "https://tms.published.test"})
    settings.invalidate_cache()
    assert config.APP_BASE_URL == "https://tms.published.test", config.APP_BASE_URL
    try:
        c, r = _login()
        assert r.status_code == 303 and session_data(c).get("uid"), r.headers
        # step 1: a save that leaves app_base_url out (it would clear the published signal)
        r = c.post("/security", data={"csrf_token": _csrf(c)}, follow_redirects=False)
        assert r.status_code == 303 and "base_url_locked" in r.headers["location"], r.headers
        settings.invalidate_cache()
        assert settings.get("app_base_url") == "https://tms.published.test"
        # step 2: the wall-off save is still locked
        r = c.post(
            "/security",
            data={"csrf_token": _csrf(c), "security_auth_required": "0"},
            follow_redirects=False,
        )
        settings.invalidate_cache()
        assert settings.get("security_auth_required") == "1", "the published wall went off"
        assert settings.get("app_base_url") == "https://tms.published.test"
        # an ordinary save that re-posts the URL still saves (and keeps the wall)
        r = c.post(
            "/security",
            data={"csrf_token": _csrf(c), "app_base_url": "https://tms.published.test"},
            follow_redirects=False,
        )
        assert r.status_code == 303 and "err=" not in r.headers["location"], r.headers
        settings.invalidate_cache()
        assert settings.get("security_auth_required") == "1"
    finally:
        settings.set_many({"app_base_url": ""})
        settings.invalidate_cache()
    print("  #1318 a published install's wall survives a save that clears app_base_url: ok")


# --- #1304 ---------------------------------------------------------------------------------
def test_scim_cannot_reactivate_local_password_account():
    _RAN.add("test_scim_cannot_reactivate_local_password_account")
    settings.set_many({"scim_enabled": "1"})
    settings.invalidate_cache()
    try:
        owner = security.create_user("scim.owner@sec4auth.test", "S", Role.ADMIN, ADMIN_PW)
        _row, raw = apikeys.create_key(owner.id, "scim", scopes="scim")
        bearer = {"Authorization": f"Bearer {raw}"}
        gone = security.create_user("gone.admin@sec4auth.test", "G", Role.ADMIN, ADMIN_PW)
        with Session(engine) as s:
            security.set_active(s, gone.id, False, actor=ADMIN, org_id=None)
        api = TestClient(app)
        patch = {
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
            "Operations": [{"op": "replace", "path": "active", "value": True}],
        }
        r = api.patch(f"/scim/v2/Users/{gone.id}", headers=bearer, json=patch)
        assert r.status_code == 409, (r.status_code, r.text[:200])
        r = api.put(
            f"/scim/v2/Users/{gone.id}",
            headers=bearer,
            json={"userName": "gone.admin@sec4auth.test", "active": True},
        )
        assert r.status_code == 409, (r.status_code, r.text[:200])
        r = api.post(
            "/scim/v2/Users",
            headers=bearer,
            json={"userName": "gone.admin@sec4auth.test", "active": True},
        )
        assert r.status_code == 409, (r.status_code, r.text[:200])
        assert _user("gone.admin@sec4auth.test").active is False
        c, _r = _login("gone.admin@sec4auth.test", ADMIN_PW)
        assert not session_data(c).get("uid"), "the old password signed in again"
        # a SCIM-provisioned (passwordless) account still goes off and on through SCIM
        r = api.post(
            "/scim/v2/Users",
            headers=bearer,
            json={"userName": "dir.user@sec4auth.test", "externalId": "d-1", "active": True},
        )
        assert r.status_code == 201, r.text[:200]
        uid = r.json()["id"]
        for value in (False, True):
            body = dict(patch, Operations=[{"op": "replace", "path": "active", "value": value}])
            r = api.patch(f"/scim/v2/Users/{uid}", headers=bearer, json=body)
            assert r.status_code == 200 and r.json()["active"] is value, r.text[:200]
    finally:
        settings.set_many({"scim_enabled": "0"})
        settings.invalidate_cache()
    print("  #1304 SCIM cannot turn a disabled local-password account back on: ok")


# --- #1295 ---------------------------------------------------------------------------------
def test_overflow_bucket_not_computable_offline():
    _RAN.add("test_overflow_bucket_not_computable_offline")
    from app import config
    from app.services import login_throttle as throttle

    def public(name):  # what anyone could compute before the fix
        return f"overflow:{int(throttle._key(name)[5:13], 16) % throttle.OVERFLOW_BUCKETS:05d}"

    names = [f"probe-{i}@sec4auth.test" for i in range(64)]
    same = sum(throttle._overflow_key(n) == public(n) for n in names)
    assert same <= 2, f"{same}/64 overflow buckets match the public hash"
    saved = config.SESSION_SECRET
    try:
        before = [throttle._overflow_key(n) for n in names]
        config.SESSION_SECRET = saved + "-other-install"
        after = [throttle._overflow_key(n) for n in names]
    finally:
        config.SESSION_SECRET = saved
    assert sum(a == b for a, b in zip(before, after, strict=True)) <= 2, "not keyed"
    assert before == [throttle._overflow_key(n) for n in names], "not stable"
    print("  #1295 overflow login buckets are keyed with the install secret: ok")


# --- #1338 ---------------------------------------------------------------------------------
def test_nginx_sample_names_the_compose_gateway():
    _RAN.add("test_nginx_sample_names_the_compose_gateway")
    import ipaddress
    import re

    with open(os.path.join(_ROOT, "docker-compose.yml"), encoding="utf-8") as fh:
        compose = fh.read()
    subnet = ipaddress.ip_network(re.search(r"subnet:\s*([0-9./]+)", compose).group(1))
    gateway = str(next(subnet.hosts()))
    with open(os.path.join(_ROOT, "deploy", "nginx.conf"), encoding="utf-8") as fh:
        nginx = fh.read()
    assert gateway in nginx, f"nginx.conf must name the compose gateway {gateway}"
    assert "or 127.0.0.1 when nginx runs on the host" not in nginx, "old guidance is back"
    print("  #1338 nginx sample tells host-nginx operators to trust the bridge gateway: ok")


def main():
    init_db()
    security.create_user(ADMIN, "Admin", Role.ADMIN, ADMIN_PW)
    settings.set_many({"security_auth_required": "1"})
    settings.invalidate_cache()
    test_smtp_relay_host_only()
    test_admin_key_cannot_hand_out_admin_accounts()
    test_minted_key_never_exceeds_its_parent()
    test_slow_body_times_out_and_is_bounded_per_source()
    test_unlock_needs_admin_scope()
    test_oauth_callbacks_name_only_standard_error_codes()
    test_get_refusals_do_not_echo_query_text()
    test_upload_refusals_do_not_echo_file_text()
    test_switched_off_feature_hidden_behind_the_wall()
    test_published_wall_lock_survives_clearing_base_url()
    test_scim_cannot_reactivate_local_password_account()
    test_overflow_bucket_not_computable_offline()
    test_nginx_sample_names_the_compose_gateway()
    missing = sorted(
        n for n, f in globals().items() if n.startswith("test_") and callable(f) and n not in _RAN
    )
    assert not missing, f"tests never ran: {missing}"
    print("SEC LOCOS4 AUTH OK")


if __name__ == "__main__":
    main()
