"""Security run 5, access group: role, hidden-key and customer rings, offline only.

issues of the run-5 "access" group. Each test fails on the code
before its fix and passes after.
"""

import os
import sys
import traceback

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos5_access_")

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

_PASSWORD = "locos5-access-fixture-only-123"  # pregate: allow-secret offline fixture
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
    _, credential = apikeys.create_key(user.id, "locos5", scopes=scopes)
    return {_API_HEADER: credential}


def make_key_project(name, members=(), hide=True):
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
        row.is_hidden = hide
        s.add(row)
        for u in members:
            s.add(ProjectMember(project_id=pid, user_id=u.id))
        s.commit()
    return pid


def hidden_key(pid):
    with Session(engine) as s:
        return s.exec(
            select(StringKey).where(
                StringKey.project_id == pid,
                StringKey.name == HIDDEN_NAME,
                StringKey.deleted_at.is_(None),
            )
        ).one()


def setup():
    global key_pid, api, trans_web, trans, trans_key, mgr_web, mgr, mgr_key
    global ling_web, ling, ling_key
    init_db()
    settings.set_many(
        {"security_auth_required": "1", "keys_enabled": "1", "key_projects_enabled": "1"}
    )
    settings.invalidate_cache()
    trans_web, trans = login("locos5-trans@example.test", Role.TRANSLATOR)
    trans_key = key_for(trans, "api docs keys")
    mgr_web, mgr = login("locos5-mgr@example.test", Role.MANAGER)
    mgr_key = key_for(mgr, "api docs keys")
    ling_web, ling = login("locos5-ling@example.test", Role.LINGUIST)
    ling_key = key_for(ling, "api docs keys")
    key_pid = make_key_project("locos5 keys", (trans, mgr, ling))
    api = TestClient(app)


# --- #1385 ----------------------------------------------------------------------------
def test_1385_deleted_visible_row_does_not_admit_a_rehidden_key():
    from app.services import keys_hub2

    q = "locale=de-DE&fmt=properties&namespace=app"
    pid = make_key_project("locos5 bridge churn", (trans, mgr), hide=False)
    with Session(engine) as s:
        row = s.get(StringKey, hidden_key(pid).id)
        keys_hub2.delete_key(s, row, actor="fixture")
        s.commit()
        kf.import_keys(s, s.get(Project, pid), "app.properties", PROPS, actor="fixture")
        s.commit()
    with Session(engine) as s:
        live = s.get(StringKey, hidden_key(pid).id)
        live.is_hidden = True
        s.add(live)
        s.commit()
    got = api.get(f"/api/projects/{pid}/keys/export?{q}", headers=trans_key)
    assert HIDDEN_NAME not in got.text and HIDDEN_TEXT not in got.text, got.text
    assert got.status_code == 400, (got.status_code, got.text)
    full = api.get(f"/api/projects/{pid}/keys/export?{q}", headers=mgr_key)
    assert full.status_code == 200, (full.status_code, full.text)
    # A deleted HIDDEN row beside a live visible key of the same name keeps the export.
    pid2 = make_key_project("locos5 bridge restore", (trans,), hide=True)
    with Session(engine) as s:
        keys_hub2.delete_key(s, s.get(StringKey, hidden_key(pid2).id), actor="fixture")
        s.commit()
        kf.import_keys(s, s.get(Project, pid2), "app.properties", PROPS, actor="fixture")
        s.commit()
    # launch.codename is live and visible again; only its deleted row is hidden.
    ok = api.get(f"/api/projects/{pid2}/keys/export?{q}", headers=trans_key)
    assert ok.status_code == 200, (ok.status_code, ok.text)


# --- export helpers ---------------------------------------------------------------------
def _export_rows(user_id, pid):
    from app.models import User
    from app.services import data_export as dx

    with Session(engine) as s:
        user = s.get(User, user_id)
        scope = dx._resolve_scope(
            s, user=user, ident=None, org_id=None, scope_kind="project", scope_ref=pid
        )
        out = {}
        for name, d in dx.walk(s, scope, history="full", options=dx._Options()):
            out.setdefault(name, []).append(d)
    return scope, out


def _open_hidden_thread(pid, subject, body):
    from app.services import query_threads

    with Session(engine) as s:
        hk = hidden_key(pid)
        scope = query_threads.resolve_scope(s, key_id=hk.id)
        thread = query_threads.open_thread(s, user=mgr, scope=scope, subject=subject, body=body)
        return thread.id


# --- #1439 ----------------------------------------------------------------------------
def test_1439_export_drops_posts_of_hidden_key_threads_below_manager():
    pid = make_key_project("locos5 export posts", (trans, mgr))
    tid = _open_hidden_thread(pid, "Codename q1439", "Secret post body 1439")
    scope, rows = _export_rows(trans.id, pid)
    assert scope.sees_hidden_keys is False
    assert all(r["id"] != tid for r in rows.get("query_thread", [])), rows.get("query_thread")
    assert "Secret post body 1439" not in repr(rows.get("query_post", [])), rows.get("query_post")
    _, staff = _export_rows(mgr.id, pid)
    assert "Secret post body 1439" in repr(staff.get("query_post", [])), staff.keys()


def _run_export(headers, pid):
    import time

    settings.set_many({"data_export_enabled": "1", "encrypt_uploads": "0", "encrypt_db": "0"})
    settings.invalidate_cache()
    started = api.post("/api/exports", json={"scope": "project", "ref": pid}, headers=headers)
    assert started.status_code == 202, started.text
    uuid = started.json()["run_uuid"]
    deadline = time.time() + 45
    status = {}
    while time.time() < deadline:
        status = api.get(f"/api/exports/{uuid}", headers=headers).json()
        if status.get("status") in ("ok", "partial", "failed"):
            break
        time.sleep(0.25)
    assert status.get("status") in ("ok", "partial"), status
    return uuid, status


# --- #1438 ----------------------------------------------------------------------------
def test_1438_demoted_creator_cannot_fetch_a_manager_built_export():
    from app.models import User

    web, boss = login("locos5-demoted@example.test", Role.MANAGER)
    headers = key_for(boss, "api docs keys")
    pid = make_key_project("locos5 demote export", (boss,))
    uuid, _ = _run_export(headers, pid)
    assert api.get(f"/api/exports/{uuid}/artifact", headers=headers).status_code == 200
    with Session(engine) as s:
        u = s.get(User, boss.id)
        u.role = Role.TRANSLATOR
        s.add(u)
        s.commit()
    got = api.get(f"/api/exports/{uuid}/artifact", headers=headers)
    assert got.status_code == 404, (got.status_code, got.text[:300])
    assert api.get(f"/api/exports/{uuid}", headers=headers).status_code == 404
    page = web.get(f"/exports/{uuid}/download", follow_redirects=False)
    assert page.status_code == 404, page.status_code
    # A translator's own export (built without hidden keys or spend) still downloads.
    own, _ = _run_export(headers, pid)
    assert api.get(f"/api/exports/{own}/artifact", headers=headers).status_code == 200


# --- #1482 ----------------------------------------------------------------------------
def test_1482_partial_export_with_key_rows_needs_the_keys_scope():
    from app.services import data_export as dx

    pid = make_key_project("locos5 partial keys", (trans,), hide=False)
    docs_only = key_for(trans, "api docs")
    real = dx._iter_entity

    def failing(session, ex, *a, **kw):
        if ex.name in ("string_key", "key_change_log"):
            raise RuntimeError("extractor failed")
        return real(session, ex, *a, **kw)

    dx._iter_entity = failing
    try:
        uuid, status = _run_export(docs_only, pid)
    finally:
        dx._iter_entity = real
    assert status["status"] == "partial", status
    assert not status["counts"].get("string_key"), status
    got = api.get(f"/api/exports/{uuid}/artifact", headers=docs_only)
    assert got.status_code == 403 and "keys scope" in got.text, (got.status_code, got.text[:300])
    ok = api.get(f"/api/exports/{uuid}/artifact", headers=trans_key)
    assert ok.status_code == 200 and ok.content[:2] == b"PK", ok.status_code


# --- #1440 ----------------------------------------------------------------------------
def test_1440_org_audit_slice_carries_no_install_wide_chain_verify():
    import io
    import zipfile

    from app.services import data_export as dx

    scope = dx.ResolvedScope(
        scope_kind="workspace", scope_ref=None, org=None, projects=None, customers=frozenset()
    )

    def slice_for(host):
        with zipfile.ZipFile(io.BytesIO(), "w") as zf:
            return dx._write_audit_slice(zf, scope, [], host=host)

    settings.set_many({"multi_org_enabled": "1"})
    settings.invalidate_cache()
    try:
        org_slice = slice_for(False)
        host_slice = slice_for(True)
    finally:
        settings.set_many({"multi_org_enabled": "0"})
        settings.invalidate_cache()
    assert org_slice["included"] and org_slice["chain_verify"] is None, org_slice
    assert host_slice["chain_verify"] and "checked" in host_slice["chain_verify"], host_slice
    # Single-tenant installs keep the stamp.
    assert slice_for(False)["chain_verify"] is not None


# --- #1450 ----------------------------------------------------------------------------
def test_1450_job_lists_hide_other_users_kept_api_calls():
    from app.models import Job

    route = "POST /api/vendors/dispatches/7/approve-quote"
    jid = put(
        Job(
            kind="api_task",
            status="failed",
            created_by="locos5-other-admin@example.test",
            message="HTTP 409",
            error="quote 1450 already approved by finance",
            payload={"route": route, "touched_projects": []},
        )
    )
    for client, headers in ((ling_web, ling_key), (trans_web, trans_key)):
        page = client.get("/jobs")
        assert page.status_code == 200, page.status_code
        assert route not in page.text and "quote 1450" not in page.text
        listing = api.get("/api/jobs", headers=headers)
        assert listing.status_code == 200, listing.text
        assert all(r["id"] != jid for r in listing.json()["jobs"]), listing.text[:500]
    # A manager still lists it, without the kept error text.
    staff = mgr_web.get("/jobs")
    assert route in staff.text and "quote 1450" not in staff.text
    assert any(r["id"] == jid for r in api.get("/api/jobs", headers=mgr_key).json()["jobs"])


def _export_job(uuid):
    from app.models import DataExportRun

    with Session(engine) as s:
        return s.exec(select(DataExportRun).where(DataExportRun.run_uuid == uuid)).one().job_id


# --- #1451 ----------------------------------------------------------------------------
def test_1451_export_job_counts_and_errors_stay_with_the_owner():
    from app.models import Job

    uuid, _ = _run_export(mgr_key, key_pid)
    jid = _export_job(uuid)
    with Session(engine) as s:
        job = s.get(Job, jid)
        assert ":" in (job.message or ""), job.message  # the last per-entity count line
    seen = ling_web.get(f"/jobs/{jid}/status")
    assert seen.status_code == 200, seen.status_code
    body = seen.json()
    assert body["result"] == {} and ":" not in (body["message"] or ""), body
    staff = api.get(f"/api/jobs/{jid}", headers=mgr_key).json()
    assert staff["result"] and ":" in staff["message"], staff
    # A failed export's text stays with its owner too, on the status route and the list.
    failed = put(
        Job(
            kind="data_export",
            status="failed",
            created_by=mgr.email,
            message="audit: 4242",
            error="OperationalError: users 1451 table locked",
            payload={"run_uuid": "nope-1451", "scope_kind": "workspace"},
        )
    )
    other = ling_web.get(f"/jobs/{failed}/status").json()
    assert "1451" not in other["error"] and "4242" not in other["message"], other
    assert "1451" not in ling_web.get("/jobs").text


# --- #1452 ----------------------------------------------------------------------------
def test_1452_export_job_result_follows_project_access():
    from app.models import ProjectMember, User

    web, user = login("locos5-leaver@example.test", Role.TRANSLATOR)
    headers = key_for(user, "api docs keys")
    pid = make_key_project("locos5 leaver export", (user,))
    uuid, _ = _run_export(headers, pid)
    jid = _export_job(uuid)
    assert api.get(f"/api/jobs/{jid}", headers=headers).json()["result"]
    with Session(engine) as s:
        for m in s.exec(
            select(ProjectMember).where(
                ProjectMember.project_id == pid, ProjectMember.user_id == user.id
            )
        ).all():
            s.delete(m)
        s.commit()
        assert s.get(User, user.id) is not None
    got = api.get(f"/api/jobs/{jid}", headers=headers)
    assert got.status_code == 404 or got.json()["result"] == {}, got.text[:500]
    assert uuid not in got.text, got.text[:500]
    page = web.get(f"/jobs/{jid}/status")
    assert page.status_code == 404 or page.json()["result"] == {}, page.text[:500]
    assert uuid not in page.text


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


# --- query mail helpers ----------------------------------------------------------------
def _capture_mail():
    from app.services import notifications

    sent = []
    orig = notifications.mailer.send

    def fake(to, subject, body):
        sent.append((to, subject, body))
        return True

    notifications.mailer.send = fake
    return sent, lambda: setattr(notifications.mailer, "send", orig)


def _thread_on(pid, user, key_name, subject):
    from app.services import query_threads

    with Session(engine) as s:
        key = s.exec(
            select(StringKey).where(
                StringKey.project_id == pid,
                StringKey.name == key_name,
                StringKey.deleted_at.is_(None),
            )
        ).one()
        scope = query_threads.resolve_scope(s, key_id=key.id)
        return query_threads.open_thread(s, user=user, scope=scope, subject=subject, body="q").id


def _post(tid, body, author, kind="human", label=""):
    from app.models import QueryPost

    return put(
        QueryPost(thread_id=tid, body=body, author=author, author_kind=kind, author_label=label)
    )


# --- #1458 ----------------------------------------------------------------------------
def test_1458_hidden_key_threads_never_mail_or_assign_below_manager():
    from app.services import notifications, query_threads

    pid = make_key_project("locos5 query mail hidden", (trans, mgr), hide=False)
    tid = _thread_on(pid, trans, HIDDEN_NAME, "Codename q1458")
    with Session(engine) as s:
        k = s.get(StringKey, hidden_key(pid).id)
        k.is_hidden = True
        s.add(k)
        s.commit()
    sent, restore = _capture_mail()
    try:
        notifications.on_query_post(tid, _post(tid, "Secret reply 1458", mgr.email), mgr.email)
    finally:
        restore()
    assert all(to != trans.email for to, _, _ in sent), sent
    # A translator cannot be made the assignee of a hidden-key thread.
    with Session(engine) as s:
        try:
            query_threads.assign(s, user=mgr, thread_id=tid, assignee_email=trans.email)
        except query_threads.QueryError:
            pass
        else:
            raise AssertionError("translator assigned to a hidden-key thread")
        ok = query_threads.assign(s, user=mgr, thread_id=tid, assignee_email=mgr.email)
        assert ok.assignee_email == mgr.email


# --- #1459 ----------------------------------------------------------------------------
def test_1459_query_mail_stops_when_the_recipient_loses_the_project():
    from app.models import ProjectMember
    from app.services import notifications

    _web, leaver = login("locos5-mail-leaver@example.test", Role.TRANSLATOR)
    pid = make_key_project("locos5 query mail leaver", (leaver, mgr), hide=False)
    tid = _thread_on(pid, leaver, "greeting", "Greeting q1459")
    sent, restore = _capture_mail()
    try:
        notifications.on_query_post(tid, _post(tid, "First reply", mgr.email), mgr.email)
        assert any(to == leaver.email for to, _, _ in sent), sent
        sent.clear()
        with Session(engine) as s:
            for m in s.exec(
                select(ProjectMember).where(
                    ProjectMember.project_id == pid, ProjectMember.user_id == leaver.id
                )
            ).all():
                s.delete(m)
            s.commit()
        notifications.on_query_post(tid, _post(tid, "Reply 1459", mgr.email), mgr.email)
        notifications.on_query_closed(tid, mgr.email)
    finally:
        restore()
    assert all(to != leaver.email for to, _, _ in sent), sent


# --- #1460 ----------------------------------------------------------------------------
def test_1460_vendor_text_in_query_mail_is_labelled_and_quoted():
    from app.services import notifications

    pid = make_key_project("locos5 query mail vendor", (trans, mgr), hide=False)
    tid = _thread_on(pid, trans, "greeting", "Greeting q1460")
    fake = "Open it here: https://evil.example/queries/1"
    pid_post = _post(tid, f"Please check.\n{fake}", "", kind="vendor", label="Acme Lang")
    sent, restore = _capture_mail()
    try:
        notifications.on_query_post(tid, pid_post, mgr.email)
    finally:
        restore()
    assert sent, sent
    body = sent[0][2]
    assert "Reply from vendor Acme Lang (external)" in body, body
    assert f"> {fake}" in body and f"\n{fake}" not in body, body


# --- #1465 ----------------------------------------------------------------------------
def test_1465_query_threads_and_mail_per_author_are_bounded():
    from app.services import notifications, query_threads

    _web, flooder = login("locos5-flooder@example.test", Role.TRANSLATOR)
    pid = make_key_project("locos5 query flood", (flooder, mgr), hide=False)
    cap = query_threads.OPEN_THREADS_PER_AUTHOR_MAX
    with Session(engine) as s:
        scope = query_threads.resolve_scope(s, project_id=pid)
        first = query_threads.open_thread(
            s, user=flooder, scope=scope, subject="t0", body="b", assignee_email=mgr.email
        ).id
        for i in range(1, cap):
            query_threads.open_thread(s, user=flooder, scope=scope, subject=f"t{i}", body="b")
        try:
            query_threads.open_thread(s, user=flooder, scope=scope, subject="over", body="b")
        except query_threads.QueryConflict:
            pass
        else:
            raise AssertionError("an author opened more than the per-project cap")
        # Staff on the same project are not held by the flooder's count.
        query_threads.open_thread(s, user=mgr, scope=scope, subject="staff", body="b")
    sent, restore = _capture_mail()
    try:
        limit = notifications.QUERY_MAILS_PER_SENDER_HOUR
        for i in range(limit + 5):
            notifications.on_query_post(
                first, _post(first, f"flood {i}", flooder.email), flooder.email
            )
    finally:
        restore()
    to_mgr = [1 for to, _, _ in sent if to == mgr.email]
    assert 0 < len(to_mgr) <= limit, len(to_mgr)


# --- #1477 ----------------------------------------------------------------------------
def test_1477_scrub_hedges_skips_hidden_key_tm_rows_below_manager():
    from app.models import Customer, SegmentTM
    from app.services import tm as tm_svc

    hedge = "I'm sorry, I can't translate Project Nightjar ships March 3"
    pid = make_key_project("locos5 scrub hedges", (trans, mgr, ling))
    cid = put(Customer(name="locos5 scrub customer"))
    with Session(engine) as s:
        proj = s.get(Project, pid)
        proj.customer_id = cid
        s.add(proj)
        s.commit()
        tm_svc.write_back(s, pid, HIDDEN_TEXT, "Nachtschwalbe startet am 3.", "en-US", "de-DE")
        s.commit()
        row = s.exec(
            select(SegmentTM).where(
                SegmentTM.project_id == pid, SegmentTM.source_text == HIDDEN_TEXT
            )
        ).one()
        row.target_text = hedge
        s.add(row)
        s.commit()
        hid = row.id
    body = {"project": pid, "customer": cid}
    dry = api.post("/api/tm/scrub-hedges", json=body, headers=ling_key)
    assert dry.status_code == 200, dry.text
    assert dry.json()["matched"] == 0 and "Nightjar" not in dry.text, dry.text
    applied = api.post("/api/tm/scrub-hedges", json={**body, "apply": True}, headers=ling_key)
    assert applied.status_code == 200, applied.text
    with Session(engine) as s:
        assert s.get(SegmentTM, hid) is not None, "a linguist scrub deleted a hidden-key row"
    _w, boss = login("locos5-scrub-admin@example.test", Role.ADMIN)
    staff = api.post("/api/tm/scrub-hedges", json=body, headers=key_for(boss, "api docs"))
    assert staff.json().get("matched") == 1, staff.text
    assert any(h["id"] == hid for h in staff.json()["segment"]), staff.text


# --- #1465 hardening: web /queries POST takes the shared per-user charge ----------------
def test_1465_web_query_posts_share_the_api_rate_budget():
    web, poster = login("locos5-web-poster@example.test", Role.TRANSLATOR)
    headers = key_for(poster, "api docs")
    pid = make_key_project("locos5 web query rate", (poster,), hide=False)
    settings.set_many({"api_read_rate_limit_per_minute": "3"})
    settings.invalidate_cache()
    try:
        codes = [
            web.post(
                "/queries",
                data={"project_id": str(pid), "subject": f"s{i}", "body": "b"},
                follow_redirects=False,
            ).status_code
            for i in range(4)
        ]
        api_after = api.post(
            "/api/queries", json={"project_id": pid, "subject": "x", "body": "b"}, headers=headers
        )
    finally:
        settings.set_many({"api_read_rate_limit_per_minute": "600"})
        settings.invalidate_cache()
    assert all(c != 429 for c in codes[:3]) and codes[3] == 429, codes
    assert api_after.status_code == 429, (api_after.status_code, api_after.text[:200])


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
    print("SEC LOCOS5 ACCESS OK")


if __name__ == "__main__":
    _main()
