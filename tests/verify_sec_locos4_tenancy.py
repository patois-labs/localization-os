"""Security run 4, tenancy group: regression tests.

  [1225] a scoped GDPR erase rewrites WorkflowStep.assignee_email on a step with no pinned
         glossary (the row is placed by its first non-null placement column).
  [1288] a scoped erase pins the subject's legacy NULL-org jobs to the subject's org first, so
         another org re-creating the freed address never takes them over.
  [1289] a scoped erase that leaves the subject's address outside the caller's org keeps it
         for the operator, whose later erase of the same uid finishes the sweep.

Final line: "SEC LOCOS4 TENANCY OK".
"""

import functools
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos4_ten_")

from sqlmodel import Session, select

from app.db import engine, init_db
from app.models import Customer, Organization, Project, Role, User
from app.services import access, security, settings

PW = "SecLocos4-Tenancy-Pass-2026-x"  # pregate: allow-secret throwaway fixture login
ADMIN_A = "sec4ten-admin-a@example.com"
ADMIN_B = "sec4ten-admin-b@example.com"

FIX: dict = {}
_RAN: list = []


def _ran(fn):
    """Record that a test_ function actually ran (checked at the end of main)."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        out = fn(*args, **kwargs)
        _RAN.append(fn.__name__)
        return out

    return wrapper


def _set_gate(on: bool):
    settings.set_many({"multi_org_enabled": "1" if on else "0"})
    settings.invalidate_cache()
    assert access.multi_org_active() is on


def _fixture():
    init_db()
    with Session(engine) as s:
        org_a = Organization(name="Org A ten4")
        org_b = Organization(name="Org B ten4")
        s.add(org_a)
        s.add(org_b)
        s.commit()
        s.refresh(org_a)
        s.refresh(org_b)
        FIX["org_a"], FIX["org_b"] = org_a.id, org_b.id
    security.create_user(ADMIN_A, ADMIN_A, Role.ADMIN, PW, org_id=FIX["org_a"])
    security.create_user(ADMIN_B, ADMIN_B, Role.ADMIN, PW, org_id=FIX["org_b"])
    with Session(engine) as s:
        for key in ("a", "b"):
            org_id = FIX[f"org_{key}"]
            cust = Customer(name=f"Ten4 client {key}", org_id=org_id)
            s.add(cust)
            s.commit()
            s.refresh(cust)
            proj = Project(
                name=f"Ten4 proj {key}",
                customer_id=cust.id,
                org_id=org_id,
                source_locale="en-US",
                target_locales="fr-FR",
            )
            s.add(proj)
            s.commit()
            s.refresh(proj)
            FIX[f"cust_{key}"], FIX[f"proj_{key}"] = cust.id, proj.id
    settings.set_many({"security_auth_required": "1"})
    settings.invalidate_cache()


def _uid(email):
    with Session(engine) as s:
        return s.exec(select(User).where(User.email == email)).first().id


@_ran
def test_1225_scoped_erase_reaches_unpinned_step():
    from app.models import Glossary, Workflow, WorkflowStep
    from app.services import gdpr_common

    _set_gate(True)
    addr = "reviewer-1225@a.test"
    security.create_user(addr, addr, Role.LINGUIST, PW, org_id=FIX["org_a"])
    with Session(engine) as s:
        gl = Glossary(name="Ten4 gl", org_id=FIX["org_a"])
        wf = Workflow(name="Ten4 wf 1225", org_id=FIX["org_a"])
        s.add(gl)
        s.add(wf)
        s.commit()
        s.refresh(gl)
        s.refresh(wf)
        loose = WorkflowStep(workflow_id=wf.id, step_type="human_review", assignee_email=addr)
        pinned = WorkflowStep(
            workflow_id=wf.id, step_type="human_review", assignee_email=addr, glossary_id=gl.id
        )
        s.add(loose)
        s.add(pinned)
        s.commit()
        ids = (loose.id, pinned.id)
    ok, msg = gdpr_common.erase_user(_uid(addr), ADMIN_A, caller_org_id=FIX["org_a"])
    assert ok, msg
    with Session(engine) as s:
        for sid in ids:
            got = s.get(WorkflowStep, sid).assignee_email
            assert got != addr, (sid, got)
    _set_gate(False)
    print("  [1225] scoped erase rewrites the assignee of an unpinned review step")


@_ran
def test_1288_null_org_jobs_pinned_on_scoped_erase():
    from app.models import Job
    from app.services import gdpr_common, jobs

    _set_gate(True)
    addr = "legacy-1288@a.test"
    security.create_user(addr, addr, Role.LINGUIST, PW, org_id=FIX["org_a"])
    with Session(engine) as s:
        job = Job(kind="note", payload={}, created_by=addr, org_id=None)
        s.add(job)
        s.commit()
        jid = job.id
    with Session(engine) as s:
        assert jobs.job_org_id(s.get(Job, jid)) == FIX["org_a"]
    ok, msg = gdpr_common.erase_user(_uid(addr), ADMIN_A, caller_org_id=FIX["org_a"])
    assert ok, msg
    # org B re-creates the freed address
    security.create_user(addr, addr, Role.LINGUIST, PW, org_id=FIX["org_b"])
    with Session(engine) as s:
        row = s.get(Job, jid)
        assert row.org_id == FIX["org_a"], row.org_id
        assert row.created_by != addr, row.created_by
        assert jobs.job_org_id(row) == FIX["org_a"]
    _set_gate(False)
    print("  [1288] legacy NULL-org jobs stay with the erased user's org")


@_ran
def test_1289_operator_finishes_scoped_erase():
    from app.models import Setting
    from app.services import gdpr_common

    _set_gate(True)
    addr = "moved-1289@x.test"
    security.create_user(addr, addr, Role.LINGUIST, PW, org_id=FIX["org_b"])
    with Session(engine) as s:
        pb = Project(name="1289 b", org_id=FIX["org_b"], created_by=addr, customer_id=FIX["cust_b"])
        s.add(pb)
        s.commit()
        pb_id = pb.id
    uid = _uid(addr)
    with Session(engine) as s:
        u = s.get(User, uid)
        if u.org_id != FIX["org_a"]:
            u.org_id = FIX["org_a"]
            s.add(u)
            s.commit()
    ok, msg = gdpr_common.erase_user(uid, ADMIN_A, caller_org_id=FIX["org_a"])
    assert ok, msg
    with Session(engine) as s:
        assert s.get(Project, pb_id).created_by == addr, "scoped erase stays in org A"
        assert s.get(Setting, f"gdpr_erase_pending:{uid}") is not None
    ok, msg = gdpr_common.erase_user(uid, "operator", caller_org_id=None)
    assert ok, msg
    with Session(engine) as s:
        assert s.get(Project, pb_id).created_by != addr, msg
        assert s.get(Setting, f"gdpr_erase_pending:{uid}") is None, "pending address removed"
    # an erase with nothing outside the org keeps no address
    addr2 = "plain-1289@a.test"
    security.create_user(addr2, addr2, Role.LINGUIST, PW, org_id=FIX["org_a"])
    uid2 = _uid(addr2)
    ok, msg = gdpr_common.erase_user(uid2, ADMIN_A, caller_org_id=FIX["org_a"])
    assert ok, msg
    with Session(engine) as s:
        assert s.get(Setting, f"gdpr_erase_pending:{uid2}") is None
    _set_gate(False)
    print("  [1289] the operator erase finishes a scoped erase's rows in another org")


@_ran
def test_1240_full_text_run_stops_after_delete():
    from app.models import Document, Segment, TransMode
    from app.services import translate
    from app.services.providers import register_provider
    from app.services.providers_common import Provider
    from app.services.translate_hub2 import DocumentGoneError

    state = {"armed": True, "doc": None, "victim": None}

    def _delete_and_reuse():
        with Session(engine) as s:
            for seg in s.exec(select(Segment).where(Segment.document_id == state["doc"])).all():
                s.delete(seg)
            s.commit()
            s.delete(s.get(Document, state["doc"]))
            s.commit()
        with Session(engine) as s:
            vdoc = Document(project_id=FIX["proj_b"], filename="victim.txt", fmt="txt")
            s.add(vdoc)
            s.commit()
            s.refresh(vdoc)
            vseg = Segment(
                id=state["own"],  # ids are never reused now (run 5): take it
                document_id=vdoc.id,
                target_locale="es-ES",
                order_index=0,
                source_text="VICTIM CONFIDENTIAL 0",
                target_text="",
                status="new",
            )
            s.add(vseg)
            s.commit()
            state["victim"] = vseg.id

    class Slow(Provider):
        name = "sec4gone"

        def complete(self, prompt, system=None, task=None, payload=None, **kw):
            if state["armed"]:
                state["armed"] = False
                _delete_and_reuse()
            return "ATTACKER-CONTROLLED OUTPUT"

    register_provider("sec4gone", Slow())
    with Session(engine) as s:
        proj = Project(
            name="Gone FT", org_id=FIX["org_a"], source_locale="en-US", default_provider="sec4gone"
        )
        s.add(proj)
        s.commit()
        s.refresh(proj)
        doc = Document(project_id=proj.id, filename="a.txt", fmt="txt", mode=TransMode.FULL_TEXT)
        s.add(doc)
        s.commit()
        s.refresh(doc)
        seg = Segment(
            document_id=doc.id,
            target_locale="es-ES",
            order_index=0,
            source_text="Org A body.",
            target_text="",
            status="new",
        )
        s.add(seg)
        s.commit()
        own_id = seg.id
        state["own"] = own_id
        state["doc"] = doc.id
        try:
            list(translate.pretranslate_stream(s, doc.id, "es-ES"))
        except DocumentGoneError:
            pass
        else:
            raise AssertionError("the full-text run went on after its document was deleted")
    assert state["victim"] == own_id, "the fixture did not reuse the freed Segment id"
    with Session(engine) as s:
        v = s.get(Segment, state["victim"])
        assert v.target_text == "" and v.status == "new", (v.target_text, v.status)
    print("  [1240] a full-text run whose document is deleted never writes a reused segment")


def _reuse_connection(cid, kind, cfg, secret):
    """Delete connection `cid` (the newest), then let org B create one that takes its id."""
    from app.services.connectors import store as cstore

    cstore.delete(cid)
    other = cstore.create(kind, "Org B conn", cfg, secret, actor=ADMIN_B, org_id=FIX["org_b"])
    from app.models import Connection

    # ids are never reused now (AUTOINCREMENT, run 5): move the new row onto the freed id.
    assert other.id != cid, ("SQLite reused a deleted connection id", other.id, cid)
    with engine.begin() as c:
        c.exec_driver_sql("UPDATE connection SET id = ? WHERE id = ?", (cid, other.id))

    with Session(engine) as s:
        row = s.get(Connection, cid)
        row.project_id = FIX["proj_b"]
        row.status = "connected"
        row.last_message = "org B own status"
        s.add(row)
        s.commit()
    return other


def _docs_b() -> int:
    from app.models import Document

    with Session(engine) as s:
        return len(s.exec(select(Document).where(Document.project_id == FIX["proj_b"])).all())


def _org_b_untouched(cid, hash_key, docs_before):
    from app.models import Connection, SyncLog

    with Session(engine) as s:
        row = s.get(Connection, cid)
        assert row.org_id == FIX["org_b"]
        assert row.project_id == FIX["proj_b"], row.project_id
        assert row.last_message == "org B own status", row.last_message
        assert hash_key not in (row.config or {}), row.config
        assert not s.exec(select(SyncLog).where(SyncLog.connection_id == cid)).all()
    assert _docs_b() == docs_before, "a document was materialised in org B's project"


@_ran
def test_1216_flow_stops_when_connection_replaced():
    import httpx

    from app.services.connectors import store as cstore

    cfg = {
        "base_url": "http://akeneo.test",
        "content_types": "product",
        "source_locale": "en_US",
        "target_locales": "fr_FR",
    }
    conn = cstore.create(
        "akeneo", "Org A akeneo", cfg, {"access_token": "tok"}, actor=ADMIN_A, org_id=FIX["org_a"]
    )
    cid = conn.id
    patches = []
    state = {"swapped": False}

    def handler(req):
        rest = req.url.path[len("/api/rest/v1") :]
        if req.method == "PATCH":
            patches.append(rest)
            return httpx.Response(204)
        if rest == "/locales":
            items = [{"code": "en_US", "enabled": True}, {"code": "fr_FR", "enabled": True}]
        elif rest == "/channels":
            items = [{"code": "ecommerce"}]
        elif rest == "/attributes":
            items = [
                {"code": "name", "type": "pim_catalog_text", "localizable": True, "scopable": False}
            ]
        elif rest == "/products-uuid":
            if not state["swapped"]:
                state["swapped"] = True
                _reuse_connection(cid, "akeneo", cfg, {"access_token": "org-b-tok"})
            items = [
                {
                    "uuid": "p1",
                    "values": {
                        "name": [{"locale": "en_US", "scope": None, "data": "Attacker record"}]
                    },
                    "updated": "2026-07-05T10:00:00+00:00",
                }
            ]
        elif rest == "/product-models":
            items = []
        else:
            return httpx.Response(404, json={"message": rest})
        return httpx.Response(200, json={"_embedded": {"items": items}})

    docs_before = _docs_b()
    ok, msg, _summary = cstore.akeneo_translate(
        cid, actor=ADMIN_A, transport=httpx.MockTransport(handler)
    )
    assert state["swapped"], "discovery never ran"
    assert not ok and "deleted" in msg, msg
    assert not patches, patches
    _org_b_untouched(cid, "akeneo_hashes", docs_before)
    print("  [1216] a connector run whose connection is replaced stops before stage 5")


@_ran
def test_1275_airtable_run_stops_when_connection_replaced():
    import json as _json

    import httpx

    from app.services import translate
    from app.services.connectors import store as cstore

    cfg = {
        "source_field": "Notes",
        "naming_pattern": "{src} ({loc})",
        "source_locale": "en-US",
        "base_id": "appT4",
        "table": "Content",
    }
    conn = cstore.create(
        "airtable",
        "Org A airtable",
        cfg,
        {"api_key": "patA"},
        actor=ADMIN_A,
        org_id=FIX["org_a"],
    )
    cid = conn.id
    patched = []

    def handler(req):
        path = req.url.path
        if req.method == "GET" and path == "/v0/meta/bases/appT4/tables":
            return httpx.Response(
                200,
                json={
                    "tables": [
                        {
                            "id": "tbl1",
                            "name": "Content",
                            "fields": [
                                {"name": "Notes", "type": "multilineText"},
                                {"name": "Notes (es-MX)", "type": "multilineText"},
                            ],
                        }
                    ]
                },
            )
        if req.method == "GET" and path.startswith("/v0/appT4/"):
            return httpx.Response(
                200, json={"records": [{"id": "recA", "fields": {"Notes": "Hello there."}}]}
            )
        if req.method == "PATCH":
            patched.append(_json.loads(req.content))
            return httpx.Response(200, json={"records": []})
        return httpx.Response(404, json={"path": path})

    orig = translate.pretranslate_document

    def swap_then_translate(s, doc_id, loc, *a, **kw):
        translate.pretranslate_document = orig
        _reuse_connection(cid, "airtable", {**cfg, "base_id": "appB"}, {"api_key": "patB"})
        return orig(s, doc_id, loc, *a, **kw)

    translate.pretranslate_document = swap_then_translate
    try:
        ok, msg, _summary = cstore.dynamic_translate(
            cid, base_id="appT4", table="Content", transport=httpx.MockTransport(handler)
        )
    finally:
        translate.pretranslate_document = orig
    assert not ok and "deleted" in msg, msg
    assert not patched, patched
    from app.models import Connection, SyncLog

    with Session(engine) as s:
        row = s.get(Connection, cid)
        assert row.org_id == FIX["org_b"] and row.last_message == "org B own status"
        assert not s.exec(select(SyncLog).where(SyncLog.connection_id == cid)).all()
    print("  [1275] an Airtable run whose connection is replaced during MT writes nothing")


@_ran
def test_1305_invite_dies_with_creator_org_move():
    from app.models import Invite

    _set_gate(True)
    adm = "mover-1305@a.test"
    security.create_user(adm, adm, Role.ADMIN, PW, org_id=FIX["org_a"])
    inv = security.create_invite("plant-1305@a.test", Role.ADMIN, adm, org_id=FIX["org_a"])
    assert security.get_invite(inv.token) is not None
    with Session(engine) as s:
        access.move_user_to_org(s, _uid(adm), FIX["org_b"])
    assert security.get_invite(inv.token) is None, "invite survives the creator's org move"
    with Session(engine) as s:
        assert s.get(Invite, inv.id).revoked_at is not None
    # an invite left from before the fix (not revoked) is refused at read time too
    with Session(engine) as s:
        row = Invite(
            email="old-1305@a.test",
            role=Role.ADMIN,
            token="t-1305-old",
            created_by=adm,
            org_id=FIX["org_a"],
            expires_at=s.get(Invite, inv.id).expires_at,
        )
        s.add(row)
        s.commit()
    assert security.get_invite("t-1305-old") is None
    _set_gate(False)
    print("  [1305] a moved admin's invitations into the old org are dead")


@_ran
def test_1284_profile_names_per_org():
    from app.services import engines
    from app.services import segmentation_profiles as segp

    _set_gate(True)
    key = "fixture-deepl-key:fx"  # pregate: allow-secret fake fixture credential
    engines.create_profile("Contoso 1284", "deepl", api_key=key, org_id=FIX["org_b"])
    # org A may use the same name: the create tells it nothing about org B
    mine = engines.create_profile("Contoso 1284", "deepl", api_key=key, org_id=FIX["org_a"])
    try:
        engines.create_profile("Contoso 1284", "deepl", api_key=key, org_id=FIX["org_a"])
    except ValueError as exc:
        assert "already exists" in str(exc)
    else:
        raise AssertionError("a same-org duplicate engine name was accepted")
    other = engines.create_profile("Other 1284", "deepl", api_key=key, org_id=FIX["org_b"])
    engines.update_profile(mine.id, name="Other 1284")  # rename onto org B's name
    assert other.id != mine.id
    segp.create_profile("Ruleset 1284", org_id=FIX["org_b"])
    segp.create_profile("Ruleset 1284", org_id=FIX["org_a"])
    try:
        segp.create_profile("Ruleset 1284", org_id=FIX["org_a"])
    except segp.SegProfileError as exc:
        assert "already exists" in str(exc)
    else:
        raise AssertionError("a same-org duplicate segmentation profile name was accepted")
    _set_gate(False)
    print("  [1284] engine and segmentation profile names are checked per org")


def _login(email):
    from fastapi.testclient import TestClient

    from app.main import app
    from tests._csrf import csrf_for

    c = TestClient(app, raise_server_exceptions=False)
    csrf_for(c)
    r = c.post(
        "/auth/login", data={"email": email, "password": PW, "next": "/"}, follow_redirects=False
    )
    assert r.status_code == 303, (email, r.status_code)
    csrf_for(c)
    return c


def _put_setting(key, value):
    from app.models import Setting

    with Session(engine) as s:
        row = s.get(Setting, key) or Setting(key=key)
        row.value = value
        s.add(row)
        s.commit()
    settings.invalidate_cache()
    settings.apply_to_config()


@_ran
def test_1316_setup_ai_host_urls_redacted_for_tenants():
    _put_setting("local_base_url", "http://127.0.0.1:1234/v1?key=LLTOKEN1316")
    _set_gate(True)
    r = _login(ADMIN_A).get("/setup-ai")
    assert r.status_code == 200, r.status_code
    assert "LLTOKEN1316" not in r.text
    _set_gate(False)
    r = _login(ADMIN_A).get("/setup-ai")
    assert "LLTOKEN1316" in r.text, "single-tenant admin still sees the URL whole"
    _put_setting("local_base_url", "")
    print("  [1316] /setup-ai redacts the host URLs for tenant admins under multi-org")


@_ran
def test_1317_spend_save_refused_before_compare():
    from app.models import AuditLog

    _put_setting("spend_cap_usd", "250")
    _set_gate(True)
    c = _login(ADMIN_A)
    answers = []
    for guess in ("250", "100"):
        r = c.post("/setup-ai/spend", data={"spend_cap_usd": guess}, follow_redirects=False)
        answers.append(r.status_code)
    assert answers == [403, 403], answers
    with Session(engine) as s:
        rows = s.exec(select(AuditLog).where(AuditLog.action == "spend.cap_set")).all()
        assert not rows, "a refused guess wrote spend.cap_set"
    _set_gate(False)
    _put_setting("spend_cap_usd", "0")
    print("  [1317] a tenant's spend-cap save is refused whatever the guess")


@_ran
def test_1322_audit_verify_host_only():
    from fastapi.testclient import TestClient

    from app.main import app
    from app.services import apikeys

    _set_gate(True)
    _r, raw = apikeys.create_key(_uid(ADMIN_A), "ten4-a", scopes="api docs admin")
    api = TestClient(app, raise_server_exceptions=False)
    r = api.get("/api/audit/verify", headers={"X-Loc-Token": raw})
    assert r.status_code == 403, (r.status_code, r.text[:200])
    page = _login(ADMIN_A).get("/audit?verify=1")
    assert page.status_code == 200, page.status_code
    assert "Chain intact" not in page.text and "Chain broken" not in page.text
    assert "Scheduled chain check" not in page.text and "verify=1" not in page.text
    _set_gate(False)
    r = api.get("/api/audit/verify", headers={"X-Loc-Token": raw})
    assert r.status_code == 200 and "checked" in r.json(), r.text[:200]
    print("  [1322] audit chain verify is a host read under multi-org")


@_ran
def test_1285_tenant_engine_refusals_identical():
    from app.services import egress

    names = ["10.9.8.7", "127.0.0.1", "169.254.1.1", "nx-1285.invalid"]

    def fake_resolve(host):
        if host == "nx-1285.invalid":
            raise OSError("NXDOMAIN")
        return [host]

    orig = egress._RESOLVER
    egress._RESOLVER = fake_resolve
    _set_gate(True)
    try:
        c = _login(ADMIN_A)
        tests, models = set(), set()
        for host in names:
            url = f"http://{host}:8080/v1"
            r = c.post("/setup-ai/local/test", data={"base_url": url, "local_model": "m"})
            tests.add(r.text)
            r = c.post("/setup-ai/local/models", data={"base_url": url, "quick": "1"})
            models.add(r.text)
        assert len(tests) == 1, tests
        assert len(models) == 1, models
        for host in names:
            assert host not in next(iter(tests))
        # the connector test hides the resolver/egress detail from an org admin too
        from fastapi.testclient import TestClient

        from app.main import app
        from app.models import Connection
        from app.services import apikeys
        from app.services.connectors import store as cstore

        conn = cstore.create(
            "akeneo",
            "1285 probe",
            {
                "base_url": "https://pim.example.com",
                "content_types": "product",
                "source_locale": "en_US",
                "target_locales": "fr_FR",
            },
            {"access_token": "tok"},
            actor=ADMIN_A,
            org_id=FIX["org_a"],
        )
        with Session(engine) as s:
            row = s.get(Connection, conn.id)
            row.config = {**row.config, "base_url": "http://10.9.8.7"}
            s.add(row)
            s.commit()
        _r, raw = apikeys.create_key(_uid(ADMIN_A), "ten4-1285", scopes="api docs admin")
        api = TestClient(app, raise_server_exceptions=False)
        r = api.post(f"/api/connectors/{conn.id}/test", headers={"X-Loc-Token": raw})
        assert "10.9.8.7" not in r.text, r.text[:300]
    finally:
        egress._RESOLVER = orig
        _set_gate(False)
    print("  [1285] a tenant gets one answer for private, loopback, link-local and NXDOMAIN")


def main():
    _fixture()
    try:
        test_1225_scoped_erase_reaches_unpinned_step()
        test_1288_null_org_jobs_pinned_on_scoped_erase()
        test_1289_operator_finishes_scoped_erase()
        test_1240_full_text_run_stops_after_delete()
        test_1216_flow_stops_when_connection_replaced()
        test_1275_airtable_run_stops_when_connection_replaced()
        test_1305_invite_dies_with_creator_org_move()
        test_1284_profile_names_per_org()
        test_1316_setup_ai_host_urls_redacted_for_tenants()
        test_1317_spend_save_refused_before_compare()
        test_1322_audit_verify_host_only()
        test_1285_tenant_engine_refusals_identical()
    finally:
        settings.set_many({"security_auth_required": "0", "multi_org_enabled": "0"})
        settings.invalidate_cache()
    defined = {n for n, v in globals().items() if n.startswith("test_") and callable(v)}
    assert defined == set(_RAN), sorted(defined ^ set(_RAN))
    print("SEC LOCOS4 TENANCY OK")


if __name__ == "__main__":
    main()
