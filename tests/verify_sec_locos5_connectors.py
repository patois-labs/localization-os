"""Security run 5, group "connectors".

  1. #1390 #1392 #1462 #1463 #1507: the narrow-only scope check (connection update and
     project bind) parses each key the way its connector reads it: default-on
     include_subfolders, separator-only lists, exact git source_paths on bind, max_* caps
     as to_int / fetch_cap read them (Airtable's two defaults), exact field-name case, and
     Zendesk label_names as an AND filter.
  2. #1498: a linguist can not move a credentialed git connection's source through the
     source_language alias, nor change locale_style / plural_style on any git kind.

Offline + hermetic: throwaway LOC_TMS_DATA_DIR, no connector call leaves the process.

Final line: "SEC LOCOS5 CONNECTORS OK".
"""

import functools
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec5_conn_")

from fastapi.testclient import TestClient
from sqlmodel import Session

from app.db import engine, init_db
from app.main import app
from app.models import Role, User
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


def _key(email, role):
    with Session(engine) as s:
        u = User(email=email, name=email, role=role, active=True)
        s.add(u)
        s.commit()
        s.refresh(u)
        uid = u.id
    _r, tok = apikeys.create_key(uid, email)
    return tok


def _cfg(cid):
    return dict(cstore.get(cid).config or {})


def _mk(kind, cfg, *, secret=None):
    sec = secret if secret is not None else {"api_token": _TOKEN}
    return cstore.create(kind, f"{kind}-sec5", cfg, sec, actor="admin").id


def _api(tok, url, body):
    return TestClient(app).post(url, headers={"X-Loc-Token": tok}, json=body)


_GH = {"repo": "acme/site", "source_paths": "locales/{locale}.json", "base_branch": "main"}

# (kind, stored config, values a non-admin must not set, values a non-admin may set)
NARROW_CASES = (
    # #1390: the connectors read include_subfolders as on unless 0/false/no/off
    ("gdocs", {"include_subfolders": "0"}, ["", "enabled", "2", "1", "TRUE"], ["0", "off", "No"]),
    ("msgraph", {"include_subfolders": "0"}, ["", "enabled", "2", "yes"], ["0", "false"]),
    # #1392: a separator-only list names nothing, which the connectors read as no filter
    ("plytix", {"skus": "MUG-001,MUG-002"}, [",", " ; ", "\n,", ""], ["MUG-001", "MUG-002;"]),
    ("msgraph", {"extensions": "docx"}, [",", " ; ", "xlsx", "docx,pptx"], ["docx", ".DOCX"]),
    ("contentful", {"fields": "title,body"}, [",", " ; ", "title,slug"], ["title", "body;"]),
    # #1507: exclude_fields (and fields allowlists) match field names exactly
    (
        "contentful",
        {"exclude_fields": "internalNotes"},
        ["INTERNALNOTES", "internalnotes", ",", ""],
        ["internalNotes", "internalNotes,slug"],
    ),
    ("strapi", {"exclude_fields": "secret"}, ["Secret"], ["secret"]),
    ("sanity", {"fields": "title"}, ["Title"], ["title"]),
    ("hubspot", {"exclude_fields": "notes"}, ["", "other"], ["NOTES", "notes,x"]),
    # #1463: max_* as to_int / fetch_cap read it; Airtable's translate run defaults to 500
    ("zendesk", {"max_articles": "10"}, ["9.5", "nan", "1e1", "-inf", "", "11"], ["9", " 10 "]),
    ("airtable", {"max_records": "200"}, ["", "abc", "201"], ["200", "150"]),
    ("airtable", {"max_records": "100"}, ["", "1e3"], ["99"]),
)


@_ran
def test_narrow_check_parses_like_the_connector():
    from app.services import project_automation as pa

    ltok, atok = _TOKENS["ling"], _TOKENS["admin"]
    n = 0
    for kind, base, wide, narrow in NARROW_CASES:
        key = next(iter(base))
        cid = _mk(kind, base)
        url = f"/api/connectors/{cid}/update"
        for v in wide:
            before = _cfg(cid)
            r = _api(ltok, url, {"config": {key: v}})
            assert r.status_code == 403 and "Only an admin" in r.text, (
                kind,
                key,
                v,
                r.status_code,
                r.text[:300],
            )
            assert _cfg(cid) == before, (kind, key, v, _cfg(cid))
            assert "widen" in pa._scope_refusal(kind, {key: v}, False, base), ("bind", kind, v)
            assert pa._scope_refusal(kind, {key: v}, True, base) == "", ("admin bind", kind, v)
            n += 1
        for v in narrow:
            assert pa._scope_refusal(kind, {key: v}, False, base) == "", ("bind", kind, key, v)
            r = _api(ltok, url, {"config": {key: v}})
            assert r.status_code == 200, (kind, key, v, r.status_code, r.text[:300])
            r = _api(atok, url, {"config": base})  # restore the admin's value
            assert r.status_code == 200, (kind, "admin restore", r.text[:300])
    # #1392: Zendesk label_names is an AND filter: dropping a label widens, adding narrows
    zd = {"label_names": "public,reviewed"}
    for v in (",", "public", "reviewed;", "Public,reviewed", ",".join(f"x{i}" for i in range(10))):
        assert "widen" in pa._scope_refusal("zendesk", {"label_names": v}, False, zd), v
    for v in ("public,reviewed", "public,reviewed,faq", "reviewed;public"):
        assert pa._scope_refusal("zendesk", {"label_names": v}, False, zd) == "", v
    # #1462: bind applies the exact git source_paths rule of the connection screens
    for kind in ("github", "gitlab", "bitbucket"):
        for cur, v in (
            (_GH, "Locales/{locale}.json"),
            ({**_GH, "source_paths": ""}, "secrets/{locale}.yml"),
            (_GH, ","),
        ):
            assert "widen" in pa._scope_refusal(kind, {"source_paths": v}, False, cur), (kind, v)
        assert pa._scope_refusal(kind, {"source_paths": _GH["source_paths"]}, False, _GH) == ""
        assert pa._scope_refusal(kind, {"source_paths": "Locales/{locale}.json"}, True, _GH) == ""
    print(
        f"  1. {n} widening spellings refused on update and bind; include_subfolders, "
        "separator-only lists, max_* caps, field-name case, label_names AND and git "
        "source_paths on bind parse like the connector (#1390 #1392 #1462 #1463 #1507)"
    )


@_ran
def test_git_source_alias_and_styles_admin_only():
    from app.services.connectors.git_core import load_settings

    ltok, atok = _TOKENS["ling"], _TOKENS["admin"]
    for kind in ("github", "gitlab", "bitbucket"):
        cid = _mk(kind, {**_GH, "target_locales": "fr-FR,en-US"})
        url = f"/api/connectors/{cid}/update"
        for change in (
            {"source_language": "de-DE"},
            {"locale_style": "language"},
            {"plural_style": "flat"},
        ):
            before = _cfg(cid)
            r = _api(ltok, url, {"config": change})
            assert r.status_code == 403 and "Only an admin" in r.text, (
                kind,
                change,
                r.status_code,
                r.text[:300],
            )
            assert _cfg(cid) == before, (kind, change)
        r = _api(atok, url, {"config": {"source_language": "de-DE"}})
        assert r.status_code == 200, (kind, r.text[:300])
        # the alias no longer moves the source of a git run
        assert load_settings(_cfg(cid), cid).source_locale == "en-US", kind
    print(
        "  2. git source_language / locale_style / plural_style admin only, and the "
        "source_language alias no longer sets a git run's source (#1498)"
    )


@_ran
def test_json_token_cap_whatever_the_type():
    import gzip

    import httpx

    from app.services.connectors import base

    def check(body, ctype, refused=True):
        r = httpx.Response(
            200,
            content=gzip.compress(body),
            headers={"content-type": ctype, "content-encoding": "gzip"},
        )
        try:
            base._read_response(r, lambda: None)
        except base.ResponseTooLarge:
            assert refused, (ctype, body[:8])
        else:
            assert not refused, (ctype, body[:8])

    bomb = b"[" + b"[]," * 1_200_000 + b"[]]"
    check(b" " * 64 + bomb, "text/plain")
    check(b"\xef\xbb\xbf" + bomb, "text/plain")
    check(b"\r\n" * 5000 + bomb, "")
    check(bomb.decode().encode("utf-16"), "application/octet-stream")
    sse = b"event: message\ndata: " + bomb + b"\n\n"
    check(sse, "text/event-stream; charset=utf-8")
    # a CSV or prose body full of commas is not JSON and is not refused
    check(b"a," * 1_100_000, "text/csv", refused=False)
    check(b"  plain text, " * 100_000, "text/plain", refused=False)
    print("  3. JSON token cap applies after any whitespace / BOM run and to SSE replies (#1375)")


@_ran
def test_mcp_oauth_total_deadline():
    import httpx

    from app.services import egress
    from app.services.connectors import base, mcp_oauth

    clock = [1000.0]

    def tick():
        clock[0] += 1.0
        return clock[0]

    class Drip(httpx.SyncByteStream):
        def __iter__(self):
            for _ in range(10_000):
                yield b" "

    t = httpx.MockTransport(lambda req: httpx.Response(200, stream=Drip()))
    egress.set_test_resolver(lambda host: ["8.8.8.8"])
    old = mcp_oauth._monotonic
    mcp_oauth._monotonic = tick
    try:
        with mcp_oauth._client(t) as c:
            try:
                mcp_oauth._send(c, "GET", "https://as.example/.well-known/x")
            except base.ConnectorError as e:
                assert "too long" in str(e), e
            else:
                raise AssertionError("a dripping authorization server was read to the end")
        assert clock[0] - 1000.0 < 40, clock[0]  # stopped at the 30 s budget
        # a prompt answer is unaffected
        clock[0] = 1000.0
        fast = httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True}))
        with mcp_oauth._client(fast) as c:
            assert mcp_oauth._send(c, "GET", "https://as.example/x")[0] == 200
    finally:
        mcp_oauth._monotonic = old
        egress.set_test_resolver(None)
    import re

    with open(os.path.join(_ROOT, "app", "web", "connectors.py"), encoding="utf-8") as fh:
        src = fh.read()
    assert re.search(r"offload_long\(\s*request,\s*conn_oauth\.begin_authorize", src)
    assert not re.search(r"offload_blocking\(\s*conn_oauth\.begin_authorize", src)
    print(
        "  4. MCP OAuth requests share one total deadline; oauth/start is a capped holder (#1376)"
    )


@_ran
def test_email_shape_linear():
    import time

    from app.services.connectors import contentful_part1, drupal_fields, hubspot
    from app.services.connectors import strapi_field_classification_heu as strapi_h

    evil = "a@" + "." * 20_000 + "@"
    calls = (
        lambda v: contentful_part1._value_is_machine(v),
        lambda v: hubspot._value_is_machine(v),
        lambda v: drupal_fields.classify("body", v),
        lambda v: strapi_h._classify_field("body", v),
    )
    for fn in calls:
        t0 = time.perf_counter()
        fn(evil)
        took = time.perf_counter() - t0
        assert took < 0.05, took
    # the same email shape as before
    for v, want in (
        ("ann@example.com", True),
        ("ann@example.com\n", True),
        ("a@b..c", True),
        ("ann@intranet", False),
        ("ann@.com", False),
        ("ann@com.", False),
        ("two words@example.com", False),
        ("a@b@c.d", False),
    ):
        assert bool(contentful_part1._EMAIL_RE.match(v)) is want, v
        assert (contentful_part1._value_is_machine(v) == "email-shaped value") is want, v
    print("  5. connector email-shape test is linear and length-capped (#1377)")


@_ran
def test_drupal_scope_sanity_source_and_base_path():
    ltok = _TOKENS["ling"]
    cases = (
        (
            "drupal",
            {"base_url": "https://cms.example", "oauth_scope": "translator"},
            [{"oauth_scope": "administrator"}, {"oauth_scope": "Translator"}, {"username": "root"}],
            [{"oauth_scope": "translator"}],
        ),
        (
            "sanity",
            {"project_id": "p1", "dataset": "production", "languages": "en, fr, de"},
            [
                {"languages": "fr, en, de"},
                {"source_locale": "fr"},
                {"languages": "de"},
                {"language_field": "lang"},
                {"i18n_model": "document"},
            ],
            [{"languages": "en, fr"}, {"languages": "en, fr, de, it"}, {"source_locale": "EN"}],
        ),
    )
    for kind, base, wide, narrow in cases:
        cid = _mk(kind, base)
        url = f"/api/connectors/{cid}/update"
        for change in wide:
            before = _cfg(cid)
            r = _api(ltok, url, {"config": change})
            assert r.status_code == 403 and "Only an admin" in r.text, (kind, change, r.text[:300])
            assert _cfg(cid) == before, (kind, change)
        for change in narrow:
            r = _api(ltok, url, {"config": change})
            assert r.status_code == 200, (kind, change, r.status_code, r.text[:300])
    # #1516: a same-origin base_url PATH edit clears the stored credential on base_url kinds
    from app.services.connectors.store_part2 import _credential_moved, _has_credential

    for kind, key, a, b in (
        ("wordpress", "base_url", "https://corp.example/de-blog", "https://corp.example/marketing"),
        ("strapi", "base_url", "https://cms.example/a", "https://cms.example/b"),
        ("jira", "base_url", "https://corp.example/jira", "https://corp.example/other"),
        ("gitlab", "base_url", "https://git.example/team-a", "https://git.example/team-b"),
    ):
        assert _credential_moved(kind, {key: a}, {key: b}), (kind, a, b)
        assert not _credential_moved(kind, {key: a}, {key: a + "/"}), (kind, a)
    cid = _mk(
        "wordpress",
        {"base_url": "https://corp.example/de-blog"},
        secret={"username": "ed", "app_password": _TOKEN},
    )
    r = _api(
        ltok,
        f"/api/connectors/{cid}/update",
        {"config": {"base_url": "https://corp.example/marketing"}},
    )
    assert r.status_code == 200, r.text[:300]
    assert not _has_credential(cstore.get(cid)), "the stored password followed a path edit"
    print(
        "  6. Drupal oauth_scope / username and the Sanity source (source_locale, language "
        "order, language field, i18n model) admin only; a base URL path edit clears the "
        "stored credential (#1432 #1433 #1516)"
    )


def _fake_resolve(host):
    import socket

    if host == "rfc.corp.example":
        return ["10.0.0.5"]
    raise socket.gaierror(-2, "Name or service not known")


@_ran
def test_run_doors_one_unreachable_text():
    from app.services import egress, jobs
    from app.services.connectors import base
    from app.services.connectors.store_part2 import TARGET_UNREACHABLE

    real_sleep = base._sleep
    base._sleep = lambda s: None
    egress.set_test_resolver(_fake_resolve)
    settings.set_many({"allow_mock_egress": "1"})  # reach the fetch with the offline engine
    settings.invalidate_cache()
    try:
        for host in ("rfc.corp.example", "nx.corp.example"):
            jid = cstore.create(
                "jira",
                f"jira5-{host}",
                {"base_url": f"https://{host}", "jql": "project = A"},
                {"email": "bot@x.test", "api_token": _TOKEN},
                actor="ling",
            ).id
            ok, msg, _ = cstore.jira_count(jid, jql="project = A", actor="ling")
            assert not ok and msg == TARGET_UNREACHABLE, (host, msg)
            ok, msg, _ = jobs.connector_run_recorded(
                jid, cstore.jira_translate, jql="project = A", target_locales=["de"], actor="ling"
            )
            assert not ok and msg == TARGET_UNREACHABLE, (host, msg)
            sid = cstore.create(
                "servicenow",
                f"sn5-{host}",
                {"base_url": f"https://{host}", "knowledge_base": "a" * 32},
                {"username": "bot", "password": _TOKEN},
                actor="ling",
            ).id
            ok, msg, _ = cstore.servicenow_translate(sid, target_locales=["de"], actor="ling")
            assert not ok and msg == TARGET_UNREACHABLE, (host, msg)
    finally:
        egress.set_test_resolver(None)
        base._sleep = real_sleep
        settings.set_many({"allow_mock_egress": "0"})
        settings.invalidate_cache()
    print("  7. Jira count / translate and the article flow say one unreachable text (#1435)")


@_ran
def test_webhook_backlog_never_refuses_or_poisons():
    from unittest.mock import patch

    from app.models import Job, JobStatus
    from app.services import jobs
    from app.services.connectors import webhooks
    from app.services.connectors.confluence import _confluence_page_ids
    from app.services.connectors.zendesk import _zendesk_changed_ids

    # #1437: malformed ids never reach a job
    assert _zendesk_changed_ids({"detail": {"id": "../x"}, "event": {"id": "12"}}) == ["12"]
    assert _confluence_page_ids({"page": {"id": "1 OR 1=1"}, "pages": [{"id": "77"}]}) == ["77"]
    # #1436: a full backlog turns one queued job into a whole-connection run (200, not 429)
    cap = webhooks.WEBHOOK_MAX_QUEUED_PER_CONNECTION
    cid = 991436

    def pl(ids):
        return {"connection_id": cid, "webhook_record_ids": ids, "webhook_article_ids": ids}

    with (
        patch.object(jobs, "ensure_workers", lambda: None),
        patch.object(jobs, "_enqueue", lambda *a, **k: None),
    ):
        made = [
            webhooks.submit_webhook_job(cid, pl([str(1000 * k + n) for n in range(100)]))
            for k in range(cap)
        ]
        try:
            webhooks.submit_webhook_job(cid, pl(["999999"]))
        except webhooks.WebhookBacklogFull:
            pass
        else:
            raise AssertionError("Jira's path (no sweep) must still see the full backlog")
        jid = webhooks.submit_webhook_job(cid, pl(["999999"]), sweep_on_full=True)
        assert jid in made, (jid, made)
        with Session(engine) as s:
            p = s.get(Job, jid).payload
        assert p.get("webhook_sweep") and not p["webhook_record_ids"], p
        # later overflow folds into the sweep, which already covers every id
        assert webhooks.submit_webhook_job(cid, pl(["999998"]), sweep_on_full=True) == jid
    with Session(engine) as s:
        for j in made:
            row = s.get(Job, j)
            row.status = JobStatus.FAILED
            s.add(row)
        s.commit()
    with open(os.path.join(_ROOT, "app", "web", "api_part2.py"), encoding="utf-8") as fh:
        assert 'sweep_on_full=kind != "jira"' in fh.read()
    print(
        "  8. webhook ids validated per kind; a full backlog becomes one whole-connection run "
        "instead of a 429 (#1436 #1437)"
    )


@_ran
def test_airtable_webhook_paths_pinned():
    from app.models import Connection
    from app.services.connectors import airtable_webhooks as aw
    from app.services.connectors import run_ctx

    cid = _mk(
        "airtable",
        {
            "base_id": "appA",
            "table": "T",
            "airtable_webhook": {"id": "achA", "base_id": "appA", "cursor": 1},
        },
        secret={"api_token": _TOKEN, "webhook_secret": "ORG-A-MAC"},
    )

    def shift_created(years):
        with Session(engine) as s:
            row = s.get(Connection, cid)
            row.created_at = row.created_at.replace(year=row.created_at.year + years)
            s.add(row)
            s.commit()

    def swap():
        """Org A's connection is deleted and org B's new one reuses the id."""
        shift_created(1)
        with Session(engine) as s:
            row = s.get(Connection, cid)
            row.config = {"base_id": "appB", "table": "T", "airtable_webhook": {"id": "achB"}}
            row.secret_enc = cstore.enc_secret({"api_token": "b", "webhook_secret": "ORG-B-MAC"})
            s.add(row)
            s.commit()

    def snap():
        with Session(engine) as s:
            row = s.get(Connection, cid)
            return dict(row.config or {}), cstore.dec_secret(row.secret_enc)

    class FakeAt:
        def list_webhooks(self, base):
            raise RuntimeError("offline")

        def refresh_webhook(self, base, wid):
            swap()
            return False, True, "", "gone"  # a 404: the old code cleared the webhook state

    orig = aw.build_fresh
    aw.build_fresh = lambda *a, **k: FakeAt()
    try:
        aw.refresh_webhooks(cid)
    finally:
        aw.build_fresh = orig
    cfg, sec = snap()
    assert sec.get("webhook_secret") == "ORG-B-MAC", sec
    assert cfg.get("airtable_webhook") == {"id": "achB"}, cfg
    # the private writers refuse the reused row while a run is pinned to org A's row
    shift_created(-1)
    a_row = cstore.get(cid)
    shift_created(1)
    with run_ctx.pinned(a_row):
        aw._advance_airtable_cursor(cid, 99)
        aw._add_pending_records(cid, ["recX"])
        aw._clear_airtable_webhook_state(cid)
    cfg, sec = snap()
    assert sec.get("webhook_secret") == "ORG-B-MAC", sec
    assert cfg == {"base_id": "appB", "table": "T", "airtable_webhook": {"id": "achB"}}, cfg
    print("  9. Airtable webhook keep-alive and writers never touch a reused connection id (#1425)")


@_ran
def test_mcp_dcr_refusal_is_not_an_oracle():
    from app.services.connectors import mcp_oauth

    orig_reg, orig_disc = mcp_oauth.register_client, mcp_oauth.discover
    mcp_oauth.register_client = lambda *a, **k: {"client_id": "vendor-app-1"}
    mcp_oauth.discover = lambda *a, **k: {
        "issuer": "https://as.example",
        "authorization_endpoint": "https://as.example/authorize",
        "token_endpoint": "https://as.example/token",
        "registration_endpoint": "https://as.example/register",
    }
    try:
        try:
            mcp_oauth.begin(
                mcp_url="https://mcp.example/mcp",
                redirect_uri="https://app.example/cb",
                state="s",
                client_name="x",
                shared_client_ids={"vendor-app-1"},
            )
        except mcp_oauth.ConnectorError as e:
            assert str(e) == "Dynamic client registration returned no usable client id.", e
        else:
            raise AssertionError("a shared client id from registration was accepted")
    finally:
        mcp_oauth.register_client, mcp_oauth.discover = orig_reg, orig_disc
    print("  10. MCP DCR shared-id refusal reads as any unusable registration (#1430)")


@_ran
def test_refresh_never_reverts_a_reconnect():
    import time

    from app.services.connectors import oauth
    from app.services.connectors import store_part2 as sp2

    cid = _mk(
        "jira",
        {"base_url": "https://acme.atlassian.net"},
        secret={
            "auth_mode": "oauth",
            "oauth": {
                "access_token": "OLD-AT",
                "refresh_token": "OLD-RT",
                "expires_at": int(time.time()) - 10,
                "cloudid": "OLD-SITE",
            },
        },
    )

    def refresh(kind, od, transport=None):
        # the admin's reconnect lands while this refresh is in flight
        sp2.set_oauth_secret(
            cid, {"access_token": "NEW-AT", "refresh_token": "NEW-RT", "cloudid": "ORG-SITE"}
        )
        return {**od, "access_token": "OLD-AT2", "expires_at": int(time.time()) + 3600}, None

    orig = oauth.refresh
    oauth.refresh = refresh
    try:
        got = sp2.ensure_fresh_token(cid)
    finally:
        oauth.refresh = orig
    stored = cstore.dec_secret(cstore.get(cid).secret_enc)["oauth"]
    assert stored["refresh_token"] == "NEW-RT" and stored["cloudid"] == "ORG-SITE", stored
    assert got["oauth"]["refresh_token"] == "NEW-RT", got
    print("  11. a token refresh in flight never overwrites a newer reconnect grant (#1431)")


@_ran
def test_dcr_shared_ids_scoped_per_org():
    from app.models import Connection, Organization
    from app.services.connectors import oauth

    with Session(engine) as s:
        other = Organization(name="Org-B-sec5")
        s.add(other)
        s.commit()
        s.refresh(other)
        other_id = other.id
    mine = cstore.create(
        "mcp_cms",
        "mcp-a",
        {"mcp_url": "https://mcp.example/mcp", "oauth_client_id": "org-a-app"},
        {},
        actor="admin",
    )
    theirs = cstore.create(
        "mcp_cms",
        "mcp-b",
        {"mcp_url": "https://mcp.example/mcp", "oauth_client_id": "org-b-app"},
        {},
        actor="admin",
    )
    with Session(engine) as s:
        row = s.get(Connection, theirs.id)
        row.org_id = other_id
        s.add(row)
        s.commit()
    a_ids = oauth._mcp_operator_client_ids(cstore.get(mine.id).org_id)
    assert "org-a-app" in a_ids and "org-b-app" not in a_ids, a_ids
    assert "org-a-app" not in oauth._mcp_operator_client_ids(other_id)
    print("  12. the DCR shared client-id set is the starting connection's org only")


@_ran
def test_api_update_refuses_undeclared_keys():
    ltok, atok = _TOKENS["ling"], _TOKENS["admin"]
    cid = _mk("contentful", {"space_id": "s", "content_types": "blogPost", "legacy": "x"})
    url = f"/api/connectors/{cid}/update"
    for change in ({"source_language": "de"}, {"whatever": "1"}, {"legacy": "y"}):
        r = _api(ltok, url, {"config": change})
        assert r.status_code == 403 and "Only an admin" in r.text, (change, r.text[:300])
        assert "whatever" not in _cfg(cid) and _cfg(cid)["legacy"] == "x", _cfg(cid)
    # a stored undeclared value posted back unchanged, and declared settings, stay open
    r = _api(ltok, url, {"config": {"legacy": "x", "content_types": "blogPost"}})
    assert r.status_code == 200, r.text[:300]
    r = _api(atok, url, {"config": {"whatever": "1"}})
    assert r.status_code == 200, r.text[:300]
    print("  13. /api/connectors/{cid}/update refuses undeclared config keys for non-admins")


def main():
    init_db()
    settings.set_many({"security_auth_required": "1"})
    settings.invalidate_cache()
    try:
        _TOKENS.update(
            ling=_key("ling-sec5@x.test", Role.LINGUIST),
            admin=_key("admin-sec5@x.test", Role.ADMIN),
        )
        test_narrow_check_parses_like_the_connector()
        test_git_source_alias_and_styles_admin_only()
        test_json_token_cap_whatever_the_type()
        test_mcp_oauth_total_deadline()
        test_email_shape_linear()
        test_drupal_scope_sanity_source_and_base_path()
        test_run_doors_one_unreachable_text()
        test_webhook_backlog_never_refuses_or_poisons()
        test_airtable_webhook_paths_pinned()
        test_mcp_dcr_refusal_is_not_an_oracle()
        test_refresh_never_reverts_a_reconnect()
        test_dcr_shared_ids_scoped_per_org()
        test_api_update_refuses_undeclared_keys()
    finally:
        settings.set_many({"security_auth_required": "0"})
        settings.invalidate_cache()
    defined = {n for n, v in globals().items() if n.startswith("test_") and callable(v)}
    assert defined == set(_RAN), sorted(defined ^ set(_RAN))
    print("SEC LOCOS5 CONNECTORS OK")


if __name__ == "__main__":
    main()
