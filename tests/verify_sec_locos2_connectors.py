"""Security run 2, group "connectors": who may write a connection's config and run state.

  1. #855 #858 #880: run state the server keeps on a connection (confluence_children,
     airtable_webhook, lane_of / lane_project_id, *_hashes ...) is refused for a non-admin on
     /api create and update (403, config untouched); posting the same value back still works;
     an admin is unaffected.
  2. #858: the Airtable webhook URLs refuse a base or webhook id that is not a plain id, so a
     forged registration can never aim the stored token at another Airtable path.
  3. #877 #879 (and the run-2 lows on Jira target_field / Salesforce api_version): the scope
     fields of Zendesk, Zoho, Help Scout, Sanity, WordPress, Sitecore, Salesforce and Jira are
     admin only on a connection holding a saved credential.
  4. #878: publish switches are admin only to turn on; Zendesk draft is admin only to turn off.
  5. #912: web connection delete is admin only and audited; the button is hidden for others.
  6. #913 (#880 variant): a customer-bound linguist cannot reconnect (OAuth), edit, rotate or
     /api-update a shared global connection; the OAuth callback check uses the write ring.
  7. #903: a git connection's workflow_id from another org is refused at run time.
  8. #904: /api create by a customer-bound linguist is confined to its own customer.

Offline + hermetic: throwaway LOC_TMS_DATA_DIR, no connector call leaves the process.

Final line: "SEC LOCOS2 CONNECTORS OK".
"""

import functools
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec2_conn_")

import httpx
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.db import engine, init_db
from app.main import app
from app.models import AuditLog, Connection, Customer, Organization, Project, Role, User, Workflow
from app.services import apikeys, security, settings
from app.services import connectors as reg
from app.services.connectors import store as cstore
from tests._csrf import csrf_for

_LOGIN_SECRET = "sec2-conn-pass-123456"  # pregate: allow-secret throwaway fixture login
_TOKEN = "fixture-token"  # pregate: allow-secret fake fixture credential

_RAN = []
_TOKENS = {}


def _ran(fn):
    """Record that a test_ function actually ran (checked at the end of main)."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        out = fn(*args, **kwargs)
        _RAN.append(fn.__name__)
        return out

    return wrapper


def _user(email, role, customer_id=None):
    with Session(engine) as s:
        u = User(email=email, name=email, role=role, active=True, customer_id=customer_id)
        s.add(u)
        s.commit()
        s.refresh(u)
        return u.id


def _key(email, role, customer_id=None):
    uid = _user(email, role, customer_id)
    _r, tok = apikeys.create_key(uid, email)
    return tok


def _web(email, role, customer_id=None):
    security.create_user(email, email, role, _LOGIN_SECRET)
    if customer_id is not None:
        with Session(engine) as s:
            u = s.exec(select(User).where(User.email == email)).first()
            u.customer_id = customer_id
            s.add(u)
            s.commit()
    c = TestClient(app)
    csrf_for(c)
    r = c.post(
        "/auth/login",
        data={"email": email, "password": _LOGIN_SECRET, "next": "/"},
        follow_redirects=False,
    )
    assert r.status_code == 303, (email, r.status_code)
    csrf_for(c)
    return c


def _customer(name):
    with Session(engine) as s:
        c = Customer(name=name)
        s.add(c)
        s.commit()
        s.refresh(c)
        return c.id


def _cfg(cid):
    return dict(cstore.get(cid).config or {})


def _mk(kind, cfg, *, credential=True, customer_id=None):
    secret = {"api_token": _TOKEN} if credential else {}
    conn = cstore.create(kind, f"{kind}-sec2", cfg, secret, actor="admin", customer_id=customer_id)
    return conn.id


def _api(tok, url, body):
    return TestClient(app).post(url, headers={"X-Loc-Token": tok}, json=body)


@_ran
def test_server_owned_seam():
    cid = _mk("confluence", {"base_url": "https://sec2.atlassian.net", "space_key": "HELP"})
    row = cstore.get(cid)
    for key, val in (
        ("confluence_children", {"100:fr-fr": "1003"}),
        ("airtable_webhook", {"id": "achX", "base_id": "appA"}),
        ("lane_of", 1),
        ("lane_project_id", 2),
        ("confluence_hashes", {"100:fr-fr": "x"}),
        ("github_branch_state", {"b": "c"}),
    ):
        err = cstore.scope_admin_error(
            "confluence", row, {key: val}, caller_is_admin=False, actor="ling"
        )
        assert "run state" in err, (key, err)
        assert not cstore.scope_admin_error("confluence", row, {key: val}, caller_is_admin=True)
        # create (no row yet) is refused the same way
        assert "run state" in cstore.scope_admin_error(
            "airtable", None, {key: val}, caller_is_admin=False
        ), key
    # the same stored value posted back unchanged (a GET-then-POST client) is not a change
    cstore.patch_config(cid, {"confluence_children": {"1:fr-fr": "2"}})
    row = cstore.get(cid)
    assert not cstore.scope_admin_error(
        "confluence", row, {"confluence_children": {"1:fr-fr": "2"}}, caller_is_admin=False
    )
    # ordinary settings stay open
    assert not cstore.scope_admin_error(
        "confluence", row, {"target_locales": "de-DE", "max_pages": "5"}, caller_is_admin=False
    )
    print("  1a. seam: run-state keys refused for a non-admin, open to admins and round trips")


@_ran
def test_server_owned_api():
    ltok, atok = _TOKENS["ling"], _TOKENS["admin"]
    # #855: confluence_children through /api update
    cid = _mk("confluence", {"base_url": "https://sec2.atlassian.net", "space_key": "HELP"})
    r = _api(
        ltok, f"/api/connectors/{cid}/update", {"config": {"confluence_children": {"7:fr": "1003"}}}
    )
    assert r.status_code == 403 and "run state" in r.text, (r.status_code, r.text[:300])
    assert "confluence_children" not in _cfg(cid)
    # #858: a forged airtable_webhook through /api update
    aid = _mk("airtable", {"base_id": "appA", "table": "T"})
    forged = {"id": "../../../appOTHER/tblX?records[]=rec1", "base_id": "appA"}
    r = _api(ltok, f"/api/connectors/{aid}/update", {"config": {"airtable_webhook": forged}})
    assert r.status_code == 403, (r.status_code, r.text[:300])
    assert "airtable_webhook" not in _cfg(aid)
    # #880: planting a lane on /api create
    r = _api(
        ltok,
        "/api/connectors",
        {
            "kind": "airtable",
            "name": "evil-lane",
            "config": {"lane_of": aid, "lane_project_id": 1, "sync_next_at": "2000-01-01"},
        },
    )
    assert r.status_code == 403 and "run state" in r.text, (r.status_code, r.text[:300])
    with Session(engine) as s:
        assert not [c for c in s.exec(select(Connection)).all() if c.name == "evil-lane"]
    # ordinary updates still pass for the linguist; an admin may set run state
    r = _api(ltok, f"/api/connectors/{cid}/update", {"config": {"target_locales": "de-DE"}})
    assert r.status_code == 200, r.text[:300]
    r = _api(
        atok, f"/api/connectors/{cid}/update", {"config": {"confluence_children": {"7:fr": "8"}}}
    )
    assert r.status_code == 200 and _cfg(cid)["confluence_children"] == {"7:fr": "8"}, r.text
    print("  1b. /api: confluence_children, airtable_webhook, lane_of refused (403, untouched)")


@_ran
def test_airtable_webhook_ids():
    from app.services.connectors.airtable_part2 import _webhooks_url

    for base, wid in (
        ("appA", "../../../appOTHER/tblX?records[]=rec1"),
        ("appA", "ach1/../x"),
        ("app/../x", "ach1"),
        ("appA", "ach1#frag"),
        ("", "ach1"),
    ):
        try:
            _webhooks_url("https://api.airtable.com/v0", base, wid)
        except reg.ConnectorError:
            continue
        raise AssertionError((base, wid))
    assert (
        _webhooks_url("https://x/v0", "appA", "achB1") == "https://x/v0/bases/appA/webhooks/achB1"
    )
    # end to end: a forged registration already in the row (written before this fix) is
    # refused before any request leaves; the stored token never reaches another path.
    aid = _mk("airtable", {"base_id": "appA", "table": "T"})
    cstore.patch_config(
        aid,
        {"airtable_webhook": {"id": "../../../appOTHER/tblX?records[]=rec1", "base_id": "appA"}},
    )
    sent = []

    def _handler(request):
        sent.append(str(request.url))
        return httpx.Response(200, json={})

    _ok, _msg = cstore.unregister_airtable_webhook(
        aid, actor="admin", transport=httpx.MockTransport(_handler)
    )
    assert not [u for u in sent if "appOTHER" in u or "records" in u], sent
    print("  2. Airtable webhook ids: traversal and query ids refused, nothing sent")


SCOPE_CASES = (
    # kind, base config, key, widened value
    ("zendesk", {"subdomain": "acme", "section_id": "11"}, "section_id", ""),
    ("zendesk", {"subdomain": "acme", "category_id": "5"}, "category_id", "6"),
    ("zoho", {"api_domain": "https://desk.zoho.com", "department_id": "1"}, "department_id", "2"),
    ("helpscout", {"collection_map": '{"a":{"fr":"b"}}'}, "collection_map", '{"p":{"fr":"q"}}'),
    ("sanity", {"project_id": "abc", "dataset": "staging"}, "dataset", "production"),
    (
        "wordpress",
        {"base_url": "https://wp.example", "source_status": "publish"},
        "source_status",
        "private",
    ),
    (
        "sitecore",
        {"base_url": "https://cm.example", "root_path": "/sitecore/content/A"},
        "root_path",
        "/sitecore/content/B",
    ),
    (
        "salesforce",
        {"login_url": "https://login.salesforce.com", "api_version": "v60.0"},
        "api_version",
        "v60.0/sobjects/User/describe#",
    ),
    (
        "jira",
        {
            "base_url": "https://sec2.atlassian.net",
            "jql": "project = A",
            "target_field": "customfield_1",
        },
        "target_field",
        "summary",
    ),
)


@_ran
def test_scope_fields():
    ltok, atok = _TOKENS["ling"], _TOKENS["admin"]
    for kind, base, key, wide in SCOPE_CASES:
        cid = _mk(kind, base)
        url = f"/api/connectors/{cid}/update"
        r = _api(ltok, url, {"config": {key: wide}})
        assert r.status_code == 403 and "Only an admin" in r.text, (kind, key, r.status_code)
        assert _cfg(cid).get(key) == base[key], (kind, _cfg(cid))
        # another DECLARED setting stays open (run 5: undeclared keys are admin only)
        from app.services import connectors as _reg

        cap = next(f.name for f in _reg.spec(kind).config_fields if f.name.startswith("max_"))
        r = _api(ltok, url, {"config": {key: base[key], cap: "5"}})
        assert r.status_code == 200, (kind, r.status_code, r.text[:300])
        r = _api(atok, url, {"config": {key: wide}})
        assert r.status_code == 200 and _cfg(cid)[key] == wide, (kind, r.text[:300])
        # a connection with no saved credential: the editor brings their own
        bare = _mk(kind, base, credential=False)
        r = _api(ltok, f"/api/connectors/{bare}/update", {"config": {key: wide}})
        assert r.status_code == 200, (kind, "bare", r.status_code, r.text[:300])
        f = next(x for x in reg.spec(kind).config_fields if x.name == key)
        assert "Only an admin" in f.help, (kind, key, f.help)
    print("  3. scope fields of 8 kinds admin only on a credentialed connection; help names it")


@_ran
def test_live_edit_flags():
    ltok, atok = _TOKENS["ling"], _TOKENS["admin"]
    from app.services.connectors import store_common

    for kind, keys in store_common.LIVE_EDIT_ADMIN_FIELDS.items():
        for key in keys:
            r = _api(ltok, "/api/connectors", {"kind": kind, "name": "x", "config": {key: "1"}})
            assert r.status_code == 403 and "turn on" in r.text, (kind, r.status_code, r.text)
    cid = _mk("wordpress", {"base_url": "https://wp.example", "publish": "0"})
    url = f"/api/connectors/{cid}/update"
    r = _api(ltok, url, {"config": {"publish": "1"}})
    assert r.status_code == 403 and _cfg(cid)["publish"] == "0", r.text[:300]
    r = _api(ltok, url, {"config": {"publish": "0", "max_articles": "3"}})
    assert r.status_code == 200, r.text[:300]
    r = _api(atok, url, {"config": {"publish": "1"}})
    assert r.status_code == 200 and _cfg(cid)["publish"] == "1", r.text[:300]
    # leaving it on, or turning it off, stays open
    r = _api(ltok, url, {"config": {"publish": "1"}})
    assert r.status_code == 200, r.text[:300]
    # Zendesk draft is on by default: turning it OFF is the live-edit change
    zid = _mk("zendesk", {"subdomain": "acme"})
    for off in ("0", "false", "no"):
        r = _api(ltok, f"/api/connectors/{zid}/update", {"config": {"draft": off}})
        assert r.status_code == 403 and "turn off" in r.text, (off, r.status_code, r.text)
    r = _api(ltok, f"/api/connectors/{zid}/update", {"config": {"draft": "1"}})
    assert r.status_code == 200, r.text[:300]
    r = _api(atok, f"/api/connectors/{zid}/update", {"config": {"draft": "0"}})
    assert r.status_code == 200 and _cfg(zid)["draft"] == "0", r.text[:300]
    print("  4. publish switches admin only to turn on; Zendesk draft admin only to turn off")


@_ran
def test_web_delete_admin_only():
    ling, admin = _TOKENS["web_ling"], _TOKENS["web_admin"]
    cid = _mk("airtable", {"base_id": "appD", "table": "T"})
    page = ling.get(f"/connectors/connection/{cid}")
    assert page.status_code == 200 and f"/connectors/connection/{cid}/delete" not in page.text
    r = ling.post(f"/connectors/connection/{cid}/delete", follow_redirects=False)
    assert r.status_code == 403, r.status_code
    assert cstore.get(cid) is not None
    page = admin.get(f"/connectors/connection/{cid}")
    assert f"/connectors/connection/{cid}/delete" in page.text
    r = admin.post(f"/connectors/connection/{cid}/delete", follow_redirects=False)
    assert r.status_code == 303 and cstore.get(cid) is None, r.status_code
    with Session(engine) as s:
        rows = s.exec(
            select(AuditLog).where(
                AuditLog.action == "connector.delete", AuditLog.target == f"connection:{cid}"
            )
        ).all()
    assert rows, "web delete wrote no audit row"
    print("  5. web delete: linguist 403 (button hidden); admin deletes, audited")


@_ran
def test_bound_linguist_cannot_write_global():
    bound = _TOKENS["web_bound"]
    btok = _TOKENS["bound"]
    settings.set_many({"oauth_airtable_client_id": "sec2-client"})
    settings.invalidate_cache()
    gid = _mk("airtable", {"base_id": "appG", "table": "T"})
    before = cstore.get(gid).secret_enc
    r = bound.post(
        "/connectors/airtable/oauth/start", data={"cid": str(gid)}, follow_redirects=False
    )
    assert r.status_code == 403, (r.status_code, r.headers.get("location"))
    r = bound.post(
        f"/connectors/connection/{gid}",
        data={"name": "x", "base_id": "appG", "table": "T", "view": "v2"},
        follow_redirects=False,
    )
    assert r.status_code == 403 and "view" not in _cfg(gid), r.status_code
    r = bound.post(
        f"/connectors/connection/{gid}/rotate", data={"api_key": "patEVIL"}, follow_redirects=False
    )
    assert r.status_code == 403 and cstore.get(gid).secret_enc == before, r.status_code
    r = _api(btok, f"/api/connectors/{gid}/update", {"config": {"view": "v2"}})
    assert r.status_code == 403 and "view" not in _cfg(gid), (r.status_code, r.text[:200])
    # the callback's own check is the write ring too
    from app.services.connectors import oauth as conn_oauth

    with Session(engine) as s:
        u = s.exec(select(User).where(User.email == "bound-web@x.test")).first()
    row = cstore.get(gid)
    assert not conn_oauth.connection_authorized(row, u, conn_oauth.connection_scope(row))
    own = cstore.get(
        _mk("airtable", {"base_id": "appO", "table": "T"}, customer_id=_TOKENS["cust_a"])
    )
    assert conn_oauth.connection_authorized(own, u, conn_oauth.connection_scope(own))
    r = _api(btok, f"/api/connectors/{own.id}/update", {"config": {"view": "v3"}})
    assert r.status_code == 200 and _cfg(own.id)["view"] == "v3", (r.status_code, r.text[:200])
    print("  6. bound linguist: global connection read-only (OAuth reconnect, edit, rotate, /api)")


@_ran
def test_git_foreign_workflow():
    from app.services.connectors.git_core import GitRefused, _refuse_foreign_workflow

    with Session(engine) as s:
        org_b = Organization(name="OrgB-sec2")
        s.add(org_b)
        s.commit()
        s.refresh(org_b)
        org_a = s.exec(select(Organization)).first()
        wf_b = Workflow(name="wf-b", org_id=org_b.id)
        wf_a = Workflow(name="wf-a", org_id=org_a.id)
        proj = Project(name="keys-a", org_id=org_a.id)
        s.add_all([wf_b, wf_a, proj])
        s.commit()
        for obj in (wf_b, wf_a, proj):
            s.refresh(obj)
        msgs = []
        for wid in (wf_b.id, 999999):
            try:
                _refuse_foreign_workflow(s, proj, wid)
            except GitRefused as exc:
                msgs.append(str(exc).replace(str(wid), "<id>"))
            else:
                raise AssertionError(f"workflow {wid} was accepted")
        # foreign and missing read the same: no existence oracle
        assert msgs[0] == msgs[1] and "not available" in msgs[0], msgs
        _refuse_foreign_workflow(s, proj, wf_a.id)
    print("  7. git workflow_id: another org's or a missing workflow refused, same message")


@_ran
def test_api_create_bound_confined():
    btok = _TOKENS["bound"]
    other = _customer("Cust-B-sec2")
    for cust in (other, None):
        body = {"kind": "airtable", "name": f"bound-{cust}", "config": {}}
        if cust is not None:
            body["customer_id"] = cust
        r = _api(btok, "/api/connectors", body)
        assert r.status_code == 200, (r.status_code, r.text[:300])
        assert cstore.get(r.json()["id"]).customer_id == _TOKENS["cust_a"], r.json()
    print("  8. /api create by a bound linguist is confined to its own customer (#904)")


@_ran
def test_return_to_drops_messages():
    from app.services import connected_projects as cp

    v = "/projects/7?src_ok=1&src_msg=Security%20notice%3A%20re-enter%20your%20token#source"
    assert cp.safe_return_to(v) == "/projects/7?src_ok=1#source", cp.safe_return_to(v)
    assert cp.safe_return_to("/projects/7?err=x") == "/projects/7"
    assert cp.safe_return_to("/projects/7?preview=1") == "/projects/7?preview=1"
    print("  9. connector-create return_to: message parameters dropped (low)")


@_ran
def test_egress_message_no_address():
    from app.services import egress

    egress.set_test_resolver(lambda host: ["10.77.66.55"])
    try:
        egress.validate_target("https://jira.corp-sec2.example")
    except egress.EgressBlocked as exc:
        assert "10.77.66.55" not in str(exc) and "non-public address" in str(exc), str(exc)
    else:
        raise AssertionError("a private answer was allowed")
    finally:
        egress.set_test_resolver(None)
    print("  10. egress refusal no longer names the private address a name resolves to (low)")


@_ran
def test_jira_push_field_guard():
    from app.services.connectors.base import PulledItem

    sent = []

    def _handler(request):
        sent.append((request.method, str(request.url)))
        return httpx.Response(204)

    cls = reg.connector_class("jira")
    for target in ("summary", "description", "customfield_9"):
        jc = cls(
            {
                "base_url": "https://sec2.atlassian.net",
                "target_mode": "field",
                "target_field": target,
                "source_field": "summary,customfield_9",
            },
            {"email": "a@x.test", "api_token": _TOKEN},
            transport=httpx.MockTransport(_handler),
        )
        n, msg = jc.push([PulledItem(external_id="LOC-1", field="summary", text="Bonjour")])
        assert n == 0 and "Nothing was pushed" in msg, (target, n, msg)
    assert not sent, sent
    print("  11. Jira push: field mode never overwrites a source field (#641 on push, low)")


@_ran
def test_salesforce_api_version():
    cls = reg.connector_class("salesforce")
    for bad in ("v60.0/sobjects/User/describe#", "v60.0?x=1", "../v60.0", "latest"):
        sf = cls({"api_version": bad}, {})
        try:
            sf._api_version()
        except reg.ConnectorError:
            continue
        raise AssertionError(bad)
    assert cls({"api_version": "v61.0"}, {})._api_version() == "v61.0"
    assert cls({"api_version": "61.0"}, {})._api_version() == "v61.0"
    assert cls({}, {})._api_version().startswith("v")
    print("  12. Salesforce api_version must be a version (low)")


@_ran
def test_language_set_org():
    from app.models import LanguageSet

    with Session(engine) as s:
        org_a = s.exec(select(Organization).order_by(Organization.id)).first()
        org_b = Organization(name="OrgB-langset-sec2")
        s.add(org_b)
        s.commit()
        s.refresh(org_b)
        foreign = LanguageSet(name="b-set", target_locales=["ja-JP"], org_id=org_b.id)
        own = LanguageSet(name="a-set", target_locales=["de-DE"], org_id=org_a.id)
        s.add_all([foreign, own])
        s.commit()
        s.refresh(foreign)
        s.refresh(own)
        org_a_id = org_a.id
    conn = cstore.create("airtable", "ls-a", {}, {}, actor="admin", org_id=org_a_id)
    for write in (
        lambda: cstore.update(conn.id, "", {"language_set_id": str(foreign.id)}, None),
        lambda: cstore.patch_config(conn.id, {"language_set_id": str(foreign.id)}),
        lambda: cstore.create(
            "airtable", "ls-b", {"language_set_id": foreign.id}, {}, org_id=org_a_id
        ),
    ):
        try:
            write()
        except reg.ConnectorError as exc:
            assert "not found" in str(exc), exc
        else:
            raise AssertionError("another org's language set was accepted")
    assert not _cfg(conn.id).get("language_set_id")
    cstore.patch_config(conn.id, {"language_set_id": str(own.id)})
    assert _cfg(conn.id)["language_set_id"] == str(own.id)
    assert cstore.effective_locales(cstore.get(conn.id)) == ["de-DE"]
    # A row that already names another org's set (written before the fix) reads it as
    # missing, and it no longer blocks that set's owner from deleting it.
    from app.services import languages

    with Session(engine) as s:
        row = s.get(Connection, conn.id)
        row.config = {**(row.config or {}), "language_set_id": str(foreign.id)}
        s.add(row)
        s.commit()
    assert "ja-JP" not in cstore.effective_locales(cstore.get(conn.id))
    assert languages.reference_count(foreign.id)["total"] == 0
    print("  13. a connection may name only its own org's language set (low)")


@_ran
def test_web_retry_job_readable():
    from app.models import Job

    ling, admin = _TOKENS["web_ling"], _TOKENS["web_admin"]
    cid = _mk("airtable", {"base_id": "appR", "table": "T"})
    with Session(engine) as s:
        job = Job(
            kind="connector_translate",
            status="done",
            payload={"connection_id": cid},
            result={"failures": [{"external_id": f"rec{i}"} for i in range(25)]},
            created_by="scheduler",
        )
        s.add(job)
        s.commit()
        s.refresh(job)
        jid = job.id

    def _queued():
        with Session(engine) as s:
            return [
                j
                for j in s.exec(select(Job).where(Job.kind == "connector_translate")).all()
                if (j.payload or {}).get("retry_failures") and j.payload["connection_id"] == cid
            ]

    r = ling.post(
        f"/connectors/connection/{cid}/retry", data={"job_id": str(jid)}, follow_redirects=False
    )
    assert r.status_code == 303 and "ok=0" in r.headers["location"], r.headers
    assert not _queued(), "a linguist re-ran someone else's job"
    r = admin.post(
        f"/connectors/connection/{cid}/retry", data={"job_id": str(jid)}, follow_redirects=False
    )
    assert r.status_code == 303 and "ok=0" not in r.headers["location"], r.headers
    assert _queued(), "the admin retry was not queued"
    print("  14. web /retry: only the job's reader may re-run its failures (low)")


def main():
    init_db()
    test_server_owned_seam()
    test_return_to_drops_messages()
    test_egress_message_no_address()
    test_jira_push_field_guard()
    test_salesforce_api_version()
    settings.set_many({"security_auth_required": "1"})
    settings.invalidate_cache()
    try:
        cust_a = _customer("Cust-A-sec2")
        _TOKENS.update(
            cust_a=cust_a,
            ling=_key("ling-sec2@x.test", Role.LINGUIST),
            admin=_key("admin-sec2@x.test", Role.ADMIN),
            bound=_key("bound-sec2@x.test", Role.LINGUIST, cust_a),
            web_ling=_web("ling-web@x.test", Role.LINGUIST),
            web_admin=_web("admin-web@x.test", Role.ADMIN),
            web_bound=_web("bound-web@x.test", Role.LINGUIST, cust_a),
        )
        test_server_owned_api()
        test_airtable_webhook_ids()
        test_scope_fields()
        test_live_edit_flags()
        test_web_delete_admin_only()
        test_bound_linguist_cannot_write_global()
        test_git_foreign_workflow()
        test_api_create_bound_confined()
        test_language_set_org()
        test_web_retry_job_readable()
    finally:
        settings.set_many({"security_auth_required": "0"})
        settings.invalidate_cache()
    defined = {n for n, v in globals().items() if n.startswith("test_") and callable(v)}
    assert defined == set(_RAN), sorted(defined ^ set(_RAN))
    print("SEC LOCOS2 CONNECTORS OK")


if __name__ == "__main__":
    main()
