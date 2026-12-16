"""Install-wide settings fixes from security run 2 (offline, throwaway dir).

  [1] #900 a customer-bound linguist cannot change install-wide Setup AI settings (default
      engine and models, TM lock policy); an unbound linguist still can (multi-org off).
  [3] blobstore_s3_region is host-only over /api (a bad value bricks the next S3 boot).
  [5] under multi-org an org admin cannot read the install's identity and mail configuration:
      GET /security and GET /api/admin/ldap|oidc|smtp are refused and GET /api/admin/config
      leaves out the security keys; gate off, all unchanged.
  [7] retest: the run-2 install-wide keys (Ledger retention, export integrity and TTL keys,
      the install default engine #901, feature flags #902) are refused to an org admin under
      multi-org (#830).

Documented in: docs/architecture/tenancy-confinement.md
"""

import logging
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos2_settings_")

for _n in ("httpx", "httpcore"):
    logging.getLogger(_n).setLevel(logging.WARNING)

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app import features
from app.db import engine, init_db
from app.main import app
from app.models import Customer, Organization, Project, Role, User
from app.services import access, apikeys, engines, security, settings
from tests._csrf import csrf_for, session_data

PW = "SecLocos2-Settings-Pass-2026-x"  # pregate: allow-secret throwaway fixture login
ADMIN = "sec2st-admin@example.com"
LING = "sec2st-ling@example.com"
BOUND = "sec2st-bound@example.com"
ADMIN_A = "sec2st-admin-a@example.com"
ADMIN_B = "sec2st-admin-b@example.com"
LING_B = "sec2st-ling-b@example.com"

FIX: dict = {}
RAN: list = []


def _fixture():
    init_db()
    with Session(engine) as s:
        org_a = Organization(name="Org A st")
        org_b = Organization(name="Org B st")
        s.add(org_a)
        s.add(org_b)
        s.commit()
        s.refresh(org_a)
        s.refresh(org_b)
        FIX["org_a"], FIX["org_b"] = org_a.id, org_b.id
        cust = Customer(name="Bound Client", org_id=org_a.id)
        s.add(cust)
        s.commit()
        s.refresh(cust)
        FIX["cust"] = cust.id
        proj = Project(name="Proj A", customer_id=cust.id, org_id=org_a.id, source_locale="en-US")
        s.add(proj)
        s.commit()
        s.refresh(proj)
        FIX["proj_a"] = proj.id
    for email, role, org, cust in (
        (ADMIN, Role.ADMIN, FIX["org_a"], None),
        (LING, Role.LINGUIST, FIX["org_a"], None),
        (BOUND, Role.LINGUIST, FIX["org_a"], FIX["cust"]),
        (ADMIN_A, Role.ADMIN, FIX["org_a"], None),
        (ADMIN_B, Role.ADMIN, FIX["org_b"], None),
        (LING_B, Role.LINGUIST, FIX["org_b"], None),
    ):
        security.create_user(email, email, role, PW, customer_id=cust, org_id=org)
    with Session(engine) as s:
        uid = {u.email: u.id for u in s.exec(select(User)).all()}
    for email, tag in ((ADMIN, "admin"), (ADMIN_A, "admin_a"), (ADMIN_B, "admin_b")):
        _r, raw = apikeys.create_key(uid[email], f"st-{tag}", scopes="api docs admin")
        FIX[f"hdr_{tag}"] = {"X-Loc-Token": raw}
    FIX["eng_a"] = engines.create_profile(
        "st-orga-embed", "local", base_url="http://127.0.0.1:9/v1", model="m", org_id=FIX["org_a"]
    ).id
    FIX["eng_b"] = engines.create_profile(
        "st-orgb-embed", "local", base_url="http://127.0.0.1:9/v1", model="m", org_id=FIX["org_b"]
    ).id
    FIX["eng_shared"] = engines.create_profile(
        "st-shared-embed", "local", base_url="http://127.0.0.1:9/v1", model="m"
    ).id
    settings.set_many(
        {
            "security_auth_required": "1",
            "remote_admin_enabled": "1",
            "tm_lock_ice": "1",
            "tm_empty_delivery_gate": "1",
            "semantic_tm_enabled": "0",
            "default_provider": "local",
        }
    )


def _set_gate(on: bool):
    # THROWAWAY data dir only (init_env): multi-org is never enabled on a real install.
    assert "loctms_sec_locos2_settings_" in os.environ["LOC_TMS_DATA_DIR"]
    settings.set_many({"multi_org_enabled": "1" if on else "0"})
    assert access.multi_org_active() is on


def _login(email) -> TestClient:
    c = TestClient(app)
    c.get("/auth/login")
    pre = session_data(c).get("csrf")
    r = c.post(
        "/auth/login",
        data={"email": email, "password": PW, "next": "/", "csrf_token": pre},
        follow_redirects=False,
    )
    assert r.status_code == 303, (email, r.status_code)
    c.get("/")
    csrf_for(c)
    return c


# --------------------------------------------------------------------------- #
def test_1_customer_bound_linguist_setup_ai_900():
    _set_gate(False)
    c = _login(BOUND)
    before = {
        k: settings.get(k)
        for k in (
            "default_provider",
            "model_openai",
            "tm_lock_ice",
            "tm_empty_delivery_gate",
        )
    }
    r = c.post(
        "/setup-ai",
        data={"default_provider": "openai", "model_openai": "bound-chosen-model"},
        follow_redirects=False,
    )
    assert r.status_code == 403, r.status_code
    r = c.post("/setup-ai/tm", data={}, follow_redirects=False)
    assert r.status_code == 403, r.status_code
    after = {k: settings.get(k) for k in before}
    assert after == before, (before, after)
    # Control: an unbound linguist keeps the card (multi-org off).
    u = _login(LING)
    r = u.post("/setup-ai/tm", data={"tm_lock_ice": "1"}, follow_redirects=False)
    assert r.status_code == 303, r.status_code
    assert settings.get("tm_empty_delivery_gate") == "0"
    settings.set_many({"tm_empty_delivery_gate": "1"})
    print("  [1] #900 a customer-bound linguist cannot change install-wide Setup AI settings")
    RAN.append("test_1_customer_bound_linguist_setup_ai_900")


def test_3_s3_region_host_only():
    _set_gate(False)
    api = TestClient(app)
    before = settings.get("blobstore_s3_region")
    r = api.post(
        "/api/admin/config",
        headers=FIX["hdr_admin"],
        json={"settings": {"blobstore_s3_region": "us-east-1;bad region"}, "confirm": True},
    )
    assert r.status_code == 400, (r.status_code, r.text[:200])
    assert settings.get("blobstore_s3_region") == before
    print("  [3] blobstore_s3_region is host-only over /api (no boot-bricking value)")
    RAN.append("test_3_s3_region_host_only")


def test_5_install_config_reads_host_only():
    settings.set_many({"ldap_bind_dn": "cn=svc-ldap-marker,dc=host", "smtp_host": "relay.host"})
    _set_gate(True)
    c = _login(ADMIN_B)
    r = c.get("/security")
    assert r.status_code == 403, r.status_code
    assert "svc-ldap-marker" not in r.text
    api = TestClient(app)
    hdr = FIX["hdr_admin_b"]
    for path in ("/api/admin/ldap", "/api/admin/oidc", "/api/admin/smtp"):
        r = api.get(path, headers=hdr)
        assert r.status_code == 403, (path, r.status_code)
    r = api.get("/api/admin/config", headers=hdr)
    assert r.status_code == 200, r.status_code
    got = r.json()["settings"]
    for key in ("ldap_bind_dn", "smtp_host", "sso_client_id", "login_trusted_networks"):
        assert key not in got, key
    assert "svc-ldap-marker" not in r.text
    assert "default_source_locale" in got  # non-security config still reads
    _set_gate(False)
    c = _login(ADMIN)
    r = c.get("/security")
    assert r.status_code == 200 and "svc-ldap-marker" in r.text, r.status_code
    r = api.get("/api/admin/ldap", headers=FIX["hdr_admin"])
    assert r.status_code == 200 and "svc-ldap-marker" in r.text, r.status_code
    r = api.get("/api/admin/config", headers=FIX["hdr_admin"])
    assert r.json()["settings"]["ldap_bind_dn"] == "cn=svc-ldap-marker,dc=host"
    print("  [5] under multi-org the install's identity and mail config is a host view")
    RAN.append("test_5_install_config_reads_host_only")


def test_7_run2_install_wide_keys_refused():
    _set_gate(True)
    api = TestClient(app)
    for key, value in (
        ("prompt_tap_ttl_days", "1"),
        ("prompt_tap_orphan_reap_hours", "1"),
        ("export_tag_damage_policy", "ship"),
        ("data_export_signed_url_ttl", "604800"),
        ("workflow_total_step_cap", "100000"),
        ("default_provider", f"engine:{FIX['eng_b']}"),
    ):
        before = settings.get(key)
        r = api.post(
            "/api/admin/config",
            headers=FIX["hdr_admin_b"],
            json={"settings": {key: value}, "confirm": True},
        )
        assert r.status_code in (400, 403), (key, r.status_code, r.text[:200])
        assert settings.get(key) == before, key
    ab = _login(ADMIN_B)
    feat = next(f for f in features.FEATURES if f.setting_key in settings.DEFAULTS)
    before = settings.get(feat.setting_key)
    r = ab.post(
        f"/settings/features/{feat.slug}",
        data={"enabled": "0" if feat.is_enabled() else "1"},
        follow_redirects=False,
    )
    assert r.status_code == 403, r.status_code
    assert settings.get(feat.setting_key) == before
    print("  [7] run-2 install-wide keys (#901 #902 and the lows) are refused under multi-org")
    RAN.append("test_7_run2_install_wide_keys_refused")


def main():
    _fixture()
    try:
        test_1_customer_bound_linguist_setup_ai_900()
        test_3_s3_region_host_only()
        test_5_install_config_reads_host_only()
        test_7_run2_install_wide_keys_refused()
    finally:
        settings.set_many({"multi_org_enabled": "0"})
    expected = sorted(n for n in globals() if n.startswith("test_"))
    assert sorted(RAN) == expected, (sorted(RAN), expected)
    print(f"verify_sec_locos2_settings: {len(RAN)} checks OK")


if __name__ == "__main__":
    main()
