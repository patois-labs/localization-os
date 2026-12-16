"""Security run 3, group "connectors".

  1. #1050 #1107: Salesforce username / record_type_id, Contentful space_id / environment /
     source_locale, Freshdesk, Intercom and Document360 scope ids, WordPress post_types /
     source_category / source_tag and the source_locale of Strapi, Akeneo, Sitecore and Drupal
     are admin only on a connection holding a saved credential.
  2. #1051: HubSpot content_state=published, Drupal edit_published and Salesforce
     refresh_online are admin only to turn on.
  3. #1063: a manager's project-source bind cannot widen a blank WordPress source_status or
     Notion source_depth (blank is the narrow default, not "everything").
  4. #1053: WordPress explicit article ids (translate, retry, show) outside the admin-set
     source_status or free-tier source category / tag are treated as not found.
  5. #1052: an over-deep Jira ADF comment or source field is skipped, not a failed run.
  6. #1049: MCP OAuth refuses a URL (a shared CIMD id) as a dynamic-registration client id.
  7. #1062 #1129 #1130: the anonymous CIMD fetch resolves its host once inside the 5 s budget
     (fail closed), ignores egress_private_allowlist, gives one message for every fetch
     failure, and refuses a non-ASCII client id.
  8. #1166: a customer-bound linguist cannot change a shared global connection through the
     schedule, Airtable webhook register / unregister, resolve-link or rediscover-fields
     routes (/api and web).
  9. #1106: a git connection's workflow_id naming another customer's, an archived or a
     project-foreign workflow gets the same refusal as a missing id, before launch.
 10. #1108: Jira issue keys are bounded and a full pending list refuses new keys instead of
     evicting real ones.
 11. #1117: a non-admin's connector test reads the same for an RFC1918, loopback, metadata or
     unresolvable target (no internal DNS oracle); an admin still sees the reason.

Offline + hermetic: throwaway LOC_TMS_DATA_DIR, no connector call leaves the process.

Final line: "SEC LOCOS3 CONNECTORS OK".
"""

import functools
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec3_conn_")

from datetime import UTC

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.db import engine, init_db
from app.main import app
from app.models import Customer, Role, User
from app.services import apikeys, security, settings
from app.services import connectors as reg
from app.services.connectors import store as cstore
from tests._csrf import csrf_for

_LOGIN_SECRET = "sec3-conn-pass-123456"  # pregate: allow-secret throwaway fixture login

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
    conn = cstore.create(kind, f"{kind}-sec3", cfg, secret, actor="admin", customer_id=customer_id)
    return conn.id


def _api(tok, url, body):
    return TestClient(app).post(url, headers={"X-Loc-Token": tok}, json=body)


# (kind, base config, key, new value) - every change a linguist must not make on a
# credentialed connection (#1050, #1107).
SCOPE_CASES = (
    ("salesforce", {"username": "int@acme.test"}, "username", "sysadmin@acme.test"),
    ("salesforce", {"record_type_id": "012A"}, "record_type_id", ""),
    ("contentful", {"space_id": "spaceA"}, "space_id", "spaceB"),
    ("contentful", {"space_id": "s", "environment": "master"}, "environment", "prod2"),
    ("contentful", {"space_id": "s", "source_locale": "en-US"}, "source_locale", "de-DE"),
    ("freshdesk", {"domain": "acme", "folder_id": "11"}, "folder_id", ""),
    ("freshdesk", {"domain": "acme", "category_id": "7"}, "category_id", ""),
    ("intercom", {"help_center_id": "55"}, "help_center_id", ""),
    ("document360", {"category_id": "c1"}, "category_id", ""),
    ("document360", {"project_version_id": "v1"}, "project_version_id", "v2"),
    ("wordpress", {"base_url": "https://wp.example", "post_types": "posts"}, "post_types", "pages"),
    (
        "wordpress",
        {"base_url": "https://wp.example", "source_category": "4"},
        "source_category",
        "",
    ),
    ("wordpress", {"base_url": "https://wp.example", "source_tag": "9"}, "source_tag", ""),
    ("strapi", {"base_url": "https://cms.example", "source_locale": "en"}, "source_locale", "fr"),
    (
        "akeneo",
        {"base_url": "https://pim.example", "source_locale": "en_US"},
        "source_locale",
        "fr_FR",
    ),
    (
        "sitecore",
        {"base_url": "https://sc.example", "source_locale": "en"},
        "source_locale",
        "de-DE",
    ),
    ("drupal", {"base_url": "https://dr.example", "source_locale": "en"}, "source_locale", "fr"),
)


@_ran
def test_scope_identity_keys():
    ltok, atok = _TOKENS["ling"], _TOKENS["admin"]
    for kind, base, key, wide in SCOPE_CASES:
        cid = _mk(kind, base)
        before = cstore.get(cid).secret_enc
        url = f"/api/connectors/{cid}/update"
        r = _api(ltok, url, {"config": {key: wide}})
        assert r.status_code == 403 and "Only an admin" in r.text, (kind, key, r.status_code)
        assert _cfg(cid).get(key) == base[key], (kind, key, _cfg(cid))
        assert cstore.get(cid).secret_enc == before, (kind, key)
        # the same value posted back (the web form re-posts every field) stays open
        r = _api(ltok, url, {"config": {key: base[key]}})
        assert r.status_code == 200, (kind, key, r.status_code, r.text[:300])
        r = _api(atok, url, {"config": {key: wide}})
        assert r.status_code == 200 and _cfg(cid)[key] == wide, (kind, key, r.text[:300])
        bare = _mk(kind, base, credential=False)
        r = _api(ltok, f"/api/connectors/{bare}/update", {"config": {key: wide}})
        assert r.status_code == 200, (kind, key, "bare", r.status_code, r.text[:300])
        f = next(x for x in reg.spec(kind).config_fields if x.name == key)
        assert "Only an admin" in f.help, (kind, key, f.help)
    print(f"  1. {len(SCOPE_CASES)} scope / identity / source-locale keys admin only (#1050 #1107)")


@_ran
def test_live_edit_switches():
    ltok, atok = _TOKENS["ling"], _TOKENS["admin"]
    cases = (
        ("hubspot", {}, "content_state", "published", "draft"),
        ("hubspot", {}, "content_state", " Published ", "draft"),
        ("drupal", {"base_url": "https://dr.example"}, "edit_published", "1", "0"),
        ("salesforce", {}, "refresh_online", "1", "0"),
    )
    for kind, base, key, live, safe in cases:
        r = _api(
            ltok, "/api/connectors", {"kind": kind, "name": "x", "config": {**base, key: live}}
        )
        assert r.status_code == 403 and "turn on" in r.text, (kind, key, r.status_code, r.text)
        cid = _mk(kind, {**base, key: safe})
        url = f"/api/connectors/{cid}/update"
        r = _api(ltok, url, {"config": {key: live}})
        assert r.status_code == 403 and _cfg(cid)[key] == safe, (kind, key, r.text[:300])
        r = _api(ltok, url, {"config": {key: safe}})
        assert r.status_code == 200, (kind, key, r.text[:300])
        r = _api(atok, url, {"config": {key: live}})
        assert r.status_code == 200 and _cfg(cid)[key] == live, (kind, key, r.text[:300])
        # leaving it live, or turning it back off, stays open
        r = _api(ltok, url, {"config": {key: live}})
        assert r.status_code == 200, (kind, key, r.text[:300])
        r = _api(ltok, url, {"config": {key: safe}})
        assert r.status_code == 200 and _cfg(cid)[key] == safe, (kind, key, r.text[:300])
        f = next(x for x in reg.spec(kind).config_fields if x.name == key)
        assert "Only an admin" in f.help, (kind, key, f.help)
    print(
        "  2. HubSpot content_state=published, Drupal edit_published, Salesforce refresh_online admin only (#1051)"  # noqa: E501
    )


@_ran
def test_bind_blank_default_not_widest():
    from app.services import project_automation as pa

    for cur in ({}, {"source_status": ""}):
        for wide in ("private", "draft", "any", "future"):
            msg = pa._scope_refusal("wordpress", {"source_status": wide}, False, current=cur)
            assert msg, (cur, wide)
        assert not pa._scope_refusal("wordpress", {"source_status": "publish"}, False, current=cur)
        assert not pa._scope_refusal("wordpress", {"source_status": ""}, False, current=cur)
        assert not pa._scope_refusal("wordpress", {"source_status": "any"}, True, current=cur)
    assert pa._scope_refusal("notion", {"source_depth": "50"}, False, current={})
    assert pa._scope_refusal("notion", {"source_depth": "2"}, False, current={"source_depth": ""})
    assert not pa._scope_refusal("notion", {"source_depth": "1"}, False, current={})
    # a set wider value can still be narrowed by a manager
    assert not pa._scope_refusal(
        "notion", {"source_depth": "2"}, False, current={"source_depth": "3"}
    )
    print(
        "  3. project bind: blank source_status / source_depth compare as their narrow default (#1063)"  # noqa: E501
    )


def _wp_transport(posts, hits):
    import httpx

    def handle(request):
        hits.append(request.url.path)
        num = request.url.path.rstrip("/").rsplit("/", 1)[-1]
        if num in posts:
            return httpx.Response(200, json=posts[num])
        return httpx.Response(404, json={"code": "rest_post_invalid_id"})

    return httpx.MockTransport(handle)


@_ran
def test_wordpress_explicit_ids_scope():
    from app.services.connectors.wordpress import WordPressConnector

    def post(pid, status, cats=(4,)):
        return {
            "id": pid,
            "status": status,
            "type": "post",
            "categories": list(cats),
            "title": {"raw": f"T{pid}"},
            "content": {"raw": f"<p>Body {pid}</p>"},
            "excerpt": {"raw": ""},
            "translations": {},
        }

    posts = {
        "1": post(1, "publish"),
        "2": post(2, "draft"),
        "3": post(3, "private"),
        "4": post(4, "publish", cats=(9,)),
        "5": post(5, "trash"),
    }
    secret = {"username": "u", "application_password": "p"}  # pregate: allow-secret fixture

    def run(cfg, mode, ids):
        hits = []
        wc = WordPressConnector(
            {"base_url": "https://blog.example", **cfg},
            secret,
            transport=_wp_transport(posts, hits),
        )
        wc._mode_cache = mode
        refs = [r.get("ref") for r in wc.discover_articles(article_ids=ids)]
        shown = [bool(wc.show_post(i)) for i in ids]
        return refs, shown

    ids = ["posts:1", "posts:2", "posts:3", "posts:4", "posts:5"]
    refs, shown = run({}, "pro", ids)
    assert refs == ["posts:1", "posts:4"], refs
    assert shown == [True, False, False, True, False], shown
    refs, _ = run({"source_status": "private"}, "pro", ids)
    assert refs == ["posts:3"], refs
    refs, _ = run({"source_status": "any"}, "pro", ids)
    assert refs == ["posts:1", "posts:2", "posts:3", "posts:4"], refs
    # free tier: the source category is the language fence for named ids too
    refs, shown = run({"source_category": "4"}, "free", ids)
    assert refs == ["posts:1"], refs
    assert shown == [True, False, False, False, False], shown
    print("  4. WordPress named ids outside source_status / source category are not found (#1053)")


def _deep_adf(levels=60):
    node = {"type": "paragraph", "content": [{"type": "text", "text": "deep"}]}
    for _ in range(levels):
        node = {"type": "bulletList", "content": [{"type": "listItem", "content": [node]}]}
    return {"type": "doc", "version": 1, "content": [node]}


@_ran
def test_jira_deep_adf_skipped():
    import httpx

    from app.services.connectors.jira import JiraConnector, _adf_text

    deep = _deep_adf()
    assert _adf_text(deep) == ""
    flat = {
        "type": "doc",
        "version": 1,
        "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Hello"}]}],
    }

    def handle(request):
        if "search" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "issues": [
                        {"key": "A-1", "fields": {"description": deep, "summary": "one"}},
                        {"key": "A-2", "fields": {"description": flat, "summary": "two"}},
                    ],
                    "isLast": True,
                },
            )
        if request.url.path.endswith("/myself"):
            return httpx.Response(200, json={"accountId": "me"})
        if request.url.path.endswith("/comment"):
            return httpx.Response(
                200,
                json={
                    "comments": [
                        {"id": "1", "body": deep, "author": {"accountId": "x"}},
                        {"id": "2", "body": flat, "author": {"accountId": "x"}},
                    ]
                },
            )
        return httpx.Response(404, json={})

    jc = JiraConnector(
        {
            "base_url": "https://acme.atlassian.net",
            "jql": "project = A",
            "source_field": "description",
        },
        {"email": "a@x.test", "api_token": _TOKEN},
        transport=httpx.MockTransport(handle),
    )
    items = jc.pull()
    assert [i.external_id for i in items] == ["A-2"], items
    cm = jc.fetch_comments("A-1")
    assert [_adf_text(c["body"]) for c in cm] == ["", "Hello"], cm
    print("  5. Jira: an over-deep ADF comment or source field is skipped, the rest pulls (#1052)")


@_ran
def test_mcp_dcr_url_client_id_refused():
    import httpx

    from app.services.connectors import mcp_oauth
    from app.services.connectors.base import ConnectorError

    def reg_with(cid):
        def handle(request):
            return httpx.Response(201, json={"client_id": cid})

        return mcp_oauth.register_client(
            {"registration_endpoint": "https://auth.test/register"},
            "https://locos.test/connectors/oauth/callback",
            "LocOS",
            transport=httpx.MockTransport(handle),
        )

    for bad in (
        "https://locos.test/connectors/oauth/client-metadata.json",
        "HTTP://other.test/c.json",
        "https:x",
    ):
        try:
            reg_with(bad)
        except ConnectorError as exc:
            assert "URL" in str(exc), exc
        else:
            raise AssertionError(f"DCR client id {bad!r} was accepted")
    assert reg_with("abc-123_DEF") == {"client_id": "abc-123_DEF"}
    assert reg_with("urn:client:7") == {"client_id": "urn:client:7"}
    print("  6. MCP OAuth: a URL-shaped client id from dynamic registration is refused (#1049)")


@_ran
def test_cimd_fetch_dns_allowlist_ascii():
    import time

    import httpx

    from app.services import egress, mcp_as
    from app.services.mcp_as import OAuthError

    cid = "https://cimd.test/client.json"
    doc = {
        "client_id": cid,
        "client_name": "Tool",
        "redirect_uris": ["https://cimd.test/cb"],
        "token_endpoint_auth_method": "none",
    }
    hits = []
    mode = {"status": 200, "body": doc}

    def handle(request):
        hits.append(str(request.url))
        b = mode["body"]
        if isinstance(b, (dict, list)):
            return httpx.Response(mode["status"], json=b, headers={"cache-control": "no-store"})
        return httpx.Response(mode["status"], content=b, headers={"cache-control": "no-store"})

    calls = []

    def resolver_of(answers, delay=0.0):
        def resolve(host):
            calls.append(host)
            if delay:
                time.sleep(delay)
            return list(answers)

        return resolve

    def fetch(client_id=cid):
        try:
            return mcp_as._fetch_cimd(client_id), ""
        except OAuthError as exc:
            return None, str(exc)

    old_timeout = mcp_as._CIMD_TIMEOUT
    mcp_as.set_test_transport(httpx.MockTransport(handle))
    try:
        # #1062: one lookup per fetch, reused by preflight, transport check and dial
        egress.set_test_resolver(resolver_of(["93.184.216.34"]))
        got, err = fetch()
        assert got and got["client_name"] == "Tool", err
        assert calls == ["cimd.test"], calls
        # a slow nameserver: fail closed inside the budget, still one lookup
        mcp_as._CIMD_TIMEOUT = 0.5
        calls.clear()
        hits.clear()
        egress.set_test_resolver(resolver_of(["93.184.216.34"], delay=3.0))
        t0 = time.monotonic()
        got, err = fetch()
        took = time.monotonic() - t0
        assert got is None and "too long" in err, err
        assert took < 1.5, took
        assert calls == ["cimd.test"] and not hits, (calls, hits)
        mcp_as._CIMD_TIMEOUT = old_timeout
        # #1129: egress_private_allowlist never admits the anonymous CIMD fetch
        settings.set_many({"egress_private_allowlist": "10.0.0.0/8"})
        settings.invalidate_cache()
        egress.set_test_resolver(resolver_of(["10.1.2.3"]))
        got, err = fetch()
        assert got is None and not hits, (err, hits)
        assert "10.1.2.3" not in err and "allowlist" not in err, err
        # one message for a wrong status, a non-JSON body or another client's document
        egress.set_test_resolver(resolver_of(["93.184.216.34"]))
        msgs = set()
        for status, body in (
            (404, {"x": 1}),
            (500, b"oops"),
            (200, b"<html>"),
            (200, {**doc, "client_id": "https://x.test/y"}),
        ):
            mode.update(status=status, body=body)
            got, err = fetch()
            assert got is None, (status, body)
            msgs.add(err)
        assert len(msgs) == 1, msgs
        mode.update(status=200, body=doc)
        # #1130: a non-ASCII (homoglyph) client id host is refused before any fetch
        hits.clear()
        got, err = fetch("https://сlaude.ai/meta.json")
        assert got is None and not hits and "https URL" in err, (err, hits)
    finally:
        mcp_as._CIMD_TIMEOUT = old_timeout
        egress.set_test_resolver(None)
        mcp_as.set_test_transport(None)
        settings.set_many({"egress_private_allowlist": ""})
        settings.invalidate_cache()
    print(
        "  7. CIMD fetch: one bounded lookup, no private allowlist, one fetch-failure text, ASCII host (#1062 #1129 #1130)"  # noqa: E501
    )


@_ran
def test_bound_write_ring_state_routes():
    btok, web = _TOKENS["bound"], _TOKENS["web_bound"]
    cases = (
        (
            "airtable",
            {"base_id": "appG", "table": "T"},
            "schedule",
            "schedule",
            {"every_minutes": 15},
        ),
        (
            "airtable",
            {"base_id": "appG", "table": "T"},
            "airtable/webhook/register",
            "airtable-webhook/register",
            {},
        ),
        (
            "airtable",
            {"base_id": "appG", "table": "T"},
            "airtable/webhook/unregister",
            "airtable-webhook/unregister",
            {},
        ),
        ("salesforce", {}, "salesforce/rediscover-fields", "salesforce/rediscover-fields", {}),
        ("notion", {"parent_page_id": "p1"}, "notion/resolve-link", "notion/resolve-link", {}),
        ("helpscout", {}, "helpscout/resolve-link", "helpscout/resolve-link", {}),
        (
            "wordpress",
            {"base_url": "https://wp.example"},
            "wordpress/resolve-link",
            "wordpress/resolve-link",
            {},
        ),
        (
            "servicenow",
            {"instance": "acme"},
            "servicenow/resolve-link",
            "servicenow/resolve-link",
            {},
        ),
    )
    for kind, cfg, api_path, web_path, body in cases:
        gid = _mk(kind, cfg)
        before = (dict(cstore.get(gid).config or {}), cstore.get(gid).secret_enc)
        r = _api(btok, f"/api/connectors/{gid}/{api_path}", body)
        assert r.status_code == 403 and "read-only" in r.text.lower(), (
            api_path,
            r.status_code,
            r.text[:200],
        )
        r = web.post(
            f"/connectors/connection/{gid}/{web_path}",
            data={k: str(v) for k, v in body.items()},
            follow_redirects=False,
        )
        assert r.status_code == 403, (web_path, r.status_code)
        row = cstore.get(gid)
        assert (dict(row.config or {}), row.secret_enc) == before, (api_path, row.config)
    # its own customer's connection: the schedule stays the bound linguist's to change
    own = _mk("airtable", {"base_id": "appO", "table": "T"}, customer_id=_TOKENS["cust_a"])
    r = _api(btok, f"/api/connectors/{own}/schedule", {"every_minutes": 30})
    assert r.status_code == 200, (r.status_code, r.text[:200])
    print(
        "  8. bound linguist: schedule, Airtable webhook, resolve-link, rediscover refused on a global connection (#1166)"  # noqa: E501
    )


@_ran
def test_git_workflow_ring_same_refusal():
    from datetime import datetime

    from app.models import Organization, Project, Workflow
    from app.services.connectors.git_core import GitRefused, _refuse_foreign_workflow

    cust_a, cust_b = _TOKENS["cust_a"], _customer("Cust-B-sec3")
    with Session(engine) as s:
        org = s.exec(select(Organization)).first()
        org_id = org.id if org else None
        proj = Project(name="keys-a-sec3", org_id=org_id, customer_id=cust_a)
        proj_b = Project(name="proj-b-sec3", org_id=org_id, customer_id=cust_b)
        s.add_all([proj, proj_b])
        s.commit()
        s.refresh(proj)
        s.refresh(proj_b)
        rows = {
            "other_customer": Workflow(
                name="Secret ClientB Launch", org_id=org_id, customer_id=cust_b
            ),
            "archived": Workflow(
                name="Old Archived Flow", org_id=org_id, archived_at=datetime.now(UTC)
            ),
            "other_project": Workflow(
                name="ClientB Project Flow", org_id=org_id, project_id=proj_b.id
            ),
            "own": Workflow(name="Own Flow", org_id=org_id, customer_id=cust_a),
            "global": Workflow(name="Global Flow", org_id=org_id),
        }
        s.add_all(rows.values())
        s.commit()
        ids = {k: (s.refresh(v), v.id)[1] for k, v in rows.items()}
        msgs = []
        for key in ("other_customer", "archived", "other_project"):
            try:
                _refuse_foreign_workflow(s, proj, ids[key])
            except GitRefused as exc:
                msgs.append(str(exc).replace(str(ids[key]), "<id>"))
            else:
                raise AssertionError(f"{key} workflow was accepted")
        try:
            _refuse_foreign_workflow(s, proj, 987654)
        except GitRefused as exc:
            msgs.append(str(exc).replace("987654", "<id>"))
        assert len(set(msgs)) == 1, msgs
        assert not any(n in msgs[0] for n in ("Secret", "Archived", "ClientB")), msgs[0]
        _refuse_foreign_workflow(s, proj, ids["own"])
        _refuse_foreign_workflow(s, proj, ids["global"])
    print(
        "  9. git workflow_id: another customer's, archived or project-foreign workflow reads as missing (#1106)"  # noqa: E501
    )


@_ran
def test_jira_pending_bounded():
    from app.services.connectors.jira import _ISSUE_KEY_RE

    assert _ISSUE_KEY_RE.fullmatch("ABC-123")
    assert not _ISSUE_KEY_RE.fullmatch("A" * 5000 + "-1")
    assert not _ISSUE_KEY_RE.fullmatch("ABC-" + "9" * 5000)
    cid = _mk("jira", {"base_url": "https://sec3.atlassian.net", "jql": "project = A"})
    out = cstore.jira_record_pending(cid, ["REAL-1", "A" * 200000 + "-1", "REAL-2"])
    assert out == ["REAL-1", "REAL-2"], out[:3]
    forged = [f"F{i}-1" for i in range(600)]
    out = cstore.jira_record_pending(cid, forged)
    assert len(out) == 500 and out[:2] == ["REAL-1", "REAL-2"], (len(out), out[:3])
    out = cstore.jira_record_pending(cid, ["LATE-9"])
    assert "LATE-9" not in out and out[:2] == ["REAL-1", "REAL-2"], out[:3]
    assert len(str(_cfg(cid).get("jira_pending"))) < 64 * 1024
    print(
        "  10. Jira pending: bounded key shape; a full list refuses new keys, never evicts (#1108)"
    )


@_ran
def test_connector_test_no_dns_oracle():
    import socket

    from app.services import egress

    answers = {
        "rfc.corp.example": ["10.0.0.5"],
        "loop.corp.example": ["127.0.0.1"],
        "meta.corp.example": ["169.254.169.254"],
    }

    def resolve(host):
        if host in answers:
            return answers[host]
        raise socket.gaierror(-2, "Name or service not known")

    ltok, atok = _TOKENS["ling"], _TOKENS["admin"]
    egress.set_test_resolver(resolve)
    try:
        seen, admin_seen = set(), set()
        for host in (
            "rfc.corp.example",
            "loop.corp.example",
            "meta.corp.example",
            "nx.corp.example",
        ):
            cid = cstore.create(
                "jira",
                f"jira-{host}",
                {"base_url": f"https://{host}", "jql": "project = A"},
                {"email": "bot@x.test", "api_token": _TOKEN},
                actor="admin",
            ).id
            r = _api(ltok, f"/api/connectors/{cid}/test", {})
            assert r.status_code == 400, (host, r.status_code, r.text[:200])
            msg = r.json()["message"]
            assert host not in msg and "allowlist" not in msg and "resolve" not in msg, msg
            assert "Jira email" not in msg, msg
            seen.add(msg)
            assert cstore.get(cid).last_message == msg, cstore.get(cid).last_message
            r = _api(atok, f"/api/connectors/{cid}/test", {})
            admin_seen.add(r.json()["message"])
        assert len(seen) == 1, seen
        assert len(admin_seen) > 1, admin_seen
    finally:
        egress.set_test_resolver(None)
    print(
        "  11. connector test: one message for blocked / loopback / metadata / NXDOMAIN targets (#1117)"  # noqa: E501
    )


def main():
    init_db()
    settings.set_many({"security_auth_required": "1"})
    settings.invalidate_cache()
    try:
        _TOKENS.update(
            ling=_key("ling-sec3@x.test", Role.LINGUIST),
            admin=_key("admin-sec3@x.test", Role.ADMIN),
        )
        cust_a = _customer("Cust-A-sec3")
        _TOKENS.update(
            cust_a=cust_a,
            bound=_key("bound-sec3@x.test", Role.LINGUIST, cust_a),
            web_bound=_web("bound-web-sec3@x.test", Role.LINGUIST, cust_a),
        )
        test_scope_identity_keys()
        test_live_edit_switches()
        test_bind_blank_default_not_widest()
        test_wordpress_explicit_ids_scope()
        test_jira_deep_adf_skipped()
        test_mcp_dcr_url_client_id_refused()
        test_cimd_fetch_dns_allowlist_ascii()
        test_bound_write_ring_state_routes()
        test_git_workflow_ring_same_refusal()
        test_jira_pending_bounded()
        test_connector_test_no_dns_oracle()
    finally:
        settings.set_many({"security_auth_required": "0"})
        settings.invalidate_cache()
    defined = {n for n, v in globals().items() if n.startswith("test_") and callable(v)}
    assert defined == set(_RAN), sorted(defined ^ set(_RAN))
    print("SEC LOCOS3 CONNECTORS OK")


if __name__ == "__main__":
    main()
