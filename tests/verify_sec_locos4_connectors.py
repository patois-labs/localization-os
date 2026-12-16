"""Security run 4, group "connectors".

  1. #1220 #1221 #1222 #1271 #1272 #1276: on a connection holding a saved credential a
     linguist may only NARROW the project-lane scope keys (NARROW_KEYS) and may not change a
     git base branch / locale style, the Plytix attribute map, a Document360, Freshdesk,
     mcp_cms or HubSpot source language, or the Airtable source / target columns.
  2. #1232: a manager's project-source bind compares a blank WordPress post_types, Shopify
     resource_types, HubSpot content_types and max_* as the connector's narrow default, and a
     fields allowlist set where there was none is widening.
  3. #1274 #1353: an mcp_cms endpoint path edit clears the stored credential, and a scope
     edit made while a rotation is being tested never ends with the new credential kept.

Offline + hermetic: throwaway LOC_TMS_DATA_DIR, no connector call leaves the process.

Final line: "SEC LOCOS4 CONNECTORS OK".
"""

import functools
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec4_conn_")

from fastapi.testclient import TestClient
from sqlmodel import Session

from app.db import engine, init_db
from app.main import app
from app.models import Customer, Role, User
from app.services import apikeys, settings
from app.services.connectors import store as cstore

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


def _customer(name):
    with Session(engine) as s:
        c = Customer(name=name)
        s.add(c)
        s.commit()
        s.refresh(c)
        return c.id


def _cfg(cid):
    return dict(cstore.get(cid).config or {})


def _mk(kind, cfg, *, credential=True, customer_id=None, secret=None):
    sec = secret if secret is not None else ({"api_token": _TOKEN} if credential else {})
    conn = cstore.create(kind, f"{kind}-sec4", cfg, sec, actor="admin", customer_id=customer_id)
    return conn.id


def _api(tok, url, body):
    return TestClient(app).post(url, headers={"X-Loc-Token": tok}, json=body)


_GH = {"repo": "acme/site", "source_paths": "locales/{locale}.json", "base_branch": "main"}

# (kind, base config, change a linguist must not make, change a linguist may make)
WIDEN_CASES = (
    (
        "github",
        _GH,
        {"source_paths": "config/appsettings.Developm{locale}t.json"},
        {"source_paths": "locales/{locale}.json"},
    ),
    ("github", _GH, {"source_paths": "Locales/{locale}.json"}, None),
    ("github", _GH, {"source_paths": ""}, None),
    ("github", _GH, {"base_branch": "release-private"}, {"base_branch": "main"}),
    ("github", {**_GH, "locale_style": "region"}, {"locale_style": "language"}, None),
    ("gitlab", _GH, {"base_branch": "other"}, None),
    ("bitbucket", _GH, {"source_paths": "**/*"}, None),
    (
        "contentful",
        {"space_id": "s", "content_types": "blogPost"},
        {"content_types": "blogPost,internalMemo"},
        {"content_types": "blogPost"},
    ),
    (
        "contentful",
        {"space_id": "s", "content_types": "a", "exclude_fields": "slug"},
        {"exclude_fields": ""},
        {"exclude_fields": "slug, title"},
    ),
    (
        "contentful",
        {"space_id": "s", "content_types": "a"},
        {"fields": "slug,title"},
        None,
    ),
    ("notion", {"parent_page_id": "p1", "source_depth": "1"}, {"source_depth": "5"}, None),
    (
        "airtable",
        {"base_id": "appA", "table": "T", "view": "viwNarrow"},
        {"view": ""},
        {"view": "viwNarrow"},
    ),
    (
        "airtable",
        {"base_id": "appA", "table": "T", "source_field": "Name", "target_field": "Name_{locale}"},
        {"target_field": "Name"},
        None,
    ),
    (
        "airtable",
        {"base_id": "appA", "table": "T", "source_field": "Name"},
        {"source_field": "Internal notes"},
        None,
    ),
    (
        "plytix",
        {"attribute_map": '{"name": {"fr": "name_fr"}}', "skus": "A1,A2"},
        {"attribute_map": '{"name": {"fr": "description"}}'},
        {"skus": "A1"},
    ),
    ("plytix", {"skus": "A1,A2"}, {"skus": ""}, None),
    ("document360", {"source_lang": "en"}, {"source_lang": "fr"}, {"source_lang": "en"}),
    ("freshdesk", {"domain": "acme", "source_lang": "en"}, {"source_lang": "fr"}, None),
    (
        "mcp_cms",
        {"mcp_url": "https://mcp.example/mcp", "preset": "strapi", "source_locale": "en"},
        {"source_locale": "fr"},
        None,
    ),
    ("hubspot", {"source_language": "en"}, {"source_language": "de"}, None),
    ("hubspot", {}, {"content_types": "site-pages,landing-pages"}, {"content_types": ""}),
    ("hubspot", {}, {"max_entries": "5000"}, {"max_entries": "10"}),
    ("wordpress", {"base_url": "https://wp.example"}, {"max_articles": "900"}, None),
)


@_ran
def test_linguist_cannot_widen_credentialed_scope():
    ltok, atok = _TOKENS["ling"], _TOKENS["admin"]
    for kind, base, wide, narrow in WIDEN_CASES:
        cid = _mk(kind, base)
        before = (_cfg(cid), cstore.get(cid).secret_enc)
        url = f"/api/connectors/{cid}/update"
        r = _api(ltok, url, {"config": wide})
        assert r.status_code == 403 and "Only an admin" in r.text, (
            kind,
            wide,
            r.status_code,
            r.text[:300],
        )
        assert (_cfg(cid), cstore.get(cid).secret_enc) == before, (kind, wide, _cfg(cid))
        # the stored values posted back (the web form re-posts every field) stay open
        same = {k: base.get(k, "") for k in wide}
        r = _api(ltok, url, {"config": same})
        assert r.status_code == 200, (kind, same, r.status_code, r.text[:300])
        if narrow is not None:
            r = _api(ltok, url, {"config": narrow})
            assert r.status_code == 200, (kind, narrow, r.status_code, r.text[:300])
        # no credential: nothing to protect, the linguist may set it
        bare = _mk(kind, base, credential=False)
        r = _api(ltok, f"/api/connectors/{bare}/update", {"config": wide})
        assert r.status_code == 200, (kind, wide, "bare", r.status_code, r.text[:300])
        # an admin may widen
        r = _api(atok, url, {"config": wide})
        assert r.status_code == 200, (kind, wide, "admin", r.status_code, r.text[:300])
    print(
        f"  1. {len(WIDEN_CASES)} widening / source-language / column changes admin only on a "
        "credentialed connection (#1220 #1221 #1222 #1271 #1272 #1276)"
    )


@_ran
def test_bind_blank_kind_defaults():
    from app.services import project_automation as pa

    r = pa._scope_refusal
    assert "widen" in r("wordpress", {"post_types": "posts,pages"}, False, {})
    assert "widen" in r("wordpress", {"post_types": "pages"}, False, {"post_types": ""})
    assert r("wordpress", {"post_types": "posts"}, False, {}) == ""
    assert "widen" in r("shopify", {"resource_types": "PRODUCT,PAGE,ARTICLE"}, False, {})
    assert r("shopify", {"resource_types": "PRODUCT"}, False, {}) == ""
    assert "widen" in r("hubspot", {"content_types": "site-pages,blog-posts"}, False, {})
    assert r("hubspot", {"content_types": "site-pages"}, False, {}) == ""
    assert "widen" in r("wordpress", {"max_articles": "5000"}, False, {})
    assert r("wordpress", {"max_articles": "20"}, False, {}) == ""
    assert "widen" in r("notion", {"max_pages": "26"}, False, {})
    assert "widen" in r("contentful", {"fields": "slug"}, False, {"fields": ""})
    assert r("contentful", {"fields": "title"}, False, {"fields": "title, body"}) == ""
    assert r("wordpress", {"post_types": "posts,pages"}, True, {}) == "", "an admin may widen"
    # a set wider value can still be narrowed back to the default
    assert r("wordpress", {"post_types": ""}, False, {"post_types": "posts,pages"}) == ""
    print(
        "  2. project bind: blank post_types / resource_types / content_types / max_* are the "
        "narrow default, a new fields allowlist widens (#1232)"
    )


@_ran
def test_credential_pins_path_and_rotation_scope():
    from app.services.connectors import connector_class
    from app.services.connectors.store_part2 import _has_credential as _has_cred

    # #1353: same origin, another path -> the static secret is cleared
    cid = _mk(
        "mcp_cms",
        {"mcp_url": "https://gw.example/tenantA/mcp", "preset": "strapi"},
        secret={"auth_mode": "bearer", "bearer_token": _TOKEN},
    )
    assert _has_cred(cstore.get(cid))
    cstore.update(
        cid,
        "mcp",
        {**_cfg(cid), "mcp_url": "https://gw.example/tenantB/mcp"},
        None,
        actor="ling",
    )
    assert not _has_cred(cstore.get(cid)), "path move kept the credential"
    # an unchanged URL (trailing slash only) keeps it
    cid = _mk(
        "mcp_cms",
        {"mcp_url": "https://gw.example/tenantA/mcp", "preset": "strapi"},
        secret={"auth_mode": "bearer", "bearer_token": _TOKEN},
    )
    cstore.update(
        cid, "mcp", {**_cfg(cid), "mcp_url": "https://gw.example/tenantA/mcp/"}, None, actor="x"
    )
    assert _has_cred(cstore.get(cid))

    # #1274: a repo edit lands while rotate_secret tests the new token
    gid = _mk("github", dict(_GH))
    cls = connector_class("github")
    real_test = cls.test

    def racing_test(self):
        cstore.update(gid, "gh", {**_cfg(gid), "repo": "acme/other-private"}, None, actor="ling")
        return True, "ok"

    cls.test = racing_test
    try:
        ok, msg = cstore.rotate_secret(gid, {"api_token": "fresh-token"}, actor="admin")
    finally:
        cls.test = real_test
    assert not ok and "changed" in msg, (ok, msg)
    assert not _has_cred(cstore.get(gid)), "rotation restored the moved credential"
    assert _cfg(gid)["repo"] == "acme/other-private"
    print(
        "  3. mcp_cms endpoint path pins the credential; rotation re-checks the full scope pin "
        "(#1353 #1274)"
    )


@_ran
def test_airtable_webhook_columns_and_records_ring():
    from app.services.connectors.store_part3 import _pinned_jobs

    ltok, btok = _TOKENS["ling"], _TOKENS["bound"]
    base = {"base_id": "appW", "table": "T", "source_field": "Notes"}
    cid = _mk("airtable", base)
    # a non-admin cannot swap the source column (refused before any egress)
    r = _api(
        ltok,
        f"/api/connectors/{cid}/airtable/webhook",
        {"record_ids": ["rec1"], "source_field": "Internal notes"},
    )
    assert r.status_code == 403 and "source field" in r.text, (r.status_code, r.text[:200])
    # explicit jobs: only convention columns, never the source column
    skipped = []
    kept = _pinned_jobs(
        [
            {"target_field": "Notes", "locale": "fr"},
            {"target_field": "Price", "locale": "fr"},
            {"target_field": "Notes (de)", "locale": "fr"},
            {"target_field": "Notes (de)", "locale": "de"},
            "junk",
        ],
        "Notes",
        "{src} ({loc})",
        base,
        skipped,
    )
    assert kept == [{"target_field": "Notes (de)", "locale": "de"}], kept
    assert [s["field"] for s in skipped] == ["Notes", "Price", "Notes (de)"], skipped
    # #1319: a customer-bound linguist cannot create rows in a shared global table
    gid = _mk("airtable", {"base_id": "appG", "table": "T"})
    r = _api(btok, f"/api/connectors/{gid}/airtable/records", {"rows": [{"Name": "x"}]})
    assert r.status_code == 403 and "read-only" in r.text.lower(), (r.status_code, r.text[:200])
    print(
        "  4. Airtable webhook keeps the configured source column and convention targets; "
        "records create is write-ringed (#1276 #1319)"
    )


@_ran
def test_json_structure_bounded_before_parse():
    import gzip
    import tracemalloc

    import httpx

    from app.services.connectors import base

    def resp(body, ctype="application/json", gz=False):
        headers = {"content-type": ctype}
        if gz:
            body = gzip.compress(body)
            headers["content-encoding"] = "gzip"
        return httpx.Response(200, content=body, headers=headers)

    bomb = b"[" + b"{}," * 1_200_000 + b"{}]"
    assert len(gzip.compress(bomb)) < 64 * 1024
    tracemalloc.start()
    try:
        r = resp(bomb, gz=True)
        try:
            base._read_response(r, lambda: None)
        except base.ResponseTooLarge:
            pass
        else:
            raise AssertionError("an 1.2M-object JSON body was accepted")
        _cur, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 100 * 1024 * 1024, peak
    # no content type, but a JSON body: still bounded
    r = resp(b"[" + b"0," * 1_100_000 + b"0]", ctype="")
    try:
        base._read_response(r, lambda: None)
    except base.ResponseTooLarge:
        pass
    else:
        raise AssertionError("an untyped JSON body was accepted")
    # ordinary JSON pages and non-JSON bodies are untouched
    ok = resp(b'{"results": [' + b'{"id": 1, "title": "a, b"},' * 2000 + b"{}]}")
    base._read_response(ok, lambda: None)
    assert len(ok.json()["results"]) == 2001
    txt = resp(b"a," * 1_100_000, ctype="text/csv")
    base._read_response(txt, lambda: None)
    print("  5. JSON response structure capped before parsing; normal pages unaffected (#1214)")


@_ran
def test_airtable_payload_dedup_linear():
    import time

    from app.services.connectors.airtable import (
        webhook_changed_record_ids,
        webhook_source_changed_record_ids,
    )

    n = 8_000
    recs = {f"rec{i:08d}": {"current": {"cellValuesByFieldId": {"fldS": "x"}}} for i in range(n)}
    payload = {"payloads": [{"changedTablesById": {"tbl1": {"changedRecordsById": recs}}}] * 2}
    t0 = time.perf_counter()
    ids = webhook_source_changed_record_ids(payload, {"fldS"})
    ids2 = webhook_changed_record_ids(payload)
    took = time.perf_counter() - t0
    assert len(ids) == n and ids[0] == "rec00000000" and ids[-1] == f"rec{n - 1:08d}"
    assert ids2 == ids
    assert took < 1.0, f"dedup of {n} ids took {took:.2f}s"
    print(f"  6. Airtable payload ids deduped linearly ({n} ids x2 in {took:.2f}s) (#1352)")


_ANSWERS = {
    "rfc.corp.example": ["10.0.0.5"],
    "meta.corp.example": ["169.254.169.254"],
    "pub.corp.example": ["8.8.8.8"],
}
_HOSTS = ("rfc.corp.example", "meta.corp.example", "nx.corp.example")


def _fake_resolve(host):
    import socket

    if host in _ANSWERS:
        return _ANSWERS[host]
    raise socket.gaierror(-2, "Name or service not known")


@_ran
def test_no_dns_oracle_on_any_path():
    import time

    from app.services import egress
    from app.services.connectors import base
    from app.services.connectors.store_part2 import TARGET_UNREACHABLE

    ltok = _TOKENS["ling"]
    sleeps = []
    real_sleep = base._sleep
    base._sleep = lambda s: sleeps.append(s)
    egress.set_test_resolver(_fake_resolve)
    try:
        for host in _HOSTS:
            # #1269: an unresolvable name is terminal (no backoff), like a blocked one
            cid = cstore.create(
                "jira",
                f"jira-{host}",
                {"base_url": f"https://{host}", "jql": "project = A"},
                {"email": "bot@x.test", "api_token": _TOKEN},
                actor="admin",
            ).id
            sleeps.clear()
            t0 = time.perf_counter()
            r = _api(ltok, f"/api/connectors/{cid}/test", {})
            took = time.perf_counter() - t0
            assert not sleeps, (host, sleeps, took)
            assert r.json()["message"] == TARGET_UNREACHABLE, (host, r.text[:200])
            # #1277: pull returns and stores the same text
            r = _api(ltok, f"/api/connectors/{cid}/pull", {})
            body = r.text
            assert host not in body and "resolve" not in body.lower(), (host, body[:300])
            assert TARGET_UNREACHABLE in body, (host, body[:300])
            assert cstore.get(cid).last_message == TARGET_UNREACHABLE, cstore.get(cid).last_message
            # #1270: ServiceNow reads the same for blocked and unresolvable targets
            sid = cstore.create(
                "servicenow",
                f"sn-{host}",
                {"base_url": f"https://{host}", "knowledge_base": "a" * 32},
                {"username": "bot", "password": _TOKEN},
                actor="admin",
            ).id
            r = _api(ltok, f"/api/connectors/{sid}/test", {})
            assert r.json()["message"] == TARGET_UNREACHABLE, (host, r.text[:200])
            # #1277: rotate reads the same
            ok, msg = cstore.rotate_secret(cid, {"email": "bot@x.test", "api_token": "new"})
            assert not ok and msg == TARGET_UNREACHABLE, (host, msg)
    finally:
        egress.set_test_resolver(None)
        base._sleep = real_sleep
    print(
        "  7. blocked / metadata / NXDOMAIN read the same on test, pull, rotate and ServiceNow, "
        "with no retry delay (#1269 #1270 #1277)"
    )


@_ran
def test_proxy_pool_refuses_unresolvable_name():
    import httpx

    from app.services import egress

    sent = []

    class Recorder(httpx.BaseTransport):
        def handle_request(self, request):
            sent.append(str(request.url))
            return httpx.Response(200)

    inner = httpx.HTTPTransport(proxy="http://127.0.0.1:9")
    gt = egress.GuardedTransport("connector", transport=inner, resolver=_fake_resolve)
    assert gt.proxied
    gt.inner = Recorder()  # what the proxy would have received
    for url in ("http://nx.corp.example/", "http://rfc.corp.example/"):
        try:
            gt.handle_request(httpx.Request("GET", url))
        except egress.EgressBlocked:
            pass
        else:
            raise AssertionError(f"{url} reached the proxy")
    assert not sent, sent
    gt.handle_request(httpx.Request("GET", "http://pub.corp.example/"))
    assert sent == ["http://pub.corp.example/"], sent
    print("  8. behind a proxy a name with no app-side answer is refused before the proxy (#1282)")


@_ran
def test_webhook_backlog_coalesces():
    import pathlib
    from unittest.mock import patch

    from app.models import Job, JobStatus
    from app.services import jobs
    from app.services.connectors import webhooks

    cap = webhooks.WEBHOOK_MAX_QUEUED_PER_CONNECTION
    cid = 991278

    def pl(ids):
        return {"connection_id": cid, "webhook_record_ids": ids, "webhook_article_ids": ids}

    with (
        patch.object(jobs, "ensure_workers", lambda: None),
        patch.object(jobs, "_enqueue", lambda *a, **k: None),
    ):
        made = [webhooks.submit_webhook_job(cid, pl([f"JUNK-{i}"])) for i in range(cap)]
        # a real delivery past the cap is folded into a queued job, not refused
        jid = webhooks.submit_webhook_job(cid, pl(["REAL-1", "REAL-2"]))
        assert jid in made, (jid, made)
        with Session(engine) as s:
            ids = s.get(Job, jid).payload["webhook_record_ids"]
        assert "REAL-1" in ids and "REAL-2" in ids, ids
        # every queued job full: refused (the route keeps a Jira edit as pending instead)
        for k, j in enumerate(made):
            with Session(engine) as s:
                have = len(s.get(Job, j).payload["webhook_record_ids"])
            assert webhooks._coalesce_into(j, [f"FILL-{k}-{n}" for n in range(100 - have)]) == j
        try:
            webhooks.submit_webhook_job(cid, pl(["REAL-3"]))
        except webhooks.WebhookBacklogFull:
            pass
        else:
            raise AssertionError("a full backlog accepted more ids than its jobs hold")
    src = pathlib.Path("app/web/api_part2.py").read_text(encoding="utf-8")
    assert "except webhooks.WebhookBacklogFull:" in src and "jira_record_pending(cid" in src
    with Session(engine) as s:
        for j in made:
            row = s.get(Job, j)
            row.status = JobStatus.FAILED
            s.add(row)
        s.commit()
    print("  9. webhook backlog cap folds new ids into queued jobs instead of refusing (#1278)")


@_ran
def test_jira_pending_visible_clearable_and_unpinned():
    import pathlib

    cid = _mk("jira", {"base_url": "https://sec4.atlassian.net", "jql": "project = A"})
    cstore.jira_record_pending(cid, [f"F{i}-1" for i in range(500)])
    cstore.jira_record_pending(cid, ["REAL-1", "REAL-2"])
    assert "REAL-1" not in cstore.jira_pending(cid)
    assert cstore.jira_pending_dropped(cid) == 2, cstore.jira_pending_dropped(cid)
    tpl = pathlib.Path("app/templates/connection.html").read_text(encoding="utf-8")
    assert "jira_pending_dropped" in tpl and "jira-clear-pending" in tpl
    # a linguist cannot plant or reset the counter through the config writers
    r = _api(
        _TOKENS["ling"], f"/api/connectors/{cid}/update", {"config": {"jira_pending_dropped": 0}}
    )
    assert r.status_code == 403, (r.status_code, r.text[:200])
    # the /api twin of the web button: admin only, a linguist changes nothing
    url = f"/api/connectors/{cid}/jira/clear-pending"
    r = _api(_TOKENS["ling"], url, {})
    assert r.status_code == 403 and len(cstore.jira_pending(cid)) == 500, r.status_code
    r = _api(_TOKENS["admin"], url, {})
    assert r.status_code == 200 and r.json()["cleared"] == 500, (r.status_code, r.text[:200])
    assert cstore.jira_pending(cid) == [] and cstore.jira_pending_dropped(cid) == 0
    cstore.jira_record_pending(cid, ["LOC-9"])
    assert cstore.jira_clear_pending(cid, actor="admin") == 1
    assert cstore.jira_pending(cid) == [] and cstore.jira_pending_dropped(cid) == 0

    # release: one unknown key no longer pins the list
    good = ["LOC-1", "LOC-2", "LOC-3", "LOC-4", "LOC-5"]
    bad = {"GONE-7", "FAKE-9"}
    cstore.jira_record_pending(
        cid, ["LOC-1", "GONE-7", "LOC-2", "LOC-3", "FAKE-9", "LOC-4", "LOC-5"]
    )
    seen = []
    real = cstore.jira_translate

    def fake(cid_, issue_keys=None, **kw):
        seen.append(list(issue_keys))
        if bad & set(issue_keys):
            return False, "ConnectorError: Jira search failed (400): does not exist", {}
        return True, f"translated {len(issue_keys)}", {"retain_keys": []}

    cstore.jira_translate = fake
    try:
        ok, msg, summary = cstore.jira_translate_pending(cid, actor="admin")
    finally:
        cstore.jira_translate = real
    assert ok and summary.get("dropped_unknown_keys") == 2, (ok, msg, summary)
    assert cstore.jira_pending(cid) == [], cstore.jira_pending(cid)
    released = {k for call in seen for k in call if not (bad & set(call))}
    assert released == set(good), released
    print(
        "  10. Jira pending: overflow counted and shown, admin clear, unknown keys no longer "
        "pin (#1273)"
    )


def main():
    init_db()
    settings.set_many({"security_auth_required": "1"})
    settings.invalidate_cache()
    try:
        _TOKENS.update(
            ling=_key("ling-sec4@x.test", Role.LINGUIST),
            admin=_key("admin-sec4@x.test", Role.ADMIN),
        )
        cust_a = _customer("Cust-A-sec4")
        _TOKENS.update(cust_a=cust_a, bound=_key("bound-sec4@x.test", Role.LINGUIST, cust_a))
        test_linguist_cannot_widen_credentialed_scope()
        test_bind_blank_kind_defaults()
        test_credential_pins_path_and_rotation_scope()
        test_airtable_webhook_columns_and_records_ring()
        test_json_structure_bounded_before_parse()
        test_airtable_payload_dedup_linear()
        test_no_dns_oracle_on_any_path()
        test_proxy_pool_refuses_unresolvable_name()
        test_webhook_backlog_coalesces()
        test_jira_pending_visible_clearable_and_unpinned()
    finally:
        settings.set_many({"security_auth_required": "0"})
        settings.invalidate_cache()
    defined = {n for n, v in globals().items() if n.startswith("test_") and callable(v)}
    assert defined == set(_RAN), sorted(defined ^ set(_RAN))
    print("SEC LOCOS4 CONNECTORS OK")


if __name__ == "__main__":
    main()
