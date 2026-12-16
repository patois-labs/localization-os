"""Security run 4, access group: role, hidden-key and customer rings, offline only.

issues of the run-4 "access" group. Each test fails on the code
before its fix and passes after.
"""

import os
import sys
import traceback

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos4_access_")

from datetime import UTC

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.db import engine, init_db
from app.main import app
from app.models import (
    Project,
    ProjectMember,
    ProjectType,
    Role,
    StringKey,
)
from app.services import apikeys, content, security, settings
from app.services import key_files as kf
from tests._csrf import csrf_for

_PASSWORD = "locos4-access-fixture-only-123"  # pregate: allow-secret offline fixture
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
    _, credential = apikeys.create_key(user.id, "locos4", scopes=scopes)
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


def setup():
    global key_pid, api, trans_web, trans, trans_key, mgr_web, mgr, mgr_key
    global ling_web, ling, ling_key
    init_db()
    settings.set_many(
        {"security_auth_required": "1", "keys_enabled": "1", "key_projects_enabled": "1"}
    )
    settings.invalidate_cache()
    trans_web, trans = login("locos4-trans@example.test", Role.TRANSLATOR)
    trans_key = key_for(trans, "api docs keys")
    mgr_web, mgr = login("locos4-mgr@example.test", Role.MANAGER)
    mgr_key = key_for(mgr, "api docs keys")
    ling_web, ling = login("locos4-ling@example.test", Role.LINGUIST)
    ling_key = key_for(ling, "api docs keys")
    key_pid = make_key_project("locos4 keys", (trans, mgr, ling))
    api = TestClient(app)


# --- #1279 ----------------------------------------------------------------------------
def test_1279_bound_rename_is_no_name_oracle():
    from app.models import Customer

    own = put(Customer(name="locos4 rename own"))
    put(Customer(name="Globex Hidden Client"))
    web, ling = login("locos4-ling-bound@example.test", Role.LINGUIST, customer_id=own)
    headers = key_for(ling, "api docs")
    taken = api.post(
        f"/api/customers/{own}/rename", json={"name": "globex hidden client"}, headers=headers
    )
    free = api.post(
        f"/api/customers/{own}/rename", json={"name": "Initech Not A Client"}, headers=headers
    )
    assert taken.status_code == free.status_code == 403, (taken.text, free.text)
    assert taken.json() == free.json(), (taken.text, free.text)
    page_taken = web.post(
        f"/customers/{own}/rename", data={"name": "GLOBEX HIDDEN CLIENT"}, follow_redirects=False
    )
    page_free = web.post(
        f"/customers/{own}/rename", data={"name": "Initech Two"}, follow_redirects=False
    )
    assert page_taken.status_code == page_free.status_code == 403, (
        page_taken.status_code,
        page_free.status_code,
    )
    with Session(engine) as s:
        assert s.get(Customer, own).name == "locos4 rename own"
    # The customer page offers no rename form to the bound account.
    assert f"/customers/{own}/rename" not in web.get(f"/customers/{own}").text
    # Staff keep renaming.
    ok = api.post(f"/api/customers/{own}/rename", json={"name": "locos4 renamed"}, headers=mgr_key)
    assert ok.status_code == 200, ok.text


# --- #1280 ----------------------------------------------------------------------------
def test_1280_docs_only_key_cannot_download_a_key_export():
    import time

    settings.set_many({"data_export_enabled": "1", "encrypt_uploads": "0", "encrypt_db": "0"})
    settings.invalidate_cache()
    docs_only = key_for(trans, "api docs")
    started = api.post("/api/exports", json={"scope": "project", "ref": key_pid}, headers=docs_only)
    assert started.status_code == 202, started.text
    uuid = started.json()["run_uuid"]
    deadline = time.time() + 45
    status = {}
    while time.time() < deadline:
        status = api.get(f"/api/exports/{uuid}", headers=docs_only).json()
        if status.get("status") in ("ok", "partial", "failed"):
            break
        time.sleep(0.25)
    assert status.get("status") in ("ok", "partial"), status
    assert status["counts"].get("string_key"), status
    got = api.get(f"/api/exports/{uuid}/artifact", headers=docs_only)
    assert got.status_code == 403 and "keys scope" in got.text, (got.status_code, got.text[:300])
    assert b"PK" not in got.content[:4]
    # The same owner with a keys-scoped key still downloads it.
    ok = api.get(f"/api/exports/{uuid}/artifact", headers=trans_key)
    assert ok.status_code == 200 and ok.content[:2] == b"PK", ok.status_code


# --- TM fixture for #1290 / #1311 / #1312 ---------------------------------------------
def _tm_project(name):
    """A key project whose TM holds the hidden key's value and a visible greeting."""
    from app.models import Customer, SegmentTM
    from app.services import tm as tm_svc

    pid = make_key_project(name, (trans, mgr, ling))
    cid = put(Customer(name=f"{name} customer"))
    with Session(engine) as s:
        proj = s.get(Project, pid)
        proj.customer_id = cid
        s.add(proj)
        s.commit()
    with Session(engine) as s:
        tm_svc.write_back(s, pid, HIDDEN_TEXT, "Nachtschwalbe startet am 3.", "en-US", "de-DE")
        tm_svc.write_back(s, pid, "Hello there", "Hallo zusammen", "en-US", "de-DE")
        s.commit()
        hid = s.exec(
            select(SegmentTM).where(
                SegmentTM.project_id == pid, SegmentTM.source_text == HIDDEN_TEXT
            )
        ).one()
        hid.use_count = 50  # the most-used row, so stats() would list it
        s.add(hid)
        s.commit()
        return pid, hid.id, cid


# --- #1290 ----------------------------------------------------------------------------
def test_1290_global_search_tm_drops_hidden_key_rows():
    _tm_project("locos4 search keys")

    def tm_count(headers, q):
        got = api.get("/api/search", params={"q": q, "group": "tm"}, headers=headers)
        assert got.status_code == 200, got.text
        return next(g for g in got.json()["groups"] if g["key"] == "tm")["count"]

    assert tm_count(trans_key, "Nachtschwalbe") == 0
    assert tm_count(trans_key, "Hallo zusammen") >= 1
    assert tm_count(mgr_key, "Nachtschwalbe") >= 1
    page = trans_web.get("/search", params={"q": "Nachtschwalbe startet"})
    assert "startet am 3." not in page.text


# --- #1311 ----------------------------------------------------------------------------
def test_1311_tm_stats_bulk_edit_delete_skip_hidden_rows():
    from app.models import SegmentTM

    pid, hid, cid = _tm_project("locos4 tm stats keys")
    stats = api.get(f"/api/tm/stats?customer_id={cid}", headers=trans_key)
    assert stats.status_code == 200, stats.text
    assert "Hallo zusammen" in stats.text or "total" in stats.text, stats.text[:2000]
    assert "Nachtschwalbe" not in stats.text and HIDDEN_TEXT not in stats.text, stats.text[:2000]
    page = trans_web.get(f"/tm?customer={cid}")
    assert "Nachtschwalbe" not in page.text
    staff = api.get(f"/api/tm/stats?customer_id={cid}", headers=mgr_key)
    assert "Nachtschwalbe" in staff.text, staff.text[:2000]
    # A linguist cannot edit, delete or count the hidden row.
    edit = api.post(f"/api/tm/{hid}/edit", json={"target": "overwritten"}, headers=ling_key)
    assert edit.status_code == 404, edit.text
    web_edit = ling_web.post(
        f"/tm/{hid}/edit", data={"target": "overwritten"}, follow_redirects=False
    )
    assert web_edit.status_code == 404, web_edit.status_code
    delete = api.post(f"/api/tm/{hid}/delete", headers=ling_key)
    assert delete.status_code == 404, delete.text
    with Session(engine) as s:
        cust = s.get(Project, pid).customer_id
    body = {
        "q": "Nachtschwalbe startet am 3.",
        "dry_run": True,
        "project_id": pid,
        "customer": cust,
    }
    dry = api.post("/api/tm/bulk-delete", json=body, headers=ling_key)
    assert dry.status_code == 200 and dry.json()["count"] == 0, dry.text
    body["q"] = "Hallo zusammen"
    seen = api.post("/api/tm/bulk-delete", json=body, headers=ling_key)
    assert seen.status_code == 200 and seen.json()["count"] == 1, seen.text
    with Session(engine) as s:
        row = s.get(SegmentTM, hid)
        assert row is not None and row.target_text == "Nachtschwalbe startet am 3.", row


# --- #1312 ----------------------------------------------------------------------------
def test_1312_soft_deleted_hidden_key_keeps_its_tm_row_hidden():
    from datetime import datetime

    pid, hid, _cid = _tm_project("locos4 tm deleted keys")
    with Session(engine) as s:
        key = s.exec(
            select(StringKey).where(StringKey.project_id == pid, StringKey.name == HIDDEN_NAME)
        ).one()
        key.deleted_at = datetime.now(UTC).replace(tzinfo=None)
        s.add(key)
        s.commit()
    one = api.get(f"/api/tm/{hid}", headers=trans_key)
    assert one.status_code == 404, one.text
    conc = trans_web.get(
        "/concordance",
        params={"project_id": pid, "q": "a", "source": "en-US", "target": "de-DE"},
    )
    assert "Nachtschwalbe" not in conc.text


def _key_doc_and_segments(pid):
    """(internal key document id, hidden key's value segment, visible key's value segment)."""
    from app.models import Document, Segment

    with Session(engine) as s:
        rows = s.exec(
            select(Segment, StringKey)
            .join(StringKey, StringKey.id == Segment.key_id)
            .where(StringKey.project_id == pid)
        ).all()
        hidden = next(seg for seg, k in rows if k.is_hidden)
        shown = next(seg for seg, k in rows if not k.is_hidden)
        doc = s.get(Document, hidden.document_id)
        return doc.id, hidden.id, shown.id


# --- #1302 ----------------------------------------------------------------------------
def test_1302_query_threads_on_hidden_keys_are_manager_only():
    from app.services import query_threads

    with Session(engine) as s:
        hidden = s.exec(
            select(StringKey).where(StringKey.project_id == key_pid, StringKey.is_hidden.is_(True))
        ).one()
        hidden_id = hidden.id
        scope = query_threads.resolve_scope(s, key_id=hidden_id)
        thread = query_threads.open_thread(
            s,
            user=mgr,
            scope=scope,
            subject="Codename question",
            body="Confidential: ships March 3",
        )
        tid = thread.id
    listing = api.get("/api/queries", params={"project_id": key_pid}, headers=trans_key)
    assert listing.status_code == 200, listing.text
    assert "Codename question" not in listing.text, listing.text[:2000]
    by_key = api.get("/api/queries", params={"key_id": hidden_id}, headers=trans_key)
    assert "Codename question" not in by_key.text, by_key.text[:2000]
    one = api.get(f"/api/queries/{tid}", headers=trans_key)
    missing = api.get("/api/queries/987654", headers=trans_key)
    assert one.status_code == 404 and one.json() == missing.json(), (one.text, missing.text)
    post = api.post(f"/api/queries/{tid}/posts", json={"body": "hello"}, headers=trans_key)
    assert post.status_code == 404, post.text
    opened = api.post(
        "/api/queries",
        json={"key_id": hidden_id, "subject": "probe", "body": "probe"},
        headers=trans_key,
    )
    nokey = api.post(
        "/api/queries",
        json={"key_id": 987654, "subject": "probe", "body": "probe"},
        headers=trans_key,
    )
    assert opened.status_code == 404 and opened.json() == nokey.json(), (opened.text, nokey.text)
    staff = api.get(f"/api/queries/{tid}", headers=mgr_key)
    assert staff.status_code == 200 and "Codename question" in staff.text, staff.text


# --- #1310 ----------------------------------------------------------------------------
def test_1310_scoped_accept_copies_no_snippet_into_usage_example():
    from app.models import Customer, Document, Glossary, GlossaryEntry, TermCandidate
    from app.services import term_extraction

    cid = put(Customer(name="locos4 terms"))
    gid = put(Glossary(name="locos4 terms glossary", customer_id=cid))
    with Session(engine) as s:
        doc = s.exec(select(Document).where(Document.project_id == key_pid)).first()
        doc_id = doc.id

    def accept_one(term):
        cand = put(
            TermCandidate(
                glossary_id=gid,
                source_term=term,
                proposed_target=term + "-de",
                source_locale="en-US",
                target_locale="de-DE",
                context_snippet=f"The {term} ships with Project Nightjar.",
                source_document_id=doc_id,
            )
        )
        with Session(engine) as s:
            entry = term_extraction.accept(s, gid, cand, decided_by=mgr.email, user=mgr)
            assert entry is not None
            return (s.get(GlossaryEntry, entry.id).meta or {}).get("usage_example")

    settings.set_many({"project_scoping": "1"})
    settings.invalidate_cache()
    try:
        assert accept_one("gizmo") is None
    finally:
        settings.set_many({"project_scoping": "0"})
        settings.invalidate_cache()
    # Unscoped installs keep the example (every glossary reader sees every project).
    assert "Nightjar" in (accept_one("doohickey") or "")


# --- #1325 ----------------------------------------------------------------------------
def test_1325_body_addressed_kept_answer_records_its_project():
    import json

    from app.models import Document, Job
    from app.services import access
    from app.web import background_calls as bc

    pid = make_key_project("locos4 kept answers", (trans,))
    with Session(engine) as s:
        doc_id = s.exec(select(Document.id).where(Document.project_id == pid)).first()
    jid = bc._insert(
        trans.email, "POST /api/workflows/7/run", "fp-1325", "idem-1325", False, "api docs keys"
    )
    answer = json.dumps({"ok": True, "run_id": None, "text": "Nachtschwalbe"}).encode()
    bc._finish(jid, 200, answer, "application/json", json.dumps({"doc_id": doc_id}).encode())
    with Session(engine) as s:
        job = s.get(Job, jid)
        assert pid in (job.payload or {}).get("touched_projects", []), job.payload
    settings.set_many({"project_scoping": "1"})
    settings.invalidate_cache()
    try:
        ident = {"user": trans, "scopes": "api docs keys", "kind": "user", "actor": trans.email}
        with Session(engine) as s:
            job = s.get(Job, jid)
            assert not bc._project_hidden(ident, job), "the member still reads it"
            access.remove_member(s, pid, trans.id)
        with Session(engine) as s:
            job = s.get(Job, jid)
            assert bc._project_hidden(ident, job), "a removed member must not read it"
    finally:
        settings.set_many({"project_scoping": "0"})
        settings.invalidate_cache()


# --- #1330 / #1331 ----------------------------------------------------------------------
def test_1330_1331_job_results_follow_export_ownership_and_spend_rule():
    from app.models import Job, JobStatus

    admin_web, admin = login("locos4-admin@example.test", Role.ADMIN)
    _lw, linguist = login("locos4-ling-jobs@example.test", Role.LINGUIST)
    from app.models import DataExportRun

    # #1452: the job result follows the export run's own DX-01 rule, so it needs its run.
    put(
        DataExportRun(
            run_uuid="secret-uuid-1330",
            actor=admin.email,
            scope_kind="workspace",
            status="ok",
            built_flags={"sees_hidden_keys": True, "sees_spend": True, "key_content": False},
        )
    )
    export_job = put(
        Job(
            kind="data_export",
            payload={
                "scope_kind": "workspace",
                "actor": admin.email,
                "run_uuid": "secret-uuid-1330",
            },
            created_by=admin.email,
            status=JobStatus.COMPLETED,
            result={"run_uuid": "secret-uuid-1330", "artifact_key": "k", "counts": {"user": 9}},
        )
    )
    translate_job = put(
        Job(
            kind="translate_document",
            payload={},
            created_by=trans.email,
            status=JobStatus.COMPLETED,
            result={"segments": 3, "tokens_in": 1234, "tokens_cache_read": 77},
        )
    )
    ling_web = _lw
    page = ling_web.get(f"/jobs/{export_job}/status")
    assert "secret-uuid-1330" not in page.text, page.text
    api_mgr = api.get(f"/api/jobs/{export_job}", headers=mgr_key)
    assert "secret-uuid-1330" not in api_mgr.text, api_mgr.text
    own = admin_web.get(f"/jobs/{export_job}/status")
    assert "secret-uuid-1330" in own.text, own.text
    # Token counts are manager-and-up.
    for got in (
        ling_web.get(f"/jobs/{translate_job}/status").text,
        api.get(f"/api/jobs/{translate_job}", headers=trans_key).text,
    ):
        assert "tokens_in" not in got and "tokens_cache_read" not in got, got
        assert '"segments"' in got or "segments" in got, got
    staff = api.get(f"/api/jobs/{translate_job}", headers=mgr_key).text
    assert "tokens_in" in staff, staff
    del linguist


# --- #1332 ----------------------------------------------------------------------------
def test_1332_web_status_withholds_kept_answer_from_demoted_creator():
    from app.models import Job, User
    from app.web import background_calls as bc

    web, boss = login("locos4-demoted@example.test", Role.MANAGER)
    jid = bc._insert(
        boss.email,
        "POST /api/vendors/dispatches/1/approve-quote",
        "fp-1332",
        None,
        True,
        "api docs keys",
        role=Role.MANAGER,
    )
    bc._finish(jid, 200, b'{"ok": true, "secret": "approved-1332"}', "application/json")
    assert "approved-1332" in web.get(f"/jobs/{jid}/status").text
    with Session(engine) as s:
        row = s.get(User, boss.id)
        row.role = Role.VIEWER
        s.add(row)
        s.commit()
    got = web.get(f"/jobs/{jid}/status")
    assert "approved-1332" not in got.text, got.text
    with Session(engine) as s:
        assert s.get(Job, jid) is not None


# --- #1336 ----------------------------------------------------------------------------
def test_1336_bulk_delete_text_filter_refuses_line_breaks():
    from app.services import tm_module

    for q in ("aa\nbb", "aa\r\nbb", "aa\rbb", "a\tb"):
        try:
            tm_module.strict_bulk_filters({"q": q})
            assert False, f"{q!r} must be refused"
        except tm_module.BulkDeleteRefused:
            pass
    assert tm_module.strict_bulk_filters({"q": "  plain text  "})["q"] == "plain text"


def test_1313_mcp_override_approval_carries_currency_and_pins():
    """MCP vendor_approve_quote mirrors the web/API approve: an override is sent with its
    currency, and the recorded quote the plan showed stays pinned (expected_*)."""
    import asyncio
    import json

    import httpx

    sys.path.insert(0, os.path.join(_ROOT, "integrations", "mcp-server"))
    import server as mcp_server

    props = mcp_server.registry.tool_by_name("vendor_approve_quote").input_schema["properties"]
    assert props.get("currency", {}).get("type") == "string", props.keys()
    leg = {"id": 9, "status": "quoted", "quoted_cost_usd": 100.0, "quote_currency": "KWD"}
    posts = []

    def handler(req):
        if req.method == "GET" and req.url.path == "/api/vendors/dispatches/9":
            return httpx.Response(200, json={"ok": True, "dispatch": leg})
        if req.method == "POST" and req.url.path == "/api/vendors/dispatches/9/approve-quote":
            posts.append(json.loads(req.content))
            return httpx.Response(200, json={"ok": True, "status": "dispatched"})
        return httpx.Response(404, json={"ok": False, "error": "unexpected"})

    saved = (mcp_server._client, mcp_server.TOKEN, mcp_server.BASE_URL)
    transport = httpx.MockTransport(handler)
    mcp_server._client = lambda: httpx.AsyncClient(transport=transport, timeout=5)
    mcp_server.TOKEN = "lsu_fixture_token"
    mcp_server.BASE_URL = "http://fake.invalid"
    try:
        args = {"did": 9, "quoted_cost_usd": 90.0, "currency": "eur"}
        plan = json.loads(
            asyncio.run(mcp_server.call_tool_unvalidated("vendor_approve_quote", args))
        )
        assert "EUR" in json.dumps(plan.get("scope")), plan
        asyncio.run(
            mcp_server.call_tool_unvalidated(
                "vendor_approve_quote", {**args, "confirm": True, "plan_id": plan["plan_id"]}
            )
        )
    finally:
        mcp_server._client, mcp_server.TOKEN, mcp_server.BASE_URL = saved
    assert posts == [
        {
            "quoted_cost_usd": 90.0,
            "currency": "eur",
            "expected_quoted_cost_usd": 100.0,
            "expected_quote_currency": "KWD",
        }
    ], posts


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
    print("SEC LOCOS4 ACCESS OK")


if __name__ == "__main__":
    _main()
