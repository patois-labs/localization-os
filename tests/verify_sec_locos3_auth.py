"""Security round locos3, auth group: offline regressions.

  #1061  a SCIM-managed account (auth_source scim, or a local row with a SCIM link and no
         password) that signs in through the LDAP door is held to mfa_required like any
         LDAP account: set-up or the code first, and the sign-in wall ends an LDAP session
         that never proved a factor once the policy applies.
  #1068/#1158  the LDAP and OIDC trust anchors are host-only: an admin-scope key on a
         remote_admin_enabled install cannot repoint ldap_host (or any LDAP key, the bind
         password included) nor sso_issuer / client id / trust flag / client secret, on the
         dedicated routes or /api/admin/config, even with confirm.
  #1159  under multi-org, POST /api/admin/ldap|oidc|smtp with an empty body is refused 403
         and echoes no host configuration.
  #1071  embedded trust-host-auth with no header secret: a DNS-rebound GET that sends no
         Sec-Fetch-Site, Origin or Referer is refused; only a Host of localhost, an IP
         literal or a security_allowed_hosts name reaches the trust principal.
  #1095  a person demoted to viewer can still revoke their OWN API keys and MCP connected
         apps from the web (and only their own).
  #1101  a SCIM-scoped key is closed: 401 on /api (its admin owner's role never rides
         along), 200 on /scim/v2.
  #1093  local posture: a request that arrived on a non-loopback local address is refused
         even when an outer uvicorn proxy-headers wrapper rewrote the client to 127.0.0.1
         from a forged X-Forwarded-For.
  #1094  test mode applies the same refusal (it skips the peer check and the Host pin).
  #1161  clearing or moving a user's customer binding needs the admin scope; a docs key
         may still bind an unbound account.
  #1157  a loopback install published through a forwarder (app_base_url or
         security_allowed_hosts set) keeps its login wall when an admin saves the
         Security page without the box.
  #1164  an armed trust door keeps every role gate on with the wall setting off: the
         default viewer trust principal cannot create connectors and sees no project it
         is not a member of.
  #1173  web /jobs/{id}/status applies the /api rules to a kept /api answer: a linguist
         gets 404, a manager sees the status without the answer, the creator reads it.
  #1169  after a demotion, an Idempotency-Key resend runs afresh under the route's own
         role gate (no replay), and GET /api/jobs/{id} withholds the kept answer.
  #1140  the current-password re-authentication budget is shared across processes and
         restarts: with the in-memory limiter wiped before every attempt (another web
         process, a restart) the sixth wrong password in the window is still refused.

Run standalone: python tests/verify_sec_locos3_auth.py  ->  prints "SEC LOCOS3 AUTH OK".
"""

import os
import subprocess
import sys
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos3_auth_")

import logging

for _n in ("httpx", "httpcore"):
    logging.getLogger(_n).setLevel(logging.WARNING)

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.db import engine, init_db
from app.main import app
from app.models import ApiKey, Customer, Job, McpOAuthGrant, Organization, Role, User, UserMfa
from app.services import access, apikeys, ldap_auth, mfa, security, settings
from tests._csrf import session_data

_RAN: set[str] = set()
ADMIN = "admin@sec3auth.test"
ADMIN_PW = "granite meadow falcon 2026"  # pregate: allow-secret throwaway fixture login
DIR_PW = "copper lagoon willow 88"  # pregate: allow-secret throwaway fixture password

_CLOCK = [time.time()]
mfa._now = lambda: _CLOCK[0]


def _tick() -> None:
    _CLOCK[0] += mfa.STEP_SECONDS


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


def _password_step(email: str, pw: str, client=None):
    c = client or TestClient(app)
    c.get("/auth/login")
    r = c.post(
        "/auth/login",
        data={"email": email, "password": pw, "next": "/", "csrf_token": _csrf(c)},
        follow_redirects=False,
    )
    return c, r


def _signed_in(c) -> bool:
    return bool(session_data(c).get("uid"))


def _scim_row(email: str, role: str, source: str) -> User:
    """A passwordless SCIM-provisioned row (auth_source scim, or local with a SCIM link)."""
    user = security.create_user(email, "", role, "", auth_source=source)
    with Session(engine) as s:
        row = s.get(User, user.id)
        row.auth_source = source
        row.external_id = "scim-" + email
        s.add(row)
        s.commit()
        s.refresh(row)
        return row


# --- #1061 --------------------------------------------------------------------------------
def test_ldap_door_holds_scim_rows_to_mfa_policy():
    _RAN.add("test_ldap_door_holds_scim_rows_to_mfa_policy")
    scim_admin = _scim_row("scim.admin@sec3auth.test", Role.ADMIN, "scim")
    linked = _scim_row("linked.local@sec3auth.test", Role.TRANSLATOR, "local")
    names = {"scim.admin": scim_admin.email, "linked.local": linked.email}
    real = (ldap_auth.enabled, ldap_auth.try_login)
    try:
        ldap_auth.enabled = lambda: True

        def _try(username, password):
            if username in names and password == DIR_PW:
                return _user(names[username]), None
            return None, None

        ldap_auth.try_login = _try
        # the stored source alone does not bring these rows under the policy ...
        assert not mfa.applies_to(_user(scim_admin.email))
        # ... the LDAP door does
        assert mfa.applies_to(_user(scim_admin.email), "ldap")
        for policy, name, expect_enroll in (
            ("all", "scim.admin", True),
            ("all", "linked.local", True),
            ("admins", "scim.admin", True),
            ("admins", "linked.local", False),
        ):
            settings.set_many({"mfa_required": policy})
            settings.invalidate_cache()
            _reset_lockout()
            c, r = _password_step(name, DIR_PW)
            if expect_enroll:
                assert r.status_code == 303, r.status_code
                assert r.headers["location"] == "/auth/mfa/enroll", (policy, name, r.headers)
                assert not _signed_in(c), "no session before the second factor"
                assert c.get("/users", follow_redirects=False).status_code in (302, 303)
            else:
                assert r.headers["location"] == "/" and _signed_in(c), (policy, name)
        # forced set-up completes and later sign-ins ask for the code
        settings.set_many({"mfa_required": "all"})
        settings.invalidate_cache()
        _reset_lockout()
        c, r = _password_step("scim.admin", DIR_PW)
        assert c.get("/auth/mfa/enroll").status_code == 200
        with Session(engine) as s:
            row = s.exec(select(UserMfa).where(UserMfa.user_id == scim_admin.id)).first()
            secret = mfa._decrypt(row.secret_enc)
        _tick()
        r = c.post(
            "/auth/mfa/enroll",
            data={"code": mfa.totp(secret, _CLOCK[0]), "csrf_token": _csrf(c)},
            follow_redirects=False,
        )
        assert r.status_code == 200 and _signed_in(c), r.status_code
        _reset_lockout()
        c, r = _password_step("scim.admin", DIR_PW)
        assert r.headers["location"] == "/auth/mfa" and not _signed_in(c), r.headers
        # the sign-in wall: an LDAP session minted with the policy off ends once it applies
        mfa.reset(scim_admin.id)
        settings.set_many({"mfa_required": "off"})
        settings.invalidate_cache()
        _reset_lockout()
        c, r = _password_step("scim.admin", DIR_PW)
        assert r.headers["location"] == "/" and _signed_in(c), r.headers
        assert c.get("/users", follow_redirects=False).status_code == 200
        settings.set_many({"mfa_required": "all"})
        settings.invalidate_cache()
        r = c.get("/users", follow_redirects=False)
        assert r.status_code == 303 and "mfa_signin_again" in r.headers["location"], r.headers
        assert not _signed_in(c)
    finally:
        ldap_auth.enabled, ldap_auth.try_login = real
        settings.set_many({"mfa_required": "off"})
        settings.invalidate_cache()
        _reset_lockout()
    print("  #1061 LDAP door holds SCIM rows to mfa_required: ok")


# --- #1068 / #1158 -------------------------------------------------------------------------
def _admin_hdr() -> dict:
    _row, raw = apikeys.create_key(_user(ADMIN).id, "sec3-auth", scopes="api docs admin")
    return {"X-Loc-Token": raw}


def test_identity_trust_anchors_host_only():
    _RAN.add("test_identity_trust_anchors_host_only")
    settings.set_many(
        {
            "remote_admin_enabled": "1",
            "ldap_host": "ldaps://dc.corp.test",
            "sso_issuer": "https://idp.corp.test",
            "sso_client_id": "real-client",
            "sso_trust_unverified_email": "0",
        }
    )
    settings.invalidate_cache()
    hdr, api = _admin_hdr(), TestClient(app)
    watched = (
        "ldap_enabled",
        "ldap_host",
        "ldap_ca_cert",
        "ldap_base_dn",
        "ldap_bind_dn",
        "ldap_user_filter",
        "ldap_default_role",
        "sso_enabled",
        "sso_issuer",
        "sso_client_id",
        "sso_trust_unverified_email",
        "sso_default_role",
    )
    before = {k: settings.get(k) for k in watched}
    secrets_before = {
        k: settings.read_secret_setting(k) for k in ("ldap_bind_password_enc", "sso_client_secret")
    }
    cases = [
        ("/api/admin/ldap", {"ldap_host": "ldaps://ldap.attacker.test", "confirm": ["ldap_host"]}),
        ("/api/admin/ldap", {"ldap_ca_cert": "/etc/ssl/certs/ca.pem", "confirm": True}),
        ("/api/admin/ldap", {"ldap_bind_dn": "cn=x", "confirm": True}),
        ("/api/admin/ldap", {"ldap_enabled": "1", "confirm": True}),
        ("/api/admin/ldap", {"bind_password": "harvest-me", "confirm": True}),
        ("/api/admin/oidc", {"sso_issuer": "https://idp.attacker.test", "confirm": True}),
        ("/api/admin/oidc", {"sso_client_id": "evil", "confirm": True}),
        ("/api/admin/oidc", {"sso_trust_unverified_email": 1, "confirm": True}),
        ("/api/admin/oidc", {"sso_enabled": "1", "confirm": True}),
        ("/api/admin/oidc", {"client_secret": "attacker-secret", "confirm": True}),
    ]
    for key in watched:
        cases.append(("/api/admin/config", {"settings": {key: "x"}, "confirm": True}))
    for path, body in cases:
        r = api.post(path, headers=hdr, json=body)
        assert r.status_code == 400, (path, body, r.status_code, r.text[:200])
        assert "LOCAL-ONLY" in r.json().get("error", ""), (path, r.text[:200])
    assert {k: settings.get(k) for k in watched} == before, "a trust-anchor write landed"
    assert {
        k: settings.read_secret_setting(k) for k in ("ldap_bind_password_enc", "sso_client_secret")
    } == secrets_before
    # the display name stays writable, and the masked reads still work
    r = api.post("/api/admin/oidc", headers=hdr, json={"sso_provider": "Corp", "confirm": True})
    assert r.status_code == 200 and settings.get("sso_provider") == "Corp", r.text[:200]
    assert (
        api.get("/api/admin/ldap", headers=hdr).json()["ldap"]["ldap_host"] == before["ldap_host"]
    )
    settings.set_many({"remote_admin_enabled": "0"})
    print("  #1068/#1158 LDAP and OIDC trust anchors refused over /api: ok")


# --- #1159 ---------------------------------------------------------------------------------
def test_identity_post_empty_body_refused_under_multi_org():
    _RAN.add("test_identity_post_empty_body_refused_under_multi_org")
    assert "loctms_sec_locos3_auth_" in os.environ["LOC_TMS_DATA_DIR"]
    markers = {
        "ldap_host": "ldaps://dc.host-marker.test",
        "ldap_base_dn": "dc=hostmarker",
        "sso_issuer": "https://idp.host-marker.test",
        "sso_client_id": "client-host-marker",
        "smtp_host": "smtp.host-marker.test",
        "smtp_user": "mailer-host-marker",
    }
    settings.set_many({"remote_admin_enabled": "1", **markers})
    with Session(engine) as s:
        org = Organization(name="Org B sec3")
        s.add(org)
        s.commit()
        s.refresh(org)
        admin_b = security.create_user("orgb.admin@sec3auth.test", "B", Role.ADMIN, ADMIN_PW)
        row = s.get(User, admin_b.id)
        row.org_id = org.id
        s.add(row)
        s.commit()
    _row, raw = apikeys.create_key(admin_b.id, "orgb", scopes="api docs admin")
    hdr = {"X-Loc-Token": raw}
    settings.set_many({"multi_org_enabled": "1"})
    settings.invalidate_cache()
    try:
        assert access.multi_org_active()
        api = TestClient(app)
        for path in ("/api/admin/ldap", "/api/admin/oidc", "/api/admin/smtp"):
            for body in ({}, {"confirm": True}):
                r = api.post(path, headers=hdr, json=body)
                assert r.status_code == 403, (path, body, r.status_code, r.text[:200])
                assert "host-marker" not in r.text and "hostmarker" not in r.text, r.text[:200]
    finally:
        settings.set_many({"multi_org_enabled": "0", "remote_admin_enabled": "0"})
        settings.invalidate_cache()
    print("  #1159 identity POST with an empty body refused under multi-org: ok")


# --- #1071 ---------------------------------------------------------------------------------
_TRUST_PROBE = r"""
import os, sys
sys.path.insert(0, ".")
from tests._bootstrap import init_env
init_env("loctms_sec3_trust_")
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
    out.append(TestClient(app, base_url="http://localhost:8000").get("/api/projects").status_code)
    rebind = TestClient(app, base_url="http://rebind.attacker.example:8000")
    out.append(rebind.get("/api/projects").status_code)
    named = TestClient(app, base_url="http://tms.embedder.example:8000")
    out.append(named.get("/api/projects").status_code)
    settings.set_many({"security_allowed_hosts": "tms.embedder.example"})
    settings.invalidate_cache()
    out.append(named.get("/api/projects").status_code)
print("TRUST", *out)
"""


def test_trust_no_secret_needs_pinned_host():
    _RAN.add("test_trust_no_secret_needs_pinned_host")
    env = {k: v for k, v in os.environ.items() if not k.startswith("LOC_TMS_")}
    out = subprocess.run(
        [sys.executable, "-c", _TRUST_PROBE], env=env, capture_output=True, text=True, timeout=300
    )
    line = [x for x in out.stdout.splitlines() if x.startswith("TRUST ")]
    assert line, out.stdout[-2000:] + out.stderr[-3000:]
    loop_ip, loop_name, rebind, named_off, named_on = line[-1].split()[1:]
    assert loop_ip == "200" and loop_name == "200", ("loopback host proxy refused", line)
    assert rebind == "401", ("header-less DNS-rebound GET reached /api", rebind)
    assert named_off == "401", ("an unlisted name reached the trust principal", named_off)
    assert named_on == "200", ("a security_allowed_hosts name was refused", named_on)
    print("  #1071 no-secret trust needs a Host a rebinding page cannot send: ok")


# --- #1095 ---------------------------------------------------------------------------------
def test_viewer_revokes_own_credentials():
    _RAN.add("test_viewer_revokes_own_credentials")
    me = security.create_user("demoted@sec3auth.test", "D", Role.TRANSLATOR, ADMIN_PW)
    other = security.create_user("other@sec3auth.test", "O", Role.TRANSLATOR, ADMIN_PW)
    key, _raw = apikeys.create_key(me.id, "mine", scopes="api docs")
    foreign_key, _raw2 = apikeys.create_key(other.id, "theirs", scopes="api docs")
    with Session(engine) as s:
        grant = McpOAuthGrant(user_id=me.id, client_id="https://client.test/meta.json")
        foreign = McpOAuthGrant(user_id=other.id, client_id="https://client.test/meta.json")
        s.add(grant)
        s.add(foreign)
        s.commit()
        s.refresh(grant)
        s.refresh(foreign)
        gid, fgid = grant.id, foreign.id
    with Session(engine) as s:  # demoted (set_role changes the role only)
        row = s.get(User, me.id)
        row.role = Role.VIEWER
        s.add(row)
        s.commit()
    _reset_lockout()
    c, r = _password_step(me.email, ADMIN_PW)
    assert r.status_code == 303 and _signed_in(c), r.headers
    for path in (
        f"/account/apikeys/{key.id}/revoke",
        f"/account/connected-apps/{gid}/revoke",
        f"/account/apikeys/{foreign_key.id}/revoke",
        f"/account/connected-apps/{fgid}/revoke",
    ):
        r = c.post(path, data={"csrf_token": _csrf(c)}, follow_redirects=False)
        assert r.status_code == 303, (path, r.status_code)
    # sibling paths and other verbs still sit behind the role gate
    r = c.post(
        "/account/apikeys", data={"csrf_token": _csrf(c), "name": "x"}, follow_redirects=False
    )
    assert r.status_code == 403, r.status_code
    with Session(engine) as s:
        assert not s.get(ApiKey, key.id).active, "own key not revoked"
        assert s.get(ApiKey, foreign_key.id).active, "a foreign key was revoked"
        assert s.get(McpOAuthGrant, gid).revoked_at is not None, "own grant not revoked"
        assert s.get(McpOAuthGrant, fgid).revoked_at is None, "a foreign grant was revoked"
    print("  #1095 a viewer revokes their own keys and connected apps: ok")


# --- #1101 ---------------------------------------------------------------------------------
def test_scim_key_closed_to_api():
    _RAN.add("test_scim_key_closed_to_api")
    settings.set_many({"scim_enabled": "1"})
    settings.invalidate_cache()
    _row, raw = apikeys.create_key(_user(ADMIN).id, "idp", scopes="scim")
    _row2, mixed = apikeys.create_key(_user(ADMIN).id, "idp-mixed", scopes="scim docs admin")
    api = TestClient(app)
    for tok in (raw, mixed):
        hdr = {"X-Loc-Token": tok}
        for method, path, body in (
            ("get", "/api/connectors", None),
            ("post", "/api/connectors", {"type": "airtable", "name": "x"}),
            ("post", "/api/connectors/1/delete", {}),
            ("post", "/api/translate/text", {"text": "hi", "target_lang": "fr"}),
            ("get", "/api/projects", None),
            ("get", "/api/account", None),
        ):
            fn = getattr(api, method)
            r = fn(path, headers=hdr, json=body) if body is not None else fn(path, headers=hdr)
            assert r.status_code == 401, (path, r.status_code, r.text[:200])
        assert (
            api.get("/scim/v2/Users", headers={"Authorization": f"Bearer {tok}"}).status_code == 200
        )
    print("  #1101 a SCIM key is refused on /api and works on /scim/v2: ok")


# --- #1093 / #1094 -------------------------------------------------------------------------
def test_local_posture_refuses_non_loopback_local_address():
    _RAN.add("test_local_posture_refuses_non_loopback_local_address")
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    from app import config

    forged = {"Host": "localhost", "X-Forwarded-For": "127.0.0.1"}
    wrapped = ProxyHeadersMiddleware(app, trusted_hosts="*")
    saved = config.IS_TEST, config.IS_SERVER, config.HOST
    config.IS_TEST, config.IS_SERVER, config.HOST = False, False, "127.0.0.1"
    try:
        assert config.local_host_pin()
        remote = TestClient(wrapped, base_url="http://192.0.2.10:8000", client=("203.0.113.7", 1))
        assert remote.get("/auth/login", headers=forged).status_code == 400
        r = remote.post("/auth/login", data={"email": "admin", "password": "admin"}, headers=forged)
        assert r.status_code == 400, r.status_code
        local = TestClient(wrapped, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 1))
        assert local.get("/auth/login", headers={"Host": "localhost"}).status_code == 200
    finally:
        config.IS_TEST, config.IS_SERVER, config.HOST = saved
    # #1094: test mode (this process) refuses a non-loopback local address too ...
    assert config.IS_TEST and not config.local_host_pin()
    remote = TestClient(app, base_url="http://192.0.2.10:8000", client=("203.0.113.7", 1))
    assert remote.get("/settings").status_code == 400
    assert remote.post("/settings", data={}).status_code == 400
    # ... while loopback and the TestClient's own non-IP addresses are served
    local = TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 1))
    assert local.get("/auth/login").status_code == 200
    assert TestClient(app).get("/auth/login").status_code == 200
    print("  #1093/#1094 local posture and test mode refuse a non-loopback local address: ok")


# --- #1161 ---------------------------------------------------------------------------------
def test_customer_unbind_needs_admin_scope():
    _RAN.add("test_customer_unbind_needs_admin_scope")
    with Session(engine) as s:
        c1, c2 = Customer(name="Cust One sec3"), Customer(name="Cust Two sec3")
        s.add(c1)
        s.add(c2)
        s.commit()
        s.refresh(c1)
        s.refresh(c2)
        cid1, cid2 = c1.id, c2.id
    ling = security.create_user("bound.ling@sec3auth.test", "L", Role.LINGUIST, ADMIN_PW)
    admin_id = _user(ADMIN).id
    _r1, docs_key = apikeys.create_key(admin_id, "docs-only", scopes="api docs")
    _r2, admin_key = apikeys.create_key(admin_id, "admin", scopes="api docs admin")
    api = TestClient(app)
    path = f"/api/users/{ling.id}/customer"

    def bound():
        with Session(engine) as s:
            return s.get(User, ling.id).customer_id

    # binding an unbound account narrows it: the docs scope is enough
    r = api.post(path, headers={"X-Loc-Token": docs_key}, json={"customer_id": cid1})
    assert r.status_code == 200 and bound() == cid1, (r.status_code, r.text[:200])
    # clearing or moving the binding widens it: refused without the admin scope
    for body in ({"clear": True}, {"customer_id": cid2}):
        r = api.post(path, headers={"X-Loc-Token": docs_key}, json=body)
        assert r.status_code == 403, (body, r.status_code, r.text[:200])
        assert bound() == cid1
    r = api.post(path, headers={"X-Loc-Token": admin_key}, json={"clear": True})
    assert r.status_code == 200 and bound() is None, (r.status_code, r.text[:200])
    print("  #1161 clearing a customer binding needs the admin scope: ok")


# --- #1157 ---------------------------------------------------------------------------------
def test_published_local_security_page_keeps_the_wall():
    _RAN.add("test_published_local_security_page_keeps_the_wall")
    from app import config

    assert not config.IS_SERVER and config.loopback_bind()
    settings.set_many({"security_auth_required": "1", "mfa_required": "off"})
    settings.invalidate_cache()
    _reset_lockout()
    c, r = _password_step(ADMIN, ADMIN_PW)
    assert r.status_code == 303 and _signed_in(c), r.headers
    saved = config.APP_BASE_URL
    config.APP_BASE_URL = "https://tms.published.test"
    try:
        r = c.post("/security", data={"csrf_token": _csrf(c)}, follow_redirects=False)
        assert r.status_code == 303, (r.status_code, r.text[:300])
        settings.invalidate_cache()
        assert settings.get("security_auth_required") == "1", "a published wall was switched off"
        assert TestClient(app).get("/settings", follow_redirects=False).status_code == 303
    finally:
        config.APP_BASE_URL = saved
    # a plain (unpublished) local install keeps the switch, as before
    r = c.post("/security", data={"csrf_token": _csrf(c)}, follow_redirects=False)
    assert r.status_code == 303, r.status_code
    settings.invalidate_cache()
    assert settings.get("security_auth_required") == "0"
    settings.set_many({"security_auth_required": "1"})
    settings.invalidate_cache()
    print("  #1157 a published local install keeps the login wall on save: ok")


# --- #1164 ---------------------------------------------------------------------------------
_TRUST_ROLE_PROBE = r"""
import os, sys
sys.path.insert(0, ".")
from tests._bootstrap import init_env
init_env("loctms_sec3_trust1164_")
os.environ.pop("LOC_TMS_SERVER", None)
os.environ["LOC_TMS_EMBEDDED"] = "1"
os.environ["LOC_TMS_TRUST_PRINCIPAL"] = "host-service@embedder.example"
from fastapi.testclient import TestClient
from sqlmodel import Session
from app.db import engine
from app.main import app
from app.models import Project
from app.services import settings, trust_auth
out = []
with TestClient(app, base_url="http://127.0.0.1:8000") as c:
    settings.set_many({"embedded_trust_host_auth": "1", "security_auth_required": "0"})
    settings.invalidate_cache()
    trust_auth.configure_at_boot()
    with Session(engine) as s:
        p = Project(name="Hidden-sec3-1164", source_lang="en", target_langs="fr")
        s.add(p)
        s.commit()
        s.refresh(p)
        pid = p.id
    out.append(c.post("/api/connectors", json={}).status_code)
    r = c.get("/api/projects")
    out.append(r.status_code)
    out.append("hidden" if "Hidden-sec3-1164" not in r.text else "shown")
    out.append(c.get(f"/api/projects/{pid}").status_code)
print("TRUST", *out)
"""


def test_trust_viewer_role_holds_with_wall_off():
    _RAN.add("test_trust_viewer_role_holds_with_wall_off")
    env = {k: v for k, v in os.environ.items() if not k.startswith("LOC_TMS_")}
    out = subprocess.run(
        [sys.executable, "-c", _TRUST_ROLE_PROBE],
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    line = [x for x in out.stdout.splitlines() if x.startswith("TRUST ")]
    assert line, out.stdout[-2000:] + out.stderr[-3000:]
    create, listing, seen, one = line[-1].split()[1:]
    assert create == "403", ("viewer trust principal created a connector", create)
    assert listing == "200" and seen == "hidden", ("non-member project listed", listing, seen)
    assert one == "404", ("non-member project readable", one)
    print("  #1164 a viewer trust principal keeps its role with the wall off: ok")


# --- #1173 ---------------------------------------------------------------------------------
def test_web_job_status_withholds_api_task_answer():
    _RAN.add("test_web_job_status_withholds_api_task_answer")
    settings.set_many({"security_auth_required": "1", "mfa_required": "off"})
    settings.invalidate_cache()
    with Session(engine) as s:
        job = Job(
            kind="api_task",
            status="completed",
            created_by=ADMIN,
            payload={"scopes": "api docs admin", "route": "POST /api/translate/text"},
            result={"response": {"text": "QUOTE-SECRET-1173"}, "status_code": 200},
        )
        s.add(job)
        s.commit()
        s.refresh(job)
        jid = job.id
    security.create_user("ling.1173@sec3auth.test", "L", Role.LINGUIST, ADMIN_PW)
    security.create_user("mgr.1173@sec3auth.test", "M", Role.MANAGER, ADMIN_PW)
    seen = {}
    for email in ("ling.1173@sec3auth.test", "mgr.1173@sec3auth.test", ADMIN):
        _reset_lockout()
        c, r = _password_step(email, ADMIN_PW)
        assert r.status_code == 303 and _signed_in(c), (email, r.headers)
        seen[email] = c.get(f"/jobs/{jid}/status")
    ling, mgr, own = (seen[e] for e in ("ling.1173@sec3auth.test", "mgr.1173@sec3auth.test", ADMIN))
    assert ling.status_code == 404, (ling.status_code, ling.text[:200])
    assert mgr.status_code == 200 and "QUOTE-SECRET-1173" not in mgr.text, mgr.text[:200]
    assert own.status_code == 200 and "QUOTE-SECRET-1173" in own.text, own.text[:200]
    print("  #1173 web job status withholds a kept /api answer: ok")


# --- #1169 ---------------------------------------------------------------------------------
def test_idempotent_replay_respects_demotion():
    _RAN.add("test_idempotent_replay_respects_demotion")
    mgr = security.create_user("mgr.1169@sec3auth.test", "M", Role.MANAGER, ADMIN_PW)
    _row, raw = apikeys.create_key(mgr.id, "mgr", scopes="api docs")
    hdr = {"X-Loc-Token": raw, "Idempotency-Key": "sec3-1169-idem-0001"}
    files = {"file": ("hello-1169.txt", b"Hello world 1169." + bytes([10]), "text/plain")}
    api = TestClient(app)
    r = api.post("/api/documents", files=files, headers=hdr)
    assert r.status_code == 200, (r.status_code, r.text[:200])
    jid = int(r.headers["X-Loc-Job-Id"])
    with Session(engine) as s:
        row = s.get(User, mgr.id)
        row.role = Role.VIEWER
        s.add(row)
        s.commit()
    r = api.post("/api/documents", files=files, headers=hdr)
    assert r.headers.get("Idempotent-Replayed") is None, dict(r.headers)
    assert r.status_code == 403, (r.status_code, r.text[:200])
    with Session(engine) as s:
        assert (s.get(Job, jid).payload or {}).get("role") == Role.MANAGER
    r = api.get(f"/api/jobs/{jid}", headers={"X-Loc-Token": raw})
    assert r.status_code in (200, 404), r.status_code
    if r.status_code == 200:
        res = r.json().get("result") or {}
        assert "response" not in res and res.get("response_withheld"), res
    print("  #1169 a demoted caller gets no kept answer: ok")


# --- #1140 ---------------------------------------------------------------------------------
def test_reauth_budget_is_durable():
    _RAN.add("test_reauth_budget_is_durable")
    from app.services import security_client_ip_one_authority_ as core

    u = security.create_user("reauth.1140@sec3auth.test", "R", Role.TRANSLATOR, ADMIN_PW)

    def fresh_process():
        _reset_lockout()
        core._pending_attempts.clear()

    results = []
    for i in range(core.LOCKOUT_THRESHOLD + 1):
        fresh_process()
        results.append(core.check_current_password(u.id, f"wrong guess {i}", ip=f"10.40.0.{i}"))
    assert all(r and r != core.REAUTH_LOCKED for r in results[: core.LOCKOUT_THRESHOLD - 1]), (
        results
    )
    assert results[core.LOCKOUT_THRESHOLD - 1] == core.REAUTH_LOCKED, results
    assert results[core.LOCKOUT_THRESHOLD] == core.REAUTH_LOCKED, results
    fresh_process()
    assert core.check_current_password(u.id, ADMIN_PW, ip="10.40.1.1") == core.REAUTH_LOCKED
    # another account is unaffected, and a correct password gives its slot back
    v = security.create_user("reauth.ok.1140@sec3auth.test", "R", Role.TRANSLATOR, ADMIN_PW)
    for _ in range(core.LOCKOUT_THRESHOLD + 2):
        fresh_process()
        assert core.check_current_password(v.id, ADMIN_PW, ip="10.40.2.2") is None
    print("  #1140 the re-authentication budget survives a process change: ok")


def main():
    init_db()
    security.create_user(ADMIN, "Admin", Role.ADMIN, ADMIN_PW)
    settings.set_many({"security_auth_required": "1"})
    settings.invalidate_cache()
    test_ldap_door_holds_scim_rows_to_mfa_policy()
    test_identity_trust_anchors_host_only()
    test_identity_post_empty_body_refused_under_multi_org()
    test_trust_no_secret_needs_pinned_host()
    test_viewer_revokes_own_credentials()
    test_scim_key_closed_to_api()
    test_local_posture_refuses_non_loopback_local_address()
    test_customer_unbind_needs_admin_scope()
    test_published_local_security_page_keeps_the_wall()
    test_trust_viewer_role_holds_with_wall_off()
    test_web_job_status_withholds_api_task_answer()
    test_idempotent_replay_respects_demotion()
    test_reauth_budget_is_durable()
    missing = sorted(
        n for n, f in globals().items() if n.startswith("test_") and callable(f) and n not in _RAN
    )
    assert not missing, f"tests never ran: {missing}"
    print("SEC LOCOS3 AUTH OK")


if __name__ == "__main__":
    main()
