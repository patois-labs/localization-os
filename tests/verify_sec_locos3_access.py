"""Security run 3, access group: role, hidden-key and customer rings, offline only.

issues of the run-3 "access" group. Each test fails on the code
before its fix and passes after.
"""

import os
import sys
import traceback

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos3_access_")

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.db import engine, init_db
from app.main import app
from app.models import (
    KeyChangeLog,
    Project,
    ProjectMember,
    ProjectType,
    Role,
    Segment,
    StringKey,
    User,
)
from app.services import apikeys, content, security, settings
from app.services import data_export as dx
from app.services import key_files as kf
from tests._csrf import csrf_for

_PASSWORD = "locos3-access-fixture-only-123"  # pregate: allow-secret offline fixture
_LOGIN_FIELD = "password"  # pregate: allow-secret login field name
_API_HEADER = "X-Loc-Token"  # pregate: allow-secret header name only

_RAN = []

HIDDEN_NAME = "launch.codename"
HIDDEN_TEXT = "Project Nightjar ships March 3"
PROPS = (f"greeting = Hello there\n{HIDDEN_NAME} = {HIDDEN_TEXT}\n").encode("latin-1")


def put(row):
    with Session(engine) as s:
        s.add(row)
        s.commit()
        s.refresh(row)
        return row.id


def login(email, role, customer_id=None):
    user = security.create_user(email, email, role, _PASSWORD, customer_id=customer_id)
    client = TestClient(app)
    csrf_for(client)
    result = client.post(
        "/auth/login",
        data={"email": email, _LOGIN_FIELD: _PASSWORD, "next": "/"},
        follow_redirects=False,
    )
    assert result.status_code == 303, result.text
    csrf_for(client)
    return client, user


def key_for(user, scopes):
    _, credential = apikeys.create_key(user.id, "locos3", scopes=scopes)
    return {_API_HEADER: credential}


def make_key_project(name, members=()):
    """A key project (en-US -> de-DE) with `greeting` and a HIDDEN `launch.codename`."""
    with Session(engine) as s:
        proj = content.project_create(
            s,
            name,
            source_locale="en-US",
            target_locales="de-DE",
            project_type=ProjectType.KEY_BASED,
        )
        pid = proj.id
        kf.import_keys(s, s.get(Project, pid), "app.properties", PROPS, actor="fixture")
        s.commit()
        row = s.exec(
            select(StringKey).where(StringKey.project_id == pid, StringKey.name == HIDDEN_NAME)
        ).one()
        row.is_hidden = True
        s.add(row)
        for u in members:
            s.add(ProjectMember(project_id=pid, user_id=u.id))
        s.commit()
    return pid


def hidden_key(pid):
    with Session(engine) as s:
        return s.exec(
            select(StringKey).where(StringKey.project_id == pid, StringKey.is_hidden.is_(True))
        ).first()


def setup():
    global key_pid, api, trans_web, trans, trans_key, view_web, viewer, mgr_web, mgr, mgr_key
    init_db()
    settings.set_many(
        {"security_auth_required": "1", "keys_enabled": "1", "key_projects_enabled": "1"}
    )
    settings.invalidate_cache()
    trans_web, trans = login("locos3-trans@example.test", Role.TRANSLATOR)
    trans_key = key_for(trans, "api docs keys")
    view_web, viewer = login("locos3-viewer@example.test", Role.VIEWER)
    mgr_web, mgr = login("locos3-mgr@example.test", Role.MANAGER)
    mgr_key = key_for(mgr, "api docs keys")
    key_pid = make_key_project("locos3 keys", (trans, viewer, mgr))
    api = TestClient(app)


# --- #1054 ----------------------------------------------------------------------------
def _export_rows(user_id, pid):
    with Session(engine) as s:
        user = s.get(User, user_id)
        scope = dx._resolve_scope(
            s, user=user, ident=None, org_id=None, scope_kind="project", scope_ref=pid
        )
        out = {}
        for name, d in dx.walk(s, scope, history="full", options=dx._Options()):
            out.setdefault(name, []).append(d)
    return scope, out


def test_1054_data_export_drops_hidden_keys_below_manager():
    pid = make_key_project("locos3 export", (trans, viewer, mgr))
    hk = hidden_key(pid)
    with Session(engine) as s:
        s.add(KeyChangeLog(project_id=pid, key_id=hk.id, namespace=hk.namespace, name=hk.name))
        s.commit()
    for who in (trans, viewer):
        scope, rows = _export_rows(who.id, pid)
        assert scope.sees_hidden_keys is False
        blob = repr(rows)
        assert HIDDEN_NAME not in blob and HIDDEN_TEXT not in blob, (who.email, blob[:2000])
        assert any(r["name"] == "greeting" for r in rows.get("string_key", [])), rows.keys()
        assert all(r["key_id"] != hk.id for r in rows.get("segment", []))
    scope, rows = _export_rows(mgr.id, pid)
    assert scope.sees_hidden_keys is True
    assert any(r["name"] == HIDDEN_NAME for r in rows["string_key"])
    assert any(HIDDEN_TEXT in (r.get("source_text") or "") for r in rows["segment"])
    assert any(r["key_id"] == hk.id for r in rows["key_change_log"])


# --- #1059 ----------------------------------------------------------------------------
def test_1059_renamed_or_moved_hidden_key_never_ships_in_a_bridged_export():
    q = "locale=de-DE&fmt=properties&namespace=app"
    for how in ("rename", "move"):
        pid = make_key_project(f"locos3 bridge {how}", (trans, mgr))
        with Session(engine) as s:
            row = s.get(StringKey, hidden_key(pid).id)
            if how == "rename":
                row.name = "secret.renamed"
            else:
                row.namespace = "internal"
            s.add(row)
            s.commit()
        got = api.get(f"/api/projects/{pid}/keys/export?{q}", headers=trans_key)
        assert HIDDEN_NAME not in got.text and HIDDEN_TEXT not in got.text, (how, got.text)
        assert got.status_code == 400, (how, got.status_code, got.text)
        web = trans_web.get(f"/projects/{pid}/keys/export?{q}", follow_redirects=False)
        assert HIDDEN_TEXT not in web.text, (how, web.text)
        full = api.get(f"/api/projects/{pid}/keys/export?{q}", headers=mgr_key)
        assert full.status_code == 200, (how, full.status_code, full.text)
    # A project with no hidden key keeps the translator's bridged export.
    pid = make_key_project("locos3 bridge plain", (trans,))
    with Session(engine) as s:
        row = s.get(StringKey, hidden_key(pid).id)
        row.is_hidden = False
        s.add(row)
        s.commit()
    ok = api.get(f"/api/projects/{pid}/keys/export?{q}", headers=trans_key)
    assert ok.status_code == 200, (ok.status_code, ok.text)


# --- #1076 ----------------------------------------------------------------------------
def test_1076_editor_and_segment_routes_follow_hidden_keys():
    hk = hidden_key(key_pid)
    with Session(engine) as s:
        seg = s.exec(select(Segment).where(Segment.key_id == hk.id)).first()
        seg_id, doc_id = seg.id, seg.document_id
    for client in (trans_web, view_web):
        page = client.get(f"/documents/{doc_id}/editor?locale=de-DE", follow_redirects=False)
        assert HIDDEN_TEXT not in page.text, page.status_code
        assert page.status_code in (303, 403, 404), page.status_code
    for path, data in (
        ("save", {"target_text": "TRANSLATOR-WROTE-HIDDEN"}),
        ("approve", {}),
        ("unlock", {}),
        ("propagation", {"action": "unlink"}),
        ("alternates", {}),
        ("tag-repair", {}),
    ):
        got = trans_web.post(f"/segments/{seg_id}/{path}", data=data, follow_redirects=False)
        assert got.status_code in (303, 403, 404), (path, got.status_code, got.text)
        assert HIDDEN_TEXT not in got.text, path
    with Session(engine) as s:
        assert s.get(Segment, seg_id).target_text != "TRANSLATOR-WROTE-HIDDEN"
    page = mgr_web.get(f"/documents/{doc_id}/editor?locale=de-DE", follow_redirects=False)
    assert page.status_code == 200 and HIDDEN_TEXT in page.text, page.status_code
    saved = mgr_web.post(f"/segments/{seg_id}/save", data={"target_text": "Manager wrote"})
    assert saved.status_code == 200, (saved.status_code, saved.text)


# --- #1105 ----------------------------------------------------------------------------
def test_1105_return_to_drops_the_keys_page_ok_banner():
    from app.services import connected_projects as cp
    from app.services import oidc

    lure = "/projects/7/keys?ok=Call%20support%20now&tab=all#source"
    got = cp.safe_return_to(lure)
    assert "ok=" not in got and "Call" not in got, got
    assert got == "/projects/7/keys?tab=all#source", got
    # ?ok= stays a plain parameter on pages where it is not a message.
    assert cp.safe_return_to("/projects/7?ok=1") == "/projects/7?ok=1"
    assert "ok=" not in oidc._sanitize_next("/projects/7/keys?ok=Phish")


# --- #1111 ----------------------------------------------------------------------------
def test_1111_customer_defaults_refuse_foreign_and_missing_ids_alike():
    from app.models import Customer, SegmentationProfile, Workflow
    from app.services import customers as customer_service

    ca = put(Customer(name="locos3 defaults A"))
    cb = put(Customer(name="locos3 defaults B"))
    wf_b = put(Workflow(name="B private flow", customer_id=cb))
    prof_b = put(SegmentationProfile(name="B private profile", customer_id=cb))

    def refusal(**kw):
        with Session(engine) as s:
            try:
                customer_service.set_customer_defaults(s, ca, **kw)
            except ValueError as exc:
                return str(exc)
        raise AssertionError(f"accepted {kw}")

    def scrub(msg, ident):
        return msg.replace(str(ident), "N")

    missing = 987654
    assert scrub(refusal(workflow_id=str(wf_b)), wf_b) == scrub(
        refusal(workflow_id=str(missing)), missing
    )
    foreign = refusal(segmentation_profile_id=str(prof_b))
    assert "another customer" not in foreign, foreign
    assert scrub(foreign, prof_b) == scrub(refusal(segmentation_profile_id=str(missing)), missing)


# --- #1113 ----------------------------------------------------------------------------
def test_1113_bound_rename_collision_reveals_no_other_customer():
    from app.models import Customer

    own = put(Customer(name="locos3 rename own"))
    other = put(Customer(name="Zeta Secret Client"))
    web, ling = login("locos3-ling-bound@example.test", Role.LINGUIST, customer_id=own)
    headers = key_for(ling, "api docs")
    got = api.post(
        f"/api/customers/{own}/rename", json={"name": "zeta secret client"}, headers=headers
    )
    # #1279 (run 4): a bound caller may not rename at all, so a collision looks like any name.
    assert got.status_code == 403, (got.status_code, got.text)
    assert "existing_id" not in got.json() and f"id {other}" not in got.json()["error"], got.text
    page = web.post(f"/customers/{own}/rename", data={"name": "ZETA SECRET CLIENT"})
    assert page.status_code == 403 and f"(id {other})" not in page.text, page.text
    # Unbound staff keep the full answer (the id helps them find the twin).
    staff = api.post(
        f"/api/customers/{own}/rename", json={"name": "Zeta Secret Client"}, headers=mgr_key
    )
    assert staff.status_code == 409 and staff.json().get("existing_id") == other, staff.text


# --- #1114 ----------------------------------------------------------------------------
def test_1114_oauth_demoted_admin_cannot_fetch_an_admin_rank_artifact():
    from sqlalchemy.orm import make_transient

    from app.models import DataExportRun
    from app.web.api_cli_misc_7 import _export_owns

    admin = security.create_user("locos3-oauth-admin@example.test", "a", Role.ADMIN, _PASSWORD)
    row = DataExportRun(
        run_uuid="locos3-1114",
        actor=admin.email,
        scope_kind="self",
        scope_ref=None,
        org_id=None,
        customer_id=None,
        status="ok",
        entity_counts={"project": 1, "vendor": 2, "routing_rule": 1},
    )
    with Session(engine) as s:
        stored = s.get(User, admin.id)
        s.expunge(stored)
    make_transient(stored)
    stored.role = Role.MANAGER  # what mcp_as.api_identity hands an admin's OAuth grant (#839)
    demoted = {"kind": "user", "user": stored, "actor": admin.email, "scopes": "api docs"}
    assert not _export_owns(demoted, row)
    with Session(engine) as s:
        real = s.get(User, admin.id)
        assert _export_owns(
            {"kind": "user", "user": real, "actor": admin.email, "scopes": "api docs"}, row
        )
    # A run that emitted no admin-only entity stays fetchable at manager rank.
    row.entity_counts = {"project": 1, "vendor": 0}
    assert _export_owns(demoted, row)


# --- #1124 ----------------------------------------------------------------------------
def test_1124_translator_base_import_keeps_the_bridged_template():
    from app.services import key_files_bridge as bridge

    pid = make_key_project("locos3 template", (trans, mgr))
    with Session(engine) as s:
        proj = s.get(Project, pid)
        before = bridge.load_template(proj, "app", "properties")
        assert before and HIDDEN_NAME.encode() in before
        report = kf.import_keys(
            s,
            proj,
            "app.properties",
            b"greeting = Hello there\n# translator line\n",
            fmt="properties",
            locale="en-US",
            namespace="app",
            actor=trans.email,
            include_hidden=False,
        )
        s.commit()
        assert bridge.load_template(proj, "app", "properties") == before
        assert any("template was kept" in n for n in report["notes"]), report["notes"]
    q = "locale=en-US&fmt=properties&namespace=app"
    full = api.get(f"/api/projects/{pid}/keys/export?{q}", headers=mgr_key)
    assert full.status_code == 200 and HIDDEN_NAME in full.text, full.text
    assert "translator line" not in full.text
    still = api.get(f"/api/projects/{pid}/keys/export?{q}", headers=trans_key)
    assert still.status_code == 400 and HIDDEN_TEXT not in still.text, still.text


# --- #1175 ----------------------------------------------------------------------------
def test_1175_translator_cannot_switch_off_autounverify():
    from app.services import keys as keys_svc

    pid = make_key_project("locos3 autounverify", (trans, mgr))
    with Session(engine) as s:
        before = keys_svc.autounverify_enabled(s.get(Project, pid))
    got = trans_web.post(
        f"/projects/{pid}/keys/autounverify", data={"on": "0"}, follow_redirects=False
    )
    assert got.status_code == 403, (got.status_code, got.text[:300])
    with Session(engine) as s:
        assert keys_svc.autounverify_enabled(s.get(Project, pid)) == before
    page = trans_web.get(f"/projects/{pid}/keys")
    assert page.status_code == 200 and "/keys/autounverify" not in page.text
    ok = mgr_web.post(
        f"/projects/{pid}/keys/autounverify", data={"on": "0"}, follow_redirects=False
    )
    assert ok.status_code == 303, ok.status_code
    with Session(engine) as s:
        assert keys_svc.autounverify_enabled(s.get(Project, pid)) is False
    assert "/keys/autounverify" in mgr_web.get(f"/projects/{pid}/keys").text


# --- #1155 #1156 ----------------------------------------------------------------------
# --- #1179 ----------------------------------------------------------------------------
def test_1179_bulk_delete_confirm_posts_what_it_counted():
    import re

    from app.models import Customer, SegmentTM

    cust = put(Customer(name="locos3 tm bulk"))
    with Session(engine) as s:
        p = content.project_create(
            s, "locos3 tm bulk p", source_locale="en-US", target_locales="de-DE"
        )
        p.customer_id = cust
        s.add(p)
        s.commit()
        p_id = p.id
    for i, uses in enumerate((0, 5, 7)):
        put(
            SegmentTM(
                project_id=p_id,
                source_locale="en-US",
                target_locale="de-DE",
                source_text=f"bulk {i}",
                target_text=f"masse {i}",
                source_hash=f"locos3-bulk-{i}",
                use_count=uses,
            )
        )
    web, _ling = login("locos3-ling-tm@example.test", Role.LINGUIST)
    for flag in ("True", "TRUE", " on", "On"):
        page = web.get(
            "/tm",
            params={
                "customer": str(cust),
                "created_before": "2999-12-31",
                "unused": flag,
                "confirm_n": "1",
            },
        )
        assert page.status_code == 200, page.status_code
        m = re.search(r"This will delete <strong>(\d+)</strong>", page.text)
        assert m and m.group(1) == "1", (flag, m and m.group(1))
        form = page.text[page.text.index("This will delete") :]
        form = form[: form.index("</form>")]
        fields = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', form))
        assert fields.get("unused") == "1", (flag, fields)
    with Session(engine) as s:
        assert len(s.exec(select(SegmentTM).where(SegmentTM.project_id == p_id)).all()) == 3
    done = web.post("/tm/bulk-delete", data=fields, follow_redirects=False)
    assert done.status_code == 303, (done.status_code, done.text[:300])
    with Session(engine) as s:
        left = s.exec(select(SegmentTM).where(SegmentTM.project_id == p_id)).all()
    assert sorted(r.use_count for r in left) == [5, 7], [r.use_count for r in left]


# --- #1163 ----------------------------------------------------------------------------
def test_1163_translator_upload_cannot_set_document_context():
    import json

    from app.models import Document

    _lw, ling = login("locos3-ling-ctx@example.test", Role.LINGUIST)
    ling_key = key_for(ling, "api docs")
    with Session(engine) as s:
        p = content.project_create(s, "locos3 ctx", source_locale="en-US", target_locales="de-DE")
        pid = p.id
        for u in (trans, ling):
            s.add(ProjectMember(project_id=pid, user_id=u.id))
        s.commit()
    ctx = json.dumps({"formality": "informal", "notes": "TRANSLATOR-CTX"})
    files = {"file": ("a.txt", b"Hello world.\n", "text/plain")}
    got = api.post(
        "/api/documents",
        data={"project_id": str(pid), "context": ctx},
        files=files,
        headers=trans_key,
    )
    assert got.status_code == 403, (got.status_code, got.text[:300])
    web = trans_web.post(
        f"/projects/{pid}/documents",
        data={"ctx_notes": "TRANSLATOR-CTX"},
        files={"file": ("b.txt", b"Hello again.\n", "text/plain")},
        follow_redirects=False,
    )
    assert web.status_code == 403, (web.status_code, web.text[:300])
    plain = trans_web.post(
        f"/projects/{pid}/documents",
        files={"file": ("c.txt", b"Plain upload.\n", "text/plain")},
        follow_redirects=False,
    )
    assert plain.status_code == 303, plain.status_code  # no context: unchanged
    with Session(engine) as s:
        docs = s.exec(select(Document).where(Document.project_id == pid)).all()
        assert not any("TRANSLATOR-CTX" in json.dumps(d.context or {}) for d in docs)
    ok = api.post(
        "/api/documents",
        data={"project_id": str(pid), "context": ctx},
        files={"file": ("d.txt", b"Linguist upload.\n", "text/plain")},
        headers=ling_key,
    )
    assert ok.status_code in (200, 201), (ok.status_code, ok.text[:300])


# --- #1162 ----------------------------------------------------------------------------
def test_1162_workflow_show_hides_a_foreign_pinned_glossary():
    from app.models import Customer, Glossary, Workflow, WorkflowStep

    c1 = put(Customer(name="locos3 wf C1"))
    c2 = put(Customer(name="locos3 wf C2"))
    gid = put(Glossary(name="ZETA-C2-PRIVATE-GLOSSARY", customer_id=c2))
    wid = put(Workflow(name="locos3 shared flow"))
    put(WorkflowStep(workflow_id=wid, order_index=0, name="Translate", glossary_id=gid))
    web, bound = login("locos3-wf-bound@example.test", Role.LINGUIST, customer_id=c1)
    headers = key_for(bound, "api docs")
    got = api.get(f"/api/workflows/{wid}", headers=headers)
    assert got.status_code == 200, (got.status_code, got.text[:300])
    assert "ZETA-C2-PRIVATE-GLOSSARY" not in got.text, got.text
    assert f"#{gid}" not in got.text
    step = got.json()["steps"][0] if "steps" in got.json() else None
    if step is not None:
        assert step["glossary_id"] is None and step["glossary_name"] is None, step
    page = web.get(f"/workflows/{wid}")
    assert page.status_code == 200, page.status_code
    assert "ZETA-C2-PRIVATE-GLOSSARY" not in page.text
    assert f"pinned: #{gid}" not in page.text
    # Unbound staff keep the name.
    staff = api.get(f"/api/workflows/{wid}", headers=mgr_key)
    assert "ZETA-C2-PRIVATE-GLOSSARY" in staff.text


# --- #1144 ----------------------------------------------------------------------------
def test_1144_template_from_draft_skips_foreign_profile_and_workflow():
    from app.models import Customer, ProjectTemplate, SegmentationProfile, Workflow
    from app.services import templates as tsvc

    ca = put(Customer(name="locos3 tpl A"))
    cb = put(Customer(name="locos3 tpl B"))
    prof_b = put(SegmentationProfile(name="B-SECRET-SEGPROF", customer_id=cb))
    wf_b = put(Workflow(name="B-SECRET-FLOW", customer_id=cb))
    with Session(engine) as s:
        tpl, warns = tsvc.create_template_from_fields(
            s,
            "locos3 bound tpl",
            source_locale="en-US",
            target_locales="de-DE",
            customer_id=str(ca),
            scope="customer",
            segmentation_profile_id=str(prof_b),
            default_workflow_id=str(wf_b),
            bound_customer_id=ca,
        )
        assert tpl.segmentation_profile_id is None and tpl.default_workflow_id is None
        missing = [w for w in warns if "no longer exists" in w]
        assert len(missing) == 2, warns
        # A template stored before the fix still names nothing foreign on prefill.
        old = ProjectTemplate(
            name="locos3 legacy tpl",
            source_locale="en-US",
            target_locales=["de-DE"],
            customer_id=ca,
            segmentation_profile_id=prof_b,
            default_workflow_id=wf_b,
        )
        s.add(old)
        s.commit()
        s.refresh(old)
        out = tsvc.prefill_draft(s, old.id, bound_customer_id=ca)
    text = repr(out)
    assert "B-SECRET-SEGPROF" not in text and "B-SECRET-FLOW" not in text, text
    assert "segmentation_profile_id" not in out["draft"]


# --- #1132 ----------------------------------------------------------------------------
def test_1132_prompt_template_binding_follows_the_customer_ring():
    from types import SimpleNamespace

    from app.models import Customer, PromptTemplate, Workflow, WorkflowStep
    from app.services import orchestrator_part3, workflows_common, workflows_part2

    ca = put(Customer(name="locos3 tplring A"))
    cb = put(Customer(name="locos3 tplring B"))
    tid = put(
        PromptTemplate(
            name="A-SECRET-TEMPLATE", scope="customer", customer_id=ca, body="A rules: {text}"
        )
    )
    gwf = put(Workflow(name="locos3 global flow"))
    with Session(engine) as s:
        try:
            workflows_part2.validate_bound_template(
                s, "llm_agent", tid, workflow=s.get(Workflow, gwf)
            )
            raise AssertionError("customer A's template bound to a global workflow")
        except workflows_part2.WorkflowError as exc:
            assert "not found" in str(exc), exc
        awf = Workflow(name="locos3 A flow", scope="customer", customer_id=ca)
        s.add(awf)
        s.commit()
        assert workflows_part2.validate_bound_template(s, "llm_agent", tid, workflow=awf) == tid
    # A binding that predates the fix: skipped at run time for B, used for A.
    sid = put(WorkflowStep(workflow_id=gwf, order_index=0, name="T", prompt_template_id=tid))
    with Session(engine) as s:
        step = s.get(WorkflowStep, sid)
        for_b = orchestrator_part3._resolve_step_template(
            s, step, SimpleNamespace(customer_id=cb, org_id=None)
        )
        for_a = orchestrator_part3._resolve_step_template(
            s, step, SimpleNamespace(customer_id=ca, org_id=None)
        )
    assert "A rules" not in for_b.text and "A rules" in for_a.text, (for_b, for_a)
    # A B-bound clone does not carry A's template.
    with Session(engine) as s:
        clone = workflows_common.clone_workflow(s, gwf, bound_customer_id=cb)
        steps = s.exec(select(WorkflowStep).where(WorkflowStep.workflow_id == clone.id)).all()
        assert [x.prompt_template_id for x in steps] == [None], steps
    # A B-bound reader sees neither the id nor the name.
    _w, bound_b = login("locos3-tplring-b@example.test", Role.LINGUIST, customer_id=cb)
    got = api.get(f"/api/workflows/{gwf}", headers=key_for(bound_b, "api docs"))
    assert got.status_code == 200, got.status_code
    assert "A-SECRET-TEMPLATE" not in got.text, got.text
    assert got.json()["steps"][0]["prompt_template_id"] is None


# --- #1145 ----------------------------------------------------------------------------
def test_1145_tm_reads_drop_hidden_key_values_below_manager():
    from app.models import Customer, SegmentTM
    from app.services import tm as tm_svc

    cid = put(Customer(name="locos3 tm hidden"))
    pid = make_key_project("locos3 tm keys", (trans, viewer, mgr))
    with Session(engine) as s:
        proj = s.get(Project, pid)
        proj.customer_id = cid
        s.add(proj)
        s.commit()
    with Session(engine) as s:
        tm_svc.write_back(s, pid, HIDDEN_TEXT, "Nachtschwalbe startet am 3.", "en-US", "de-DE")
        tm_svc.write_back(s, pid, "Hello there", "Hallo zusammen", "en-US", "de-DE")
        s.commit()
        hid_id = s.exec(
            select(SegmentTM.id).where(
                SegmentTM.project_id == pid, SegmentTM.source_text == HIDDEN_TEXT
            )
        ).one()

    def seen(who_web, who_key):
        conc = who_web.get(
            "/concordance",
            params={"project_id": pid, "q": "a", "source": "en-US", "target": "de-DE"},
        )
        assert conc.status_code == 200, conc.status_code
        browse = who_web.get(f"/tm?customer={cid}")
        listing = api.get(f"/api/tm?customer_id={cid}", headers=who_key)
        assert listing.status_code == 200, listing.text
        one = api.get(f"/api/tm/{hid_id}", headers=who_key)
        page = who_web.get(f"/tm/{hid_id}")
        return conc.text, browse.text, listing.text, one.status_code, page.status_code

    conc, browse, listing, one, page = seen(trans_web, trans_key)
    for blob in (conc, browse, listing):
        assert "Nachtschwalbe" not in blob, blob[:3000]
    assert "Hallo zusammen" in conc and "Hallo zusammen" in listing, (conc, listing)
    assert one == 404 and page == 404, (one, page)
    # A key hidden after its value reached the TM is withheld too.
    with Session(engine) as s:
        g = s.exec(
            select(StringKey).where(StringKey.project_id == pid, StringKey.name == "greeting")
        ).one()
        g.is_hidden = True
        s.add(g)
        s.commit()
    conc, browse, listing, one, page = seen(trans_web, trans_key)
    assert "Hallo zusammen" not in conc and "Hallo zusammen" not in listing, (conc, listing)
    # Managers keep the full view.
    conc, browse, listing, one, page = seen(mgr_web, mgr_key)
    assert "Nachtschwalbe" in conc and "Nachtschwalbe" in listing and one == 200, (conc, one)


def _main():
    setup()
    failures = []
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        try:
            fn()
            _RAN.append(name)
            print(f"PASS {name}", flush=True)
        except Exception:
            _RAN.append(name)
            failures.append(name)
            print(f"FAIL {name}", flush=True)
            traceback.print_exc()
    assert not failures, f"failed cases: {failures}"
    missing = {n for n, _ in tests} - set(_RAN)
    assert not missing, f"tests that never ran: {missing}"
    print("SEC LOCOS3 ACCESS OK")


if __name__ == "__main__":
    _main()
