"""Multi-org tenancy fixes from the 2026-11 security review (offline, throwaway dir).

Under an ACTIVE multi-org gate an org admin, manager or linguist is a tenant of ONE org.
Each case below was a cross-org read or write; each asserts the refusal and, where it
matters, that the gate-off behaviour is unchanged.

  [1] #830 install-wide settings: the shared cloud provider key, feature flags, the
      install name and the sweep windows are refused to an org admin on the web and /api.
  [3] #818 the install default engine: an org linguist cannot set it, and the host cannot
      make an org-owned engine the install default under multi-org (a shared one is fine).
  [4] #820 the /api translate doors answer another org's engine:<id> exactly like a
      missing one, and no request reaches that engine.
  [5] #829 a customer default cannot name another org's segmentation profile (same answer
      as a missing id), a planted one is not resolved or named on read-back, and the
      customer default ENGINE is ringed by the customer's org too.
  [6] #831 the Settings page lists only the caller's org's customers, and a foreign
      customer id answers like a missing one when creating a segmentation profile.
  [7] #834 the Enterprise panel and its live preflight are refused to an org admin.
  [8] #817 an org admin's engine targets and Setup AI probes get the public egress policy:
      loopback is refused and nothing reaches a loopback listener; the host CLI door keeps
      the local-engine policy.
  [9] gate OFF: the same doors behave as before.
  [10] #818 the runtime engine resolution is ringed by org.
  [11] #817 a tenant engine dials under the public egress policy at run time.

Documented in: docs/architecture/tenancy-confinement.md
"""

import http.server
import logging
import os
import sys
import threading
from typing import ClassVar

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos2_mo_")

for _n in ("httpx", "httpcore"):
    logging.getLogger(_n).setLevel(logging.WARNING)

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app import features
from app.db import engine, init_db
from app.main import app
from app.models import Customer, Document, Organization, Project, Role, Segment, User
from app.services import (
    access,
    apikeys,
    engines,
    security,
    segmentation_profiles,
    settings,
)
from tests._csrf import csrf_for, session_data

PW = "SecLocos2-Multiorg-Pass-2026-x"  # pregate: allow-secret throwaway fixture login
ADMIN_A = "sec2mo-admin-a@example.com"
ADMIN_B = "sec2mo-admin-b@example.com"
LING_A = "sec2mo-ling-a@example.com"
LING_B = "sec2mo-ling-b@example.com"
MGR_B = "sec2mo-mgr-b@example.com"
CUST_A_NAME = "ZZ-OrgA-Confidential-Client"

FIX: dict = {}
RAN: list = []


# --- a loopback stand-in for an engine server: counts every request ------------------- #
class _Hits(http.server.BaseHTTPRequestHandler):
    log: ClassVar[list] = []

    def _answer(self):
        _Hits.log.append((self.command, self.path))
        body = b'{"data":[{"id":"internal-only-model-marker"}]}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _answer
    do_POST = _answer

    def log_message(self, *_a):
        return


def _start_listener() -> int:
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Hits)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    FIX["srv"] = srv
    return srv.server_address[1]


def _fixture():
    init_db()
    with Session(engine) as s:
        org_a = Organization(name="Org A sec2")
        org_b = Organization(name="Org B sec2")
        s.add(org_a)
        s.add(org_b)
        s.commit()
        s.refresh(org_a)
        s.refresh(org_b)
        FIX["org_a"], FIX["org_b"] = org_a.id, org_b.id
    for email, role, org in (
        (ADMIN_A, Role.ADMIN, FIX["org_a"]),
        (ADMIN_B, Role.ADMIN, FIX["org_b"]),
        (LING_A, Role.LINGUIST, FIX["org_a"]),
        (LING_B, Role.LINGUIST, FIX["org_b"]),
        (MGR_B, Role.MANAGER, FIX["org_b"]),
    ):
        security.create_user(email, email, role, PW, org_id=org)
    with Session(engine) as s:
        for key, name in (("a", CUST_A_NAME), ("b", "OrgB Client")):
            org_id = FIX[f"org_{key}"]
            cust = Customer(name=name, org_id=org_id)
            s.add(cust)
            s.commit()
            s.refresh(cust)
            proj = Project(
                name=f"Proj {key}", customer_id=cust.id, org_id=org_id, source_locale="en-US"
            )
            s.add(proj)
            s.commit()
            s.refresh(proj)
            doc = Document(project_id=proj.id, filename=f"doc_{key}.md", fmt="md")
            s.add(doc)
            s.commit()
            s.refresh(doc)
            s.add(
                Segment(
                    document_id=doc.id,
                    target_locale="fr-FR",
                    source_text="ORG-A-CONFIDENTIAL sentence.",
                )
            )
            s.commit()
            FIX[f"cust_{key}"], FIX[f"proj_{key}"], FIX[f"doc_{key}"] = cust.id, proj.id, doc.id
        uid = {u.email: u.id for u in s.exec(select(User)).all()}
    _r, raw = apikeys.create_key(uid[ADMIN_A], "sec2-a", scopes="api docs admin")
    FIX["hdr_admin_a"] = {"X-Loc-Token": raw}
    _r, raw = apikeys.create_key(uid[LING_A], "sec2-ling-a", scopes="api docs")
    FIX["hdr_ling_a"] = {"X-Loc-Token": raw}
    _r, raw = apikeys.create_key(uid[ADMIN_B], "sec2-b", scopes="api docs admin")
    FIX["hdr_admin_b"] = {"X-Loc-Token": raw}
    port = _start_listener()
    FIX["loop_url"] = f"http://127.0.0.1:{port}/v1"
    # Host-created engines (no request door): an org-B-owned local engine on the
    # stand-in, and a shared (org NULL) one.
    FIX["eng_b"] = engines.create_profile(
        "sec2-orgb-engine", "local", base_url=FIX["loop_url"], model="m", org_id=FIX["org_b"]
    ).id
    FIX["eng_shared"] = engines.create_profile(
        "sec2-shared-engine", "local", base_url=FIX["loop_url"], model="m"
    ).id
    # Org B's own segmentation profile (global within org B).
    FIX["seg_b"] = segmentation_profiles.create_profile(
        "OrgB rules for ClientZ", org_id=FIX["org_b"]
    ).id
    settings.set_secret("cloud_key_openai_enc", "sk-host-key-HOST")
    settings.set_many(
        {
            "security_auth_required": "1",
            "remote_admin_enabled": "1",
            "blobstore_s3_bucket": "host-bucket-marker-xyz",
        }
    )


def _set_gate(on: bool):
    # THROWAWAY data dir only (init_env): multi-org is never enabled on a real install.
    assert "loctms_sec_locos2_mo_" in os.environ["LOC_TMS_DATA_DIR"]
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
    c.get("/settings" if email != LING_B and email != MGR_B else "/")
    csrf_for(c)
    return c


def _feature_slug() -> str:
    for f in features.FEATURES:
        if f.slug == "images":
            return f.slug
    return next(f.slug for f in features.FEATURES if f.setting_key in settings.DEFAULTS)


# --------------------------------------------------------------------------- #
def test_1_install_wide_settings_refused_830():
    _set_gate(True)
    c = _login(ADMIN_B)
    key_before = settings.get("cloud_key_openai_enc")
    r = c.post("/setup-ai/keys/openai", data={"api_key": "sk-orgB-EVIL"}, follow_redirects=False)
    assert r.status_code == 403, r.status_code
    r = c.post("/setup-ai/keys/openai/delete", follow_redirects=False)
    assert r.status_code == 403, r.status_code
    assert settings.get("cloud_key_openai_enc") == key_before, "the shared key changed"
    slug = _feature_slug()
    feat = features._BY_SLUG[slug]
    flag_before = settings.get(feat.setting_key)
    r = c.post(
        f"/settings/features/{slug}",
        data={"enabled": "0" if feat.is_enabled() else "1"},
        follow_redirects=False,
    )
    assert r.status_code == 403, r.status_code
    assert settings.get(feat.setting_key) == flag_before, "an org admin flipped a feature flag"
    name_before = settings.get("org_name")
    r = c.post(
        "/settings",
        data={
            "org_name": "OrgB-was-here",
            "default_provider": settings.get("default_provider"),
            "default_source_locale": settings.get("default_source_locale") or "en-US",
            "brand_name": settings.get("brand_name") or "",
            "brand_llmemory": settings.get("brand_llmemory") or "",
            "brand_ledger": settings.get("brand_ledger") or "",
            "glossary_prompt_token_cap": settings.get("glossary_prompt_token_cap"),
        },
        follow_redirects=False,
    )
    assert r.status_code == 403, r.status_code
    assert settings.get("org_name") == name_before
    api = TestClient(app)
    for key, value in (
        ("project_auto_close_days", "1"),
        ("prompt_tap_ttl_days", "1"),
        ("connector_disabled_kinds", "airtable"),
        ("sync_scheduler_enabled", "0"),
    ):
        before = settings.get(key)
        r = api.post(
            "/api/admin/config",
            headers=FIX["hdr_admin_b"],
            json={"settings": {key: value}, "confirm": True},
        )
        assert r.status_code == 403, (key, r.status_code, r.text[:200])
        assert settings.get(key) == before, key
    # Per-object keys built at run time are not install-wide.
    assert not settings.is_install_wide_key("key_autounverify:7")
    print("  [1] #830 shared key, feature flags, install name and sweep windows are host-only")
    RAN.append("test_1_install_wide_settings_refused_830")


def test_3_install_default_engine_818():
    _set_gate(True)
    before = settings.get("default_provider")
    c = _login(LING_B)
    r = c.post(
        "/setup-ai",
        data={"default_provider": f"engine:{FIX['eng_b']}"},
        follow_redirects=False,
    )
    assert r.status_code in (400, 403), r.status_code
    assert settings.get("default_provider") == before, "an org linguist set the install default"
    # The host (no request door) cannot make an org-owned engine the install default...
    try:
        settings.validate_value("default_provider", f"engine:{FIX['eng_b']}")
    except settings.InvalidSettingValue as exc:
        assert "belongs to one organization" in str(exc), exc
    else:
        raise AssertionError("an org-owned engine was accepted as the install default")
    # ...but a shared engine is still fine.
    settings.validate_value("default_provider", f"engine:{FIX['eng_shared']}")
    print("  [3] #818 the install default engine is host-only and never an org-owned engine")
    RAN.append("test_3_install_default_engine_818")


def test_4_translate_doors_foreign_engine_820():
    _set_gate(True)
    api = TestClient(app)
    hits = len(_Hits.log)
    foreign, missing = f"engine:{FIX['eng_b']}", "engine:999999"
    answers = {}
    for ref in (foreign, missing):
        r = api.post(
            "/api/translate/text",
            headers=FIX["hdr_ling_a"],
            json={"text": "ORG-A-CONFIDENTIAL hello", "target_locale": "fr-FR", "provider": ref},
        )
        answers[ref] = (r.status_code, r.json().get("error", "").replace(ref, "REF"))
    assert answers[foreign] == answers[missing], answers
    assert answers[foreign][0] == 400, answers
    docs = {}
    for ref in (foreign, missing):
        r = api.post(
            f"/api/documents/{FIX['doc_a']}/translate",
            headers=FIX["hdr_admin_a"],
            json={"targets": ["fr-FR"], "provider": ref},
        )
        docs[ref] = (r.status_code, r.text.replace(ref, "REF"))
    assert docs[foreign] == docs[missing], docs
    assert docs[foreign][0] == 409, docs
    assert len(_Hits.log) == hits, ("a request reached org B's engine", _Hits.log[hits:])
    # The predicate: own org and shared engines are not foreign.
    assert engines.ref_foreign_to_org(foreign, FIX["org_a"])
    assert not engines.ref_foreign_to_org(foreign, FIX["org_b"])
    assert not engines.ref_foreign_to_org(f"engine:{FIX['eng_shared']}", FIX["org_a"])
    assert not engines.ref_foreign_to_org("claude", FIX["org_a"])
    print("  [4] #820 /api translate doors answer a foreign engine like a missing one")
    RAN.append("test_4_translate_doors_foreign_engine_820")


def test_5_customer_defaults_829():
    _set_gate(True)
    api = TestClient(app)
    cid = FIX["cust_a"]
    answers = {}
    for pid in (FIX["seg_b"], 987654):
        r = api.post(
            f"/api/customers/{cid}/defaults",
            headers=FIX["hdr_admin_a"],
            json={"segmentation_profile_id": pid},
        )
        answers[pid] = (r.status_code, r.json().get("error", "").replace(str(pid), "ID"))
    assert answers[FIX["seg_b"]] == answers[987654], answers
    assert answers[FIX["seg_b"]][0] == 400, answers
    with Session(engine) as s:
        assert s.get(Customer, cid).default_segmentation_profile_id is None
        # A reference planted before the fix is neither resolved nor named on read-back.
        cust = s.get(Customer, cid)
        cust.default_segmentation_profile_id = FIX["seg_b"]
        s.add(cust)
        s.commit()
        proj = s.get(Project, FIX["proj_a"])
        assert segmentation_profiles.resolve_profile(s, proj) is None
        summary = segmentation_profiles.resolve_profile_summary(s, proj)
        assert summary is None or summary[0] != FIX["seg_b"], summary
        cust = s.get(Customer, cid)
        cust.default_segmentation_profile_id = None
        s.add(cust)
        s.commit()
    # The customer default ENGINE: another org's engine answers like a missing one.
    eng = {}
    for ref in (f"engine:{FIX['eng_b']}", "engine:999999"):
        r = api.post(
            f"/api/customers/{cid}/defaults", headers=FIX["hdr_admin_a"], json={"provider": ref}
        )
        eng[ref] = (r.status_code, r.json().get("error", "").replace(ref.split(":")[1], "ID"))
    assert eng[f"engine:{FIX['eng_b']}"] == eng["engine:999999"], eng
    assert eng["engine:999999"][0] == 400, eng
    with Session(engine) as s:
        assert not (s.get(Customer, cid).default_provider or "").startswith("engine:")
    print("  [5] #829 customer defaults never name another org's profile or engine")
    RAN.append("test_5_customer_defaults_829")


def test_6_settings_customer_picker_831():
    _set_gate(True)
    c = _login(ADMIN_B)
    page = c.get("/settings").text
    assert CUST_A_NAME not in page, "org B's Settings page lists org A's customer"
    assert "OrgB Client" in page
    answers = {}
    for cid in (FIX["cust_a"], 987654):
        r = c.post(
            "/settings/segprofiles",
            data={"name": f"sec2-prof-{cid}", "customer_id": str(cid)},
            follow_redirects=False,
        )
        assert r.status_code == 303, r.status_code
        answers[cid] = r.headers.get("location", "").replace(str(cid), "ID")
    assert answers[FIX["cust_a"]] == answers[987654], answers
    assert "no%20such%20customer" in answers[987654] or "no+such+customer" in answers[987654]
    assert segmentation_profiles.name_taken(f"sec2-prof-{FIX['cust_a']}") is False
    print("  [6] #831 Settings lists only own-org customers; a foreign id reads as missing")
    RAN.append("test_6_settings_customer_picker_831")


def test_7_enterprise_panel_834():
    _set_gate(True)
    c = _login(ADMIN_A)
    r = c.get("/settings/enterprise")
    assert r.status_code == 403, r.status_code
    assert "host-bucket-marker-xyz" not in r.text
    assert "active admin" not in r.text
    r = c.post("/settings/enterprise/preflight", data={"feature": "scim"}, follow_redirects=False)
    assert r.status_code == 403, r.status_code
    print("  [7] #834 the Enterprise panel and its preflight are host-only under multi-org")
    RAN.append("test_7_enterprise_panel_834")


def test_8_engine_targets_public_policy_817():
    _set_gate(True)
    hits = len(_Hits.log)
    c = _login(ADMIN_B)
    r = c.post("/setup-ai/local/models", data={"base_url": FIX["loop_url"]})
    assert r.status_code == 200 and r.json().get("blocked") is True, r.text[:200]
    assert r.json().get("models") == []
    r = c.post("/setup-ai/local/test", data={"base_url": FIX["loop_url"], "local_model": "m"})
    assert r.json().get("ok") is False and r.json().get("blocked") is True, r.text[:200]
    r = c.post(
        "/setup-ai/engines",
        data={
            "name": "sec2-loop-engine",
            "kind": "openai_compatible",
            "base_url": FIX["loop_url"],
            "api_key": "k-dummy",
            "model": "m",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303 and "engine_error" in r.headers.get("location", ""), (
        r.status_code,
        r.headers.get("location"),
    )
    assert engines.get_by_name("sec2-loop-engine") is None, "a loopback engine was stored"
    # The org's stored loopback engine (planted by the host) cannot be probed by the tenant.
    r = c.post(f"/setup-ai/engines/{FIX['eng_b']}/models")
    assert r.json().get("blocked") is True and r.json().get("models") == [], r.text[:200]
    r = c.post(f"/setup-ai/engines/{FIX['eng_b']}/test", follow_redirects=False)
    assert "internal-only-model-marker" not in r.text
    assert len(_Hits.log) == hits, ("a tenant probe reached loopback", _Hits.log[hits:])
    # The host door (no request) keeps the local-engine policy.
    prof = engines.create_profile("sec2-host-loop", "local", base_url=FIX["loop_url"], model="m")
    assert prof.base_url == FIX["loop_url"]
    print("  [8] #817 org admin engine targets and probes get the public egress policy")
    RAN.append("test_8_engine_targets_public_policy_817")


def test_10_runtime_engine_ring_818():
    """A run inside org A's scope can never resolve org B's engine, even when the reference
    comes from an install-wide default planted directly by the host."""
    from app import config
    from app.services import ai_optout, providers

    _set_gate(True)
    hits = len(_Hits.log)
    ref = f"engine:{FIX['eng_b']}"
    for kind, scope in (
        ("project", {"project_id": FIX["proj_a"]}),
        ("document", {"document_id": FIX["doc_a"]}),
    ):
        with ai_optout.scope(**scope):
            try:
                providers.get_provider(ref)
            except providers.DeadEngineError as exc:
                assert "not live" in str(exc), exc
            else:
                raise AssertionError(f"org A's {kind} scope resolved org B's engine")
    # The planted install default (a row written before the fix) is refused the same way.
    old_default = config.DEFAULT_PROVIDER
    config.DEFAULT_PROVIDER = ref
    try:
        with ai_optout.scope(project_id=FIX["proj_a"]):
            try:
                providers.get_provider(None)
            except providers.DeadEngineError:
                pass
            else:
                raise AssertionError("the planted install default crossed the org ring")
    finally:
        config.DEFAULT_PROVIDER = old_default
    # Org B's own scope, a shared engine and an unscoped call still resolve.
    with ai_optout.scope(project_id=FIX["proj_b"]):
        providers.get_provider(ref)
    with ai_optout.scope(project_id=FIX["proj_a"]):
        providers.get_provider(f"engine:{FIX['eng_shared']}")
    providers.get_provider(ref)
    assert len(_Hits.log) == hits, _Hits.log[hits:]
    print("  [10] #818 run-time engine ring: a foreign org's engine reads as dead in a run")
    RAN.append("test_10_runtime_engine_ring_818")


def test_11_runtime_tenant_egress_817():
    """An org-owned engine dials under the public policy at run time (preflight plus the
    pinned, peer-checked transport), so a loopback target or a name that resolves to one is
    refused; the host allowlist still admits a private host; shared engines are unchanged."""
    from app.services import ai_optout, egress, providers
    from app.services import providers_common as pc

    _set_gate(True)
    hits = len(_Hits.log)
    with ai_optout.scope(project_id=FIX["proj_b"]):
        prov = providers.get_provider(f"engine:{FIX['eng_b']}")
        assert prov._tenant_egress is True
        try:
            prov.complete("ORG-B hello", model="m")
        except Exception as exc:  # the egress refusal, possibly wrapped by the provider
            chain, e = [], exc
            while e is not None:
                chain.append(str(e))
                e = e.__cause__ or e.__context__
            assert any("not a public address" in m for m in chain), chain
        else:
            raise AssertionError("an org-owned loopback engine was dialled at run time")
    assert len(_Hits.log) == hits, ("the tenant engine reached loopback", _Hits.log[hits:])
    assert providers.get_provider(f"engine:{FIX['eng_shared']}")._tenant_egress is False
    # DNS rebinding: a public-looking name that resolves to loopback.
    old_resolver = egress._RESOLVER
    egress._RESOLVER = lambda host: ["127.0.0.1"]
    try:
        with pc.tenant_egress(True):
            try:
                pc.local_engine_client_kwargs("http://rebind.example.test/v1", timeout=1)
            except egress.EgressBlocked as exc:
                # #1595: the tenant sees one fixed text; the reason stays on the cause.
                assert str(exc) == "Tenant engine target refused.", exc
                assert "non-public address" in str(exc.__cause__), exc.__cause__
            else:
                raise AssertionError("a rebinding name passed the tenant door")
            route = pc.local_engine_route_kwargs("http://rebind.example.test/v1")
            assert route["transport"].policy == egress.POLICY_PUBLIC, route
        # The host's own engines keep the local-engine policy.
        pc.local_engine_client_kwargs("http://rebind.example.test/v1", timeout=1)
    finally:
        egress._RESOLVER = old_resolver
    # The host allowlist is honoured for a tenant engine on a private host.
    with pc.tenant_egress(True):
        try:
            pc.local_engine_client_kwargs("http://10.9.9.9:1234/v1", timeout=1)
        except egress.EgressBlocked:
            pass
        else:
            raise AssertionError("a private tenant target passed without the allowlist")
        settings.set_many({"egress_private_allowlist": "10.9.9.9/32"})
        try:
            pc.local_engine_client_kwargs("http://10.9.9.9:1234/v1", timeout=1)
        finally:
            settings.set_many({"egress_private_allowlist": ""})
    print("  [11] #817 run-time tenant egress: public policy, rebinding refused, allowlist kept")
    RAN.append("test_11_runtime_tenant_egress_817")


def test_9_gate_off_unchanged():
    _set_gate(False)
    c = _login(ADMIN_B)
    r = c.post(
        "/setup-ai/keys/openai", data={"api_key": "sk-gate-off-key-ABCD"}, follow_redirects=False
    )
    assert r.status_code == 303, r.status_code
    assert settings.read_secret_setting("cloud_key_openai_enc").endswith("ABCD")
    r = c.get("/settings/enterprise")
    assert r.status_code == 200, r.status_code
    r = c.post("/setup-ai/local/models", data={"base_url": FIX["loop_url"]})
    assert r.json().get("blocked") is False, r.text[:200]
    assert "internal-only-model-marker" in r.text
    page = c.get("/settings").text
    assert CUST_A_NAME in page, "gate off: the picker lists every customer as before"
    settings.validate_value("default_provider", f"engine:{FIX['eng_b']}")
    assert not engines.ref_foreign_to_org(f"engine:{FIX['eng_b']}", FIX["org_a"])
    from app.services import ai_optout, providers

    with ai_optout.scope(project_id=FIX["proj_a"]):
        prov = providers.get_provider(f"engine:{FIX['eng_b']}")
    assert prov._tenant_egress is False, "gate off: no tenant egress"
    print("  [9] gate off: every door behaves as before")
    RAN.append("test_9_gate_off_unchanged")


def main():
    _fixture()
    try:
        test_1_install_wide_settings_refused_830()
        test_3_install_default_engine_818()
        test_4_translate_doors_foreign_engine_820()
        test_5_customer_defaults_829()
        test_6_settings_customer_picker_831()
        test_7_enterprise_panel_834()
        test_8_engine_targets_public_policy_817()
        test_10_runtime_engine_ring_818()
        test_11_runtime_tenant_egress_817()
    finally:
        settings.set_many({"multi_org_enabled": "0"})
    test_9_gate_off_unchanged()
    FIX["srv"].shutdown()
    declared = sorted(n for n in globals() if n.startswith("test_") and callable(globals()[n]))
    assert sorted(RAN) == declared, ("not every test ran", set(declared) - set(RAN))
    print("verify_sec_locos2_multiorg OK")


if __name__ == "__main__":
    main()
