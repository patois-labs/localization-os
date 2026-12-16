"""Security round locos5, auth group: offline regressions.

  #1396  an invitation never hands out a role above the invited one: an existing account
         whose role ranks above the invitation is refused at issue and at accept, so an
         admin-scope key without remote admin cannot turn a passwordless admin row into
         an attacker-passworded web admin.
  #1487  re-enabling an administrator over /api needs remote_admin_enabled (404 without).
  #1467  SCIM cannot link an externalId to a disabled local-password account, so it cannot
         make it look directory-managed and then turn it back on.
  #1469  switching STARTTLS off on the same relay clears the stored smtp_password (audited).
  #1468  on a non-loopback run.py install the wall is saved on and the audit switches stay
         host-only, whatever wall row is stored.
  #1481  under multi-org POST /security answers one 403 before reading any stored posture.
  #1479  with no trust header secret, a tokenless request whose Host is a non-loopback IP
         (the install's own connector egress) is not the trust principal.
  #1514  an anonymous /api request for a switched-off feature gets the same 401 as when the
         feature is on; /webhooks/ and /scim/ answer an unauthenticated caller the same on
         or off, and the off 404 body is the framework's unknown-route body.
  #1508  db backup and convert_db_encryption refuse to stage a plaintext copy in a directory
         other accounts can write without the sticky bit (POSIX); the staging directory and
         file are created and published relative to a held descriptor and their identity is
         re-checked before the write and before publishing.

Run standalone: python tests/verify_sec_locos5_auth.py  ->  prints "SEC LOCOS5 AUTH OK".
"""

import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos5_auth_")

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
ADMIN = "admin@sec5auth.test"
ADMIN_PW = "granite meadow falcon 2026"  # pregate: allow-secret throwaway fixture login
EVIL_PW = "attacker chosen passphrase 77"  # pregate: allow-secret throwaway fixture


def _user(email: str) -> User:
    with Session(engine) as s:
        return s.exec(select(User).where(User.email == email)).first()


def _set_user(email: str, **fields) -> None:
    with Session(engine) as s:
        u = s.exec(select(User).where(User.email == email)).first()
        for k, v in fields.items():
            setattr(u, k, v)
        s.add(u)
        s.commit()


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
    _row, raw = apikeys.create_key(_user(email).id, "sec5-auth", scopes=scopes)
    return {"X-Loc-Token": raw}


# --- #1396 ---------------------------------------------------------------------------------
def test_invite_never_grants_a_role_above_the_invitation():
    _RAN.add("test_invite_never_grants_a_role_above_the_invitation")
    settings.set_many({"remote_admin_enabled": "0"})
    settings.invalidate_cache()
    hdr, api = _key(), TestClient(app)
    email = "sso.admin@sec5auth.test"
    security.create_user(email, "Pre", Role.ADMIN, ADMIN_PW)
    _set_user(email, password_hash="", active=False)  # pre-created for a future SSO sign-in
    # 1. the API invite as viewer is refused at issue (no token handed out)
    r = api.post("/api/users/invite", headers=hdr, json={"email": email, "role": "viewer"})
    assert r.status_code == 400 and "token" not in r.json(), (r.status_code, r.text[:200])
    # 2. an invitation that predates a promotion is refused at accept
    _set_user(email, role=Role.VIEWER)
    inv = security.create_invite(email, Role.VIEWER, ADMIN, org_id=None)
    _set_user(email, role=Role.ADMIN)
    c = TestClient(app)
    c.get(f"/auth/accept/{inv.token}")
    r = c.post(
        f"/auth/accept/{inv.token}",
        data={"name": "X", "password": EVIL_PW, "confirm": EVIL_PW, "csrf_token": _csrf(c)},
        follow_redirects=False,
    )
    assert r.status_code == 400, (r.status_code, r.headers)
    row = _user(email)
    assert row.role == Role.ADMIN and not row.active and not row.password_hash
    c, _r = _login(email, EVIL_PW)
    assert not session_data(c).get("uid"), "the invite password signed in as admin"
    # the service door refuses too
    _set_user(email, role=Role.VIEWER)
    inv = security.create_invite(email, Role.VIEWER, ADMIN, org_id=None)
    _set_user(email, role=Role.ADMIN)
    try:
        security.accept_invite(inv.token, "X", EVIL_PW)
        raise AssertionError("accept_invite did not refuse")
    except security.InviteRefused:
        pass
    assert not _user(email).password_hash
    # an invitation with the row's own role still activates it (the pre-create flow)
    _set_user(email, role=Role.TRANSLATOR)
    inv = security.create_invite(email, Role.TRANSLATOR, ADMIN, org_id=None)
    assert security.accept_invite(inv.token, "X", EVIL_PW) is not None
    assert _user(email).active and _user(email).role == Role.TRANSLATOR
    print("  #1396 an invitation never hands out a role above the invited one: ok")


# --- #1487 ---------------------------------------------------------------------------------
def test_admin_key_cannot_reenable_an_admin():
    _RAN.add("test_admin_key_cannot_reenable_an_admin")
    settings.set_many({"remote_admin_enabled": "0"})
    settings.invalidate_cache()
    hdr, api = _key(), TestClient(app)
    gone = security.create_user("gone.admin@sec5auth.test", "G", Role.ADMIN, ADMIN_PW)
    plain = security.create_user("gone.tr@sec5auth.test", "T", Role.TRANSLATOR, ADMIN_PW)
    for u in (gone, plain):
        r = api.post(f"/api/users/{u.id}/disable", headers=hdr)
        assert r.status_code == 200, r.text[:200]
    r = api.post(f"/api/users/{gone.id}/enable", headers=hdr)
    assert r.status_code == 404, (r.status_code, r.text[:200])
    assert _user("gone.admin@sec5auth.test").active is False
    c, _r = _login("gone.admin@sec5auth.test", ADMIN_PW)
    assert not session_data(c).get("uid"), "the disabled admin signed in"
    # a non-admin account still comes back with the admin scope
    r = api.post(f"/api/users/{plain.id}/enable", headers=hdr)
    assert r.status_code == 200, r.text[:200]
    # with remote administration on at the host, the admin can be re-enabled
    settings.set_many({"remote_admin_enabled": "1"})
    try:
        r = api.post(f"/api/users/{gone.id}/enable", headers=hdr)
        assert r.status_code == 200 and _user("gone.admin@sec5auth.test").active, r.text[:200]
    finally:
        settings.set_many({"remote_admin_enabled": "0"})
    print("  #1487 an admin key without remote admin cannot re-enable an admin: ok")


# --- #1467 ---------------------------------------------------------------------------------
def test_scim_cannot_link_then_revive_a_disabled_local_account():
    _RAN.add("test_scim_cannot_link_then_revive_a_disabled_local_account")
    settings.set_many({"scim_enabled": "1"})
    settings.invalidate_cache()
    try:
        owner = security.create_user("scim.owner@sec5auth.test", "S", Role.ADMIN, ADMIN_PW)
        _row, raw = apikeys.create_key(owner.id, "scim", scopes="scim")
        bearer = {"Authorization": f"Bearer {raw}"}
        email = "departed.admin@sec5auth.test"
        gone = security.create_user(email, "D", Role.ADMIN, ADMIN_PW)
        with Session(engine) as s:
            security.set_active(s, gone.id, False, actor=ADMIN, org_id=None)
        api = TestClient(app)

        def patch(path, value):
            body = {
                "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
                "Operations": [{"op": "replace", "path": path, "value": value}],
            }
            return api.patch(f"/scim/v2/Users/{gone.id}", headers=bearer, json=body)

        r = patch("externalId", "x-1467")
        assert r.status_code == 409, (r.status_code, r.text[:200])
        r = patch("active", True)
        assert r.status_code == 409, (r.status_code, r.text[:200])
        r = api.post("/scim/v2/Users", headers=bearer, json={"userName": email, "externalId": "x2"})
        assert r.status_code == 409, (r.status_code, r.text[:200])
        r = api.put(
            f"/scim/v2/Users/{gone.id}",
            headers=bearer,
            json={"userName": email, "externalId": "x3", "active": True},
        )
        assert r.status_code == 409, (r.status_code, r.text[:200])
        row = _user(email)
        assert row.active is False and not row.external_id, (row.active, row.external_id)
        c, _r = _login(email, ADMIN_PW)
        assert not session_data(c).get("uid"), "the departed admin signed in again"
        # an ACTIVE local account can still be linked to the directory
        live = security.create_user("live.tr@sec5auth.test", "L", Role.TRANSLATOR, ADMIN_PW)
        r = api.patch(
            f"/scim/v2/Users/{live.id}",
            headers=bearer,
            json={
                "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
                "Operations": [{"op": "replace", "path": "externalId", "value": "live-1"}],
            },
        )
        assert r.status_code == 200 and _user("live.tr@sec5auth.test").external_id == "live-1"
    finally:
        settings.set_many({"scim_enabled": "0"})
        settings.invalidate_cache()
    print("  #1467 SCIM cannot link then revive a disabled local-password account: ok")


# --- #1469 ---------------------------------------------------------------------------------
def test_smtp_tls_downgrade_clears_the_relay_password():
    _RAN.add("test_smtp_tls_downgrade_clears_the_relay_password")
    from app.models import AuditLog

    settings.set_many({"smtp_host": "smtp.corp.test", "smtp_port": "587", "smtp_tls": "1"})
    settings.set_secret("smtp_password", "HOST-SMTP-SECRET-123")
    settings.invalidate_cache()
    # the Security page post: same host and port, STARTTLS unticked, password left blank
    c, r = _login()
    assert session_data(c).get("uid"), r.headers
    r = c.post(
        "/security",
        data={
            "csrf_token": _csrf(c),
            "security_auth_required": "1",
            "smtp_host": "smtp.corp.test",
            "smtp_port": "587",
            "smtp_tls": "0",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303 and "err=" not in r.headers["location"], r.headers
    settings.invalidate_cache()
    assert settings.get("smtp_tls") == "0"
    assert not settings.read_secret_setting("smtp_password"), "the password survived plaintext"
    with Session(engine) as s:
        rows = s.exec(
            select(AuditLog).where(AuditLog.action == "settings.smtp_destination_changed")
        ).all()
    assert rows and "credential_cleared=True" in rows[-1].detail, [x.detail for x in rows]
    # turning STARTTLS back on, or a write that supplies its own password, keeps it
    settings.set_secret("smtp_password", "HOST-SMTP-SECRET-123")
    settings.set_many({"smtp_tls": "1"})
    settings.invalidate_cache()
    assert settings.read_secret_setting("smtp_password") == "HOST-SMTP-SECRET-123"
    settings.set_many({"smtp_tls": "0", "smtp_password": "NEW-PLAIN-OK-456"})
    settings.invalidate_cache()
    assert settings.read_secret_setting("smtp_password") == "NEW-PLAIN-OK-456"
    settings.set_many({"smtp_tls": "1", "smtp_host": "", "smtp_password": ""})
    print("  #1469 switching STARTTLS off clears the stored relay password: ok")


# --- #1468 ---------------------------------------------------------------------------------
def test_non_loopback_runpy_keeps_audit_host_only():
    _RAN.add("test_non_loopback_runpy_keeps_audit_host_only")
    from app import config

    saved_host = config.HOST
    assert not config.IS_SERVER
    settings.set_many({"audit_enabled": "1", "audit_fail_open": "0"})
    settings.invalidate_cache()
    try:
        c, r = _login()
        assert session_data(c).get("uid"), r.headers
        config.HOST = "0.0.0.0"
        # step 1: a save with the wall unticked (still enforced on this HOST)
        r = c.post(
            "/security",
            data={"csrf_token": _csrf(c), "audit_enabled": "1"},
            follow_redirects=False,
        )
        assert r.status_code == 303, r.headers
        settings.invalidate_cache()
        assert settings.get("security_auth_required") == "1", "a stored wall-off unlocks audit"
        # step 2: audit off and fail-open stay host-only
        r = c.post(
            "/security",
            data={"csrf_token": _csrf(c), "audit_fail_open": "1"},
            follow_redirects=False,
        )
        settings.invalidate_cache()
        assert settings.get("audit_enabled") == "1", "audit went off from the web"
        assert settings.get("audit_fail_open") == "0", "audit went fail-open from the web"
        # even a stored wall-off row (an older save) leaves the lock on for this HOST
        settings.set_many({"security_auth_required": "0"})
        settings.invalidate_cache()
        assert settings.audit_off_is_host_only()
    finally:
        config.HOST = saved_host
        settings.set_many({"security_auth_required": "1"})
        settings.invalidate_cache()
    print("  #1468 a non-loopback run.py install keeps audit switches host-only: ok")


# --- #1481 ---------------------------------------------------------------------------------
def test_security_post_refused_before_reading_posture_under_multi_org():
    _RAN.add("test_security_post_refused_before_reading_posture_under_multi_org")
    from app.models import Organization
    from app.services import access

    with Session(engine) as s:
        org = Organization(name="Org sec5 auth")
        s.add(org)
        s.commit()
        s.refresh(org)
        org_id = org.id
    email = "org.admin@sec5auth.test"
    security.create_user(email, "OA", Role.ADMIN, ADMIN_PW, org_id=org_id)
    settings.set_many({"multi_org_enabled": "1", "audit_fail_open": "0"})
    settings.invalidate_cache()
    assert access.multi_org_active()
    try:
        c, r = _login(email)
        assert session_data(c).get("uid"), r.headers
        answers = set()
        for extra in ({"audit_fail_open": "0"}, {"audit_fail_open": "1"}, {"audit_enabled": "0"}):
            r = c.post(
                "/security",
                data={"csrf_token": _csrf(c), "security_auth_required": "1", **extra},
                follow_redirects=False,
            )
            # the page body carries a per-request nonce; the status and refusal are what count
            answers.add((r.status_code, "host-operator view" in r.text))
        assert answers == {(403, True)}, answers
        settings.invalidate_cache()
        assert settings.get("audit_fail_open") == "0"
    finally:
        settings.set_many({"multi_org_enabled": "0"})
        settings.invalidate_cache()
    print("  #1481 under multi-org POST /security answers one 403 whatever is posted: ok")


# --- #1479 ---------------------------------------------------------------------------------
_TRUST_PROBE = r"""
import os, sys
sys.path.insert(0, ".")
from tests._bootstrap import init_env
init_env("loctms_sec5_trust_")
os.environ.pop("LOC_TMS_SERVER", None)
os.environ["LOC_TMS_EMBEDDED"] = "1"
os.environ["LOC_TMS_TRUST_PRINCIPAL"] = "host-service@embedder.example"
from fastapi.testclient import TestClient
from app import config
from app.main import app
from app.services import settings, trust_auth
out = []
with TestClient(app, base_url="http://127.0.0.1:8000") as c:
    settings.set_many({"embedded_trust_host_auth": "1", "security_auth_required": "0"})
    settings.invalidate_cache()
    trust_auth.configure_at_boot()
    assert config.IS_EMBEDDED and not config.local_host_pin()
    out.append(c.get("/api/projects").status_code)
    private = TestClient(app, base_url="http://10.0.0.5:8000")
    out.append(private.get("/api/projects").status_code)
    out.append(TestClient(app, base_url="http://172.17.0.2:8000").get("/api/projects").status_code)
    settings.set_many({"security_allowed_hosts": "10.0.0.5"})
    settings.invalidate_cache()
    out.append(private.get("/api/projects").status_code)
print("TRUST", *out)
"""


def test_trust_no_secret_refuses_a_private_ip_host():
    _RAN.add("test_trust_no_secret_refuses_a_private_ip_host")
    import subprocess

    env = {k: v for k, v in os.environ.items() if not k.startswith("LOC_TMS_")}
    out = subprocess.run(
        [sys.executable, "-c", _TRUST_PROBE], env=env, capture_output=True, text=True, timeout=300
    )
    line = [x for x in out.stdout.splitlines() if x.startswith("TRUST ")]
    assert line, out.stdout[-2000:] + out.stderr[-3000:]
    loop_ip, private, bridge, listed = line[-1].split()[1:]
    assert loop_ip == "200", ("loopback host proxy refused", line)
    assert private == "401" and bridge == "401", ("a private IP Host reached the principal", line)
    assert listed == "200", ("a security_allowed_hosts address was refused", line)
    print("  #1479 no-secret trust refuses a non-loopback IP Host: ok")


# --- #1514 ---------------------------------------------------------------------------------
def test_switched_off_api_feature_answers_anonymous_401():
    _RAN.add("test_switched_off_api_feature_answers_anonymous_401")
    flags = {
        "/api/images": "image_localization_enabled",
        "/api/reports/run": "reports_enabled",
        "/api/worklist": "worklist_enabled",
    }
    anon = TestClient(app)
    seen = {}
    try:
        for value in ("1", "0"):
            settings.set_many(dict.fromkeys(flags.values(), value))
            settings.invalidate_cache()
            for path in flags:
                r = anon.get(path, headers={"X-Loc-Token": "lsu_not_a_real_key"})
                r2 = anon.get(path)
                seen.setdefault(path, set()).update(
                    {(r.status_code, r.text), (r2.status_code, r2.text)}
                )
        for path, answers in seen.items():
            assert len(answers) == 1, (path, answers)
            assert next(iter(answers))[0] == 401, (path, answers)
        # a caller with a valid key still gets the feature gate's 404
        r = TestClient(app).get("/api/images", headers=_key())
        assert r.status_code == 404, (r.status_code, r.text[:200])
    finally:
        settings.set_many(dict.fromkeys(flags.values(), "1"))
        settings.invalidate_cache()
    print("  #1514 an anonymous /api probe of a switched-off feature gets the same 401: ok")


def test_switched_off_hooks_scim_and_404_body_match():
    _RAN.add("test_switched_off_hooks_scim_and_404_body_match")
    from app import config

    anon = TestClient(app)
    big = {"Content-Length": str(config.WEBHOOK_MAX_BODY_BYTES + 1)}
    probes = [
        ("post", "/webhooks/vendor-returns", {}, b"{}"),
        ("post", "/webhooks/vendor-quotes", {"X-LocStudio-Claim": "nope"}, b"{}"),
        ("post", "/scim/v2/Users", {}, b"{}"),
        ("get", "/scim/v2/Users", {"Authorization": "Bearer lsu_not_a_real_key"}, None),
        ("get", "/scim/v2/ServiceProviderConfig", {}, None),
    ]
    seen: dict = {}
    try:
        for value in ("1", "0"):
            settings.set_many({"vendors_enabled": value, "scim_enabled": value})
            settings.invalidate_cache()
            for wall in ("1", "0"):
                settings.set_many({"security_auth_required": wall})
                settings.invalidate_cache()
                for method, path, hdrs, body in probes:
                    kw = {"headers": hdrs}
                    if body is not None:
                        kw["content"] = body
                    r = getattr(anon, method)(path, **kw)
                    seen.setdefault((method, path, tuple(hdrs), wall), set()).add(
                        (r.status_code, r.text)
                    )
                r = anon.post("/webhooks/vendor-returns", headers=big, content=b"{}")
                seen.setdefault(("big", wall), set()).add((r.status_code, r.text))
        for key, answers in seen.items():
            assert len(answers) == 1, (key, answers)
            assert next(iter(answers))[0] in (401, 403, 413), (key, answers)
        # a signed-in caller still learns a feature is off, but with the body of a route
        # that was never built
        settings.set_many({"security_auth_required": "1", "image_localization_enabled": "0"})
        settings.invalidate_cache()
        api = TestClient(app)
        hdr = _key()
        off = api.get("/api/images", headers=hdr)
        unknown = api.get("/api/no-such-route-1514", headers=hdr)
        assert (off.status_code, off.text) == (unknown.status_code, unknown.text), (
            off.text,
            unknown.text,
        )
    finally:
        settings.set_many(
            {
                "vendors_enabled": "1",
                "scim_enabled": "0",
                "security_auth_required": "1",
                "image_localization_enabled": "1",
            }
        )
        settings.invalidate_cache()
    print(
        "  #1514 /webhooks/ and /scim/ answer alike on or off; the off 404 is the framework's: ok"
    )


# --- #1508 ---------------------------------------------------------------------------------
def test_plaintext_staging_refuses_a_shared_parent():
    _RAN.add("test_plaintext_staging_refuses_a_shared_parent")
    import sqlite3
    import tempfile

    from app import config
    from scripts import convert_db_encryption as conv
    from tests._cli_runner import run_cli

    if not hasattr(os, "getuid"):
        assert config.shared_staging_dir_refusal(tempfile.gettempdir()) is None
        print("  #1508 (POSIX only: no uids here, refusal is a no-op): ok")
        return
    work = tempfile.mkdtemp(prefix="locos5_1508_")
    shared = os.path.join(work, "shared")
    os.mkdir(shared)
    os.chmod(shared, 0o777)  # noqa: S103 - world-writable, no sticky bit (the case under test)
    plain = os.path.join(work, "plain.db")
    con = sqlite3.connect(plain)
    con.execute("CREATE TABLE t (v TEXT)")
    con.commit()
    con.close()
    assert config.shared_staging_dir_refusal(shared)
    code, out, err = run_cli(["db", "backup", os.path.join(shared, "b.db")])
    assert code != 0 and "sticky" in (out + err), (code, out, err)
    try:
        with conv._private_output(os.path.join(shared, "o.db")):
            raise AssertionError("the export staged in a shared directory")
    except RuntimeError as exc:
        assert "sticky" in str(exc), exc
    assert conv.main(["decrypt", plain, os.path.join(shared, "p.db")]) == 2
    assert os.listdir(shared) == [], os.listdir(shared)
    # a sticky shared directory (like /tmp) and a private one are fine
    os.chmod(shared, 0o1777)  # noqa: S103 - sticky shared dir, like /tmp
    assert config.shared_staging_dir_refusal(shared) is None
    assert config.shared_staging_dir_refusal(work) is None
    code, out, err = run_cli(["db", "backup", os.path.join(work, "b.db")])
    assert code == 0, (out, err)
    print("  #1508 plaintext DB export and backup refuse a shared non-sticky directory: ok")


def test_private_stage_pins_directory_and_file():
    _RAN.add("test_private_stage_pins_directory_and_file")
    import tempfile

    from app import config

    work = tempfile.mkdtemp(prefix="locos5_1508b_")
    # the ordinary path publishes the staged file and leaves no temp directory
    dst = os.path.join(work, "ok.db")
    stage = config.PrivateStage(dst, ".loc-test-")
    try:
        with open(stage.path, "wb") as fh:
            fh.write(b"plain")
        stage.publish(dst, replace=False)
    finally:
        stage.cleanup()
    with open(dst, "rb") as fh:
        assert fh.read() == b"plain"
    assert not [n for n in os.listdir(work) if n.startswith(".loc-test-")], os.listdir(work)
    if not hasattr(os, "getuid"):
        print("  #1508 (POSIX only: the descriptor pin is not used here): ok")
        return

    def swapped_dir(stage):  # another account renames the temp dir away and plants its own
        os.rename(stage.dir, stage.dir + ".moved")
        os.mkdir(stage.dir, 0o777)
        with open(stage.path, "wb"):
            pass

    def swapped_file(stage):  # the staged file replaced by a different inode
        os.unlink(stage.path)
        with open(stage.path, "wb") as fh:
            fh.write(b"x")
        os.chmod(stage.path, 0o600)

    def extra_link(stage):  # someone keeps a second name for the staged file
        os.link(stage.path, os.path.join(work, "kept.db"))

    for i, tamper in enumerate((swapped_dir, swapped_file, extra_link)):
        dst = os.path.join(work, f"t{i}.db")
        stage = config.PrivateStage(dst, ".loc-test-")
        try:
            tamper(stage)
            try:
                stage.publish(dst, replace=True)
                raise AssertionError(f"{tamper.__name__}: published")
            except config.UnsafeStagingError:
                pass
        finally:
            stage.cleanup()
        assert not os.path.lexists(dst), tamper.__name__
    print("  #1508 the staging dir and file are pinned and re-checked before publishing: ok")


def main():
    init_db()
    security.create_user(ADMIN, "Admin", Role.ADMIN, ADMIN_PW)
    settings.set_many({"security_auth_required": "1"})
    settings.invalidate_cache()
    test_invite_never_grants_a_role_above_the_invitation()
    test_admin_key_cannot_reenable_an_admin()
    test_scim_cannot_link_then_revive_a_disabled_local_account()
    test_smtp_tls_downgrade_clears_the_relay_password()
    test_non_loopback_runpy_keeps_audit_host_only()
    test_security_post_refused_before_reading_posture_under_multi_org()
    test_trust_no_secret_refuses_a_private_ip_host()
    test_switched_off_api_feature_answers_anonymous_401()
    test_switched_off_hooks_scim_and_404_body_match()
    test_plaintext_staging_refuses_a_shared_parent()
    test_private_stage_pins_directory_and_file()
    missing = sorted(
        n for n, f in globals().items() if n.startswith("test_") and callable(f) and n not in _RAN
    )
    assert not missing, f"tests never ran: {missing}"
    print("SEC LOCOS5 AUTH OK")


if __name__ == "__main__":
    main()
