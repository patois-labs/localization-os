"""Security round locos2, auth group: offline regressions.

  #840  the SAML and LDAP doors match an account by a mutable email only, so they must not
        sign into an account another provider owns: one bound to an OIDC subject (or marked
        sso), and an LDAP account at the SAML door or a SAML account at the LDAP door. A
        SCIM-managed account stays adoptable and keeps auth_source scim on both doors.
  #873  local posture is read from HOST, not the bound socket: a non-loopback socket peer
        is refused even when it sends Host: localhost.
  #859/#872  embedded trust-host-auth with no header secret: a request carrying browser
        headers (Sec-Fetch-Site, Origin, Referer: a DNS-rebound or cross-site page) never
        resolves to the trust principal, and the principal's role holds with the wall off.
  #893  'webhook' (and the other synthetic job actors) is reserved: no account can take it,
        and a webhook job's org never comes from a user row (retest of #821).
  #919  /api/account states sees_all_projects, and Vendor Studio's API-key login refuses an
        account that is customer-bound or project-scoped (its pytest suite pins the Studio
        side).
  run 2 lows (GDPR): erase raises the session epoch, drops the SCIM externalId and revokes
        a pending invitation to the erased address, so neither a re-enable nor the invite
        brings back a pre-erase session.
  run 2 low: on a declared server the web Security page cannot switch the login wall off.
  #925  scripts/qa_server.py (test mode, wall off) pins Host, so a DNS-rebinding page is
        refused.

Run standalone: python tests/verify_sec_locos2_auth.py  ->  prints "SEC LOCOS2 AUTH OK".
"""

import os
import subprocess
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos2_auth_")

from sqlmodel import Session, select

from app import config
from app.db import engine, init_db
from app.models import Role, User
from app.services import ldap_auth, security

_RAN: set[str] = set()
_ISS = "https://idp.oidc.test"


def _row(email: str, source: str, *, subject: str | None = None, external_id=None) -> User:
    """A passwordless admin account of one provider kind."""
    user = security.create_user(email, "", Role.ADMIN, "", auth_source=source)
    with Session(engine) as s:
        row = s.get(User, user.id)
        row.auth_source = source
        if subject:
            row.sso_issuer, row.sso_subject = _ISS, subject
        if external_id:
            row.external_id = external_id
        s.add(row)
        s.commit()
        s.refresh(row)
        return row


def _door(door: str, email: str):
    if door == "saml":
        return security.get_or_create_saml_user(email, "Someone")
    return ldap_auth.get_or_create_ldap_user(email, "Someone")


def test_saml_ldap_refuse_accounts_other_providers_own():
    _RAN.add("test_saml_ldap_refuse_accounts_other_providers_own")
    oidc = _row("oidc.admin@corp.test", "sso", subject="sub-oidc-1")
    oidc_scim = _row("oidc.scim@corp.test", "scim", subject="sub-oidc-2", external_id="x-2")
    saml_row = _row("saml.admin@corp.test", "saml")
    ldap_row = _row("ldap.admin@corp.test", "ldap")
    for door, refused, owner in (
        ("saml", (oidc, oidc_scim, ldap_row), ("SSO", "SSO", "LDAP")),
        ("ldap", (oidc, oidc_scim, saml_row), ("SSO", "SSO", "SAML")),
    ):
        for row, who in zip(refused, owner, strict=True):
            user, err = _door(door, row.email)
            assert user is None, (door, row.email, "signed into another provider's account")
            assert who in (err or ""), (door, row.email, err)
            assert security.get_by_email(row.email).auth_source == row.auth_source, "untouched"
    # The OIDC owner still signs in through its own bound subject.
    user, err = security.get_or_create_sso_user({"iss": _ISS, "sub": "sub-oidc-1"})
    assert user is not None and err is None, err
    print("  #840: SAML and LDAP refuse OIDC-bound and other-provider accounts")


def test_own_scim_and_local_accounts_still_sign_in():
    _RAN.add("test_own_scim_and_local_accounts_still_sign_in")
    saml_row = _row("saml.own@corp.test", "saml")
    ldap_row = _row("ldap.own@corp.test", "ldap")
    user, err = _door("saml", saml_row.email)
    assert user is not None and err is None, err
    user, err = _door("ldap", ldap_row.email)
    assert user is not None and err is None, err
    for door in ("saml", "ldap"):
        scim = _row(f"scim.{door}@corp.test", "scim", external_id=f"ext-{door}")
        user, err = _door(door, scim.email)
        assert user is not None and err is None, (door, err)
        assert security.get_by_email(scim.email).auth_source == "scim", (door, "re-marked")
        plain = _row(f"plain.{door}@corp.test", "local")
        user, err = _door(door, plain.email)
        assert user is not None and err is None, (door, err)
        assert security.get_by_email(plain.email).auth_source == door
    print("  #840: own-provider, SCIM-managed and passwordless local accounts still sign in")


def test_local_posture_refuses_remote_socket_peer():
    _RAN.add("test_local_posture_refuses_remote_socket_peer")
    from fastapi.testclient import TestClient

    from app.main import app

    saved = config.IS_TEST, config.IS_SERVER, config.HOST
    config.IS_TEST, config.IS_SERVER, config.HOST = False, False, "127.0.0.1"
    try:
        assert config.local_host_pin()
        remote = TestClient(app, base_url="http://localhost", client=("203.0.113.7", 40000))
        assert remote.get("/auth/login").status_code == 400
        assert (
            remote.post("/auth/login", data={"email": "admin", "password": "admin"}).status_code
            == 400
        )
        mapped = TestClient(app, base_url="http://localhost", client=("::ffff:203.0.113.7", 1))
        assert mapped.get("/auth/login").status_code == 400
        for peer in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
            local = TestClient(app, base_url="http://localhost", client=(peer, 40000))
            assert local.get("/auth/login").status_code != 400, peer
    finally:
        config.IS_TEST, config.IS_SERVER, config.HOST = saved
    # Server posture is unchanged: a remote peer is the normal case there.
    remote = TestClient(app, base_url="http://localhost", client=("203.0.113.7", 40000))
    assert remote.get("/auth/login").status_code != 400
    print("  #873: local posture refuses a non-loopback socket peer, whatever its Host")


_QA_PROBE = r"""
import sys, tempfile
sys.path.insert(0, ".")
from scripts import qa_server
qa_server.prepare_env(tempfile.mkdtemp(prefix="loctms_qa_probe_"), "127.0.0.1")
from fastapi.testclient import TestClient
from app.main import app
with TestClient(app, base_url="http://rebind.attacker:8110") as tc:
    evil = tc.get("/settings").status_code
with TestClient(app, base_url="http://127.0.0.1:8110") as tc:
    good = tc.get("/settings", follow_redirects=False).status_code
print("QA", evil, good)
"""


def test_qa_server_pins_host():
    _RAN.add("test_qa_server_pins_host")
    env = {k: v for k, v in os.environ.items() if not k.startswith("LOC_TMS_")}
    out = subprocess.run(
        [sys.executable, "-c", _QA_PROBE], env=env, capture_output=True, text=True, timeout=300
    )
    line = [x for x in out.stdout.splitlines() if x.startswith("QA ")]
    assert line, out.stdout[-2000:] + out.stderr[-2000:]
    _, evil, good = line[-1].split()
    assert evil == "400", ("rebinding Host reached qa_server", evil)
    assert good != "400", ("loopback Host refused", good)
    print("  #925: qa_server refuses a DNS-rebinding Host, serves loopback")


_TRUST_PROBE = r"""
import os, sys
sys.path.insert(0, ".")
from tests._bootstrap import init_env
init_env("loctms_sec2_trust_")
os.environ.pop("LOC_TMS_SERVER", None)
os.environ["LOC_TMS_EMBEDDED"] = "1"
os.environ["LOC_TMS_TRUST_PRINCIPAL"] = "host-service@embedder.example"
from fastapi.testclient import TestClient
from app import config
from app.main import app
from app.services import security, settings, trust_auth
with TestClient(app, base_url="http://127.0.0.1:8000") as c:
    settings.set_many({"embedded_trust_host_auth": "1", "security_auth_required": "0"})
    settings.invalidate_cache()
    trust_auth.configure_at_boot()
    # the wall setting is off; #1164: an armed trust door keeps auth_required() on anyway
    assert config.loopback_bind() and settings.get("security_auth_required") == "0"
    assert security.auth_required()
    out = [c.get("/api/projects").status_code]
    rebind = TestClient(app, base_url="http://rebind.attacker.example:8000")
    out.append(rebind.get("/api/projects", headers={"Sec-Fetch-Site": "same-origin"}).status_code)
    out.append(rebind.get("/api/projects", headers={"Referer": "http://rebind.attacker.example:8000/"}).status_code)
    body = '{"name": "x", "source_lang": "en", "target_langs": ["fr"]}'
    out.append(c.post("/api/projects", content=body, headers={"Content-Type": "text/plain",
        "Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"}).status_code)
    out.append(c.get("/api/projects", headers={"Sec-Fetch-Site": "none"}).status_code)
    # A server-side caller with the default viewer principal: the role holds, wall off.
    out.append(c.post("/api/projects", json={"name": "x", "source_lang": "en",
        "target_langs": ["fr"]}).status_code)
print("TRUST", *out)
"""


def test_trust_no_secret_refuses_browser_requests():
    _RAN.add("test_trust_no_secret_refuses_browser_requests")
    env = {k: v for k, v in os.environ.items() if not k.startswith("LOC_TMS_")}
    out = subprocess.run(
        [sys.executable, "-c", _TRUST_PROBE], env=env, capture_output=True, text=True, timeout=300
    )
    line = [x for x in out.stdout.splitlines() if x.startswith("TRUST ")]
    assert line, out.stdout[-2000:] + out.stderr[-3000:]
    plain, rebind, referer, csrf, typed, viewer_write = line[-1].split()[1:]
    assert plain == "200", ("server-side tokenless read", plain)
    assert rebind == "401" and referer == "401", ("DNS-rebound page reached /api", rebind, referer)
    assert csrf == "401", ("cross-site POST reached /api", csrf)
    assert typed == "200", ("Sec-Fetch-Site none (typed URL) refused", typed)
    assert viewer_write == "403", ("default viewer wrote with the wall off", viewer_write)
    print("  #859/#872: no-secret trust refuses browser requests; viewer role holds, wall off")


def test_webhook_actor_reserved():
    _RAN.add("test_webhook_actor_reserved")
    from app.models import Job
    from app.services import jobs

    for name in ("webhook", "Webhook", "vendor-callback", "cli"):
        try:
            security.create_user(name, "", Role.TRANSLATOR, "")
        except ValueError:
            continue
        raise AssertionError(f"{name!r} was accepted as an account name")
    # Even a pre-existing row with that name never owns a webhook job.
    from app.models import Organization

    with Session(engine) as s:
        org = Organization(name="Org B")
        s.add(org)
        s.flush()
        org_id = org.id
        s.add(
            User(email="webhook", name="old", role=Role.TRANSLATOR, password_hash="", org_id=org_id)
        )
        s.commit()
    job = Job(kind="connector_translate", created_by="webhook", payload={})
    assert jobs.job_org_id(job) != org_id, "a webhook job took the account's org"
    print("  #893: 'webhook' and the other synthetic actors are reserved; no user-row org lookup")


def test_account_states_the_project_ring():
    _RAN.add("test_account_states_the_project_ring")
    from fastapi.testclient import TestClient

    from app.main import app
    from app.models import Customer
    from app.services import apikeys, settings

    with Session(engine) as s:
        cust = Customer(name="Cust A")
        s.add(cust)
        s.commit()
        cust_id = cust.id
    admin = security.create_user("ring.admin@corp.test", "A", Role.ADMIN, "ring-admin-pass-123")
    staff = security.create_user("ring.tr@corp.test", "T", Role.TRANSLATOR, "ring-tr-pass-12345")
    bound = security.create_user("ring.cust@corp.test", "C", Role.TRANSLATOR, "ring-cu-pass-12345")
    with Session(engine) as s:
        row = s.get(User, bound.id)
        row.customer_id = cust_id
        s.add(row)
        s.commit()
    keys = {
        u.email: apikeys.create_key(u.id, "k", scopes="api docs")[1] for u in (admin, staff, bound)
    }
    tc = TestClient(app)

    def ring(email):
        r = tc.get("/api/account", headers={"X-Loc-Token": keys[email]})
        assert r.status_code == 200, r.text
        return r.json()["sees_all_projects"]

    settings.set_many({"security_auth_required": "1", "project_scoping": "0"})
    settings.invalidate_cache()
    try:
        assert ring(admin.email) is True and ring(staff.email) is True
        assert ring(bound.email) is False, "a customer-bound account claimed every project"
        settings.set_many({"project_scoping": "1"})
        settings.invalidate_cache()
        assert ring(admin.email) is True
        assert ring(staff.email) is False, "a project-scoped translator claimed every project"
    finally:
        settings.set_many({"security_auth_required": "0", "project_scoping": "0"})
        settings.invalidate_cache()
    print("  #919: /api/account sees_all_projects is false for customer-bound and scoped accounts")


def test_gdpr_erase_ends_sessions_and_invites():
    _RAN.add("test_gdpr_erase_ends_sessions_and_invites")
    from datetime import datetime, timedelta

    from app.models import Invite
    from app.services import gdpr

    gone = security.create_user("erase.me@corp.test", "E", Role.MANAGER, "erase-me-pass-12345")
    with Session(engine) as s:
        row = s.get(User, gone.id)
        row.external_id = "idp-ext-1"
        s.add(row)
        s.add(
            Invite(
                email=gone.email,
                token="tok-erase-1",
                created_by="admin",
                expires_at=datetime.utcnow() + timedelta(days=7),
            )
        )
        s.commit()
        before = s.get(User, gone.id).session_epoch or 0
    ok, msg = gdpr.erase_user(gone.id, actor="admin")
    assert ok, msg
    with Session(engine) as s:
        row = s.get(User, gone.id)
        assert (row.session_epoch or 0) > before, "erase did not end pre-erase sessions"
        assert row.external_id is None, "the IdP could still find the tombstone"
        inv = s.exec(select(Invite).where(Invite.token == "tok-erase-1")).first()
        assert inv.revoked_at is not None, "a pending invite could revive the tombstone"
    print("  run 2: GDPR erase raises the session epoch, drops externalId, revokes invites")


def test_server_security_page_keeps_the_wall():
    _RAN.add("test_server_security_page_keeps_the_wall")
    from fastapi.testclient import TestClient

    from app.main import app
    from app.services import settings

    tc = TestClient(app)
    settings.set_many({"security_auth_required": "0"})
    settings.invalidate_cache()
    saved = config.IS_SERVER
    config.IS_SERVER = True
    try:
        r = tc.post("/security", data={"security_auth_required": "0"}, follow_redirects=False)
        assert r.status_code == 303, (r.status_code, r.text[:300])
        settings.invalidate_cache()
        assert settings.get("security_auth_required") == "1", "a server's wall was switched off"
    finally:
        config.IS_SERVER = saved
        settings.set_many({"security_auth_required": "0"})
        settings.invalidate_cache()
    print("  run 2: a server's Security page keeps the login wall on")


def main():
    init_db()
    test_saml_ldap_refuse_accounts_other_providers_own()
    test_own_scim_and_local_accounts_still_sign_in()
    test_local_posture_refuses_remote_socket_peer()
    test_qa_server_pins_host()
    test_trust_no_secret_refuses_browser_requests()
    test_webhook_actor_reserved()
    test_account_states_the_project_ring()
    test_gdpr_erase_ends_sessions_and_invites()
    test_server_security_page_keeps_the_wall()
    expected = {n for n, f in globals().items() if n.startswith("test_") and callable(f)}
    assert expected == _RAN, f"tests not run: {sorted(expected - _RAN)}"
    print("SEC LOCOS2 AUTH OK")


if __name__ == "__main__":
    main()
