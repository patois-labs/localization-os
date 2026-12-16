"""Offline security run 6 jobs regressions.

Documented in: docs/architecture/jobs-and-scheduler.md
"""

import asyncio
import inspect
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec6_jobs_")

import httpx
from sqlmodel import Session

from app.db import engine, init_db
from app.models import Connection, Customer, Job, JobStatus
from app.services import access, egress, jobs, mcp_as, spend
from app.services.connectors import base, mcp_oauth, mcp_wire, oauth, store, webhooks


def _row(kind="connector_translate", **kw):
    with Session(engine) as s:
        row = Job(kind=kind, **kw)
        s.add(row)
        s.commit()
        s.refresh(row)
        return row.id


def _conn(kind, **kw):
    with Session(engine) as s:
        row = Connection(kind=kind, name="fixture", **kw)
        s.add(row)
        s.commit()
        s.refresh(row)
        return row.id


def test_1550_callback_replay():
    conn = SimpleNamespace(kind="mcp_cms", config={}, id=1, org_id=None, customer_id=None)
    req = SimpleNamespace(session={}, query_params={})
    with (
        patch.object(oauth, "connection_scope", return_value={}),
        patch.object(oauth, "redirect_uri", return_value="https://app.example/callback"),
        patch.object(oauth, "mcp_client_metadata_url", return_value=""),
        patch.object(mcp_oauth, "begin", return_value=("https://as.example", {}, "verifier")),
    ):
        oauth.begin_authorize(req, "mcp_cms", 1, connection=conn)
    cookie = dict(req.session)

    def callback(_):
        return oauth.complete_authorize(
            SimpleNamespace(session=dict(cookie)), "code", cookie["conn_oauth_state"]
        )

    with patch.object(oauth, "_complete_mcp", return_value=((1, {}), None)) as exchange:
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(callback, range(8)))
        assert exchange.call_count == 1
        assert sum(r[0] is not None for r in results) == 1
    from app.web import connectors_common, deps

    assert inspect.iscoroutinefunction(connectors_common.connector_oauth_callback)
    # The real door must route the exchange through long-hold admission.
    req = SimpleNamespace(
        session=dict(cookie), query_params={"code": "x", "state": cookie["conn_oauth_state"]}
    )

    async def busy(*args, **kwargs):
        raise deps.WorkerBusy("busy")

    with (
        patch.object(connectors_common.security, "session_user", return_value=object()),
        patch.object(connectors_common.security, "can_tune_ai", return_value=True),
        patch.object(connectors_common.conn_store, "get", return_value=conn),
        patch.object(oauth, "connection_authorized", return_value=True),
        patch.object(deps, "offload_long", side_effect=busy),
        patch.object(deps, "busy_response", return_value="429"),
    ):
        assert asyncio.run(connectors_common.connector_oauth_callback(req)) == "429"


def test_1569_oauth_dns_outcomes():
    outcomes = []
    for answers in (["10.1.2.3"], []):
        with patch.object(egress, "_RESOLVER", return_value=answers):
            for what in ("MCP URL", "issuer", "token endpoint"):
                try:
                    mcp_oauth.check_url(
                        "https://candidate.example/x", base_scheme="https", what=what
                    )
                except base.ConnectorError as exc:
                    outcomes.append(store.target_safe(str(exc)))
                else:
                    raise AssertionError("unresolvable endpoint passed")
    assert len(set(outcomes)) == 1


def test_1570_client_id_ring_scope():
    with Session(engine) as s:
        x, y = Customer(name="ring X"), Customer(name="ring Y")
        s.add(x)
        s.add(y)
        s.commit()
        s.refresh(x)
        s.refresh(y)
        xid, yid = x.id, y.id
    default = access.normalized_org_id(None)
    _conn("mcp_cms", customer_id=xid, config={"oauth_client_id": "null-id"})
    _conn("mcp_cms", customer_id=xid, org_id=default, config={"oauth_client_id": "default-id"})
    _conn("mcp_cms", customer_id=yid, config={"oauth_client_id": "other-ring-id"})
    _conn("mcp_cms", config={"oauth_client_id": "global-ring-id"})
    for org in (None, default):
        ids = oauth._mcp_operator_client_ids(org, xid)
        assert {"null-id", "default-id", "global-ring-id"} <= ids
        assert "other-ring-id" not in ids
        # a global connection (only unbound staff start it) keeps the whole org's set
        assert {"null-id", "other-ring-id", "global-ring-id"} <= oauth._mcp_operator_client_ids(org)


def test_1571_client_id_org_stamps():
    default = access.normalized_org_id(None)
    _conn("mcp_cms", config={"oauth_client_id": "null-global"})
    _conn("mcp_cms", org_id=default, config={"oauth_client_id": "default-global"})
    for org in (None, default):
        assert {"null-global", "default-global"} <= oauth._mcp_operator_client_ids(org)


def test_1574_all_targeted_ids():
    from app.services.connectors.confluence import ConfluenceConnector
    from app.services.connectors.zendesk import ZendeskConnector

    ids = [str(i) for i in range(1, 62)]
    zd = ZendeskConnector({}, {})
    fetched = []

    def get(_c, url):
        aid = url.rsplit("/", 1)[1]
        fetched.append(aid)
        return httpx.Response(200, json={"article": {"id": aid}})

    with (
        patch.object(zd, "_get", side_effect=get),
        patch.object(zd, "_hc", side_effect=lambda p: p),
    ):
        assert len(zd.discover_articles(article_ids=ids)) == 61
    assert fetched == ids
    cf = ConfluenceConnector({}, {})
    fetched = []

    def page(_c, pid):
        fetched.append(pid)
        return {"id": pid, "title": "source", "space_id": ""}

    with patch.object(cf, "_fetch_page", side_effect=page):
        assert len(cf.discover_articles(article_ids=ids)) == 61
    assert fetched == ids
    # a retry of a run whose listing cap is above 100 still fetches every named id
    big = [str(i) for i in range(1, 131)]
    zd = ZendeskConnector({"max_articles": 150}, {})
    fetched = []
    with (
        patch.object(zd, "_get", side_effect=get),
        patch.object(zd, "_hc", side_effect=lambda p: p),
    ):
        assert len(zd.discover_articles(article_ids=big)) == 130
        try:
            zd.discover_articles(article_ids=[str(i) for i in range(1, 152)])
        except base.ConnectorError:
            pass
        else:
            raise AssertionError("an over-long id list was silently cut")


def test_1575_confluence_overflow_retained():
    cid = _conn("confluence")
    ids = [str(i) for i in range(1, 101)]
    jids = [
        _row(
            status=JobStatus.QUEUED,
            created_by="webhook",
            payload={"connection_id": cid, "webhook_record_ids": ids},
        )
        for _ in range(5)
    ]
    try:
        webhooks.submit_webhook_job(
            cid, {"connection_id": cid, "webhook_record_ids": ["101"]}, sweep_on_full=True
        )
    except webhooks.WebhookBacklogFull:
        pass
    else:
        raise AssertionError("incomplete sweep accepted")
    with Session(engine) as s:
        assert all(s.get(Job, jid).payload["webhook_record_ids"] == ids for jid in jids)


def test_1579_queued_target_errors():
    cid = _conn("gitlab")
    messages = []
    for raw in (
        "Blocked target: internal resolves to a non-public address.",
        "ConnectError: could not resolve internal for the pre-connect check",
    ):
        progress = []
        with patch.object(store, "translate_now", return_value=(False, raw, {})):
            try:
                jobs._run_connector_translate_core(
                    {"connection_id": cid}, lambda *args, progress=progress: progress.append(args)
                )
            except jobs.ConnectorRunError as exc:
                messages.append(str(exc))
                assert progress[-1][2] == str(exc)
            else:
                raise AssertionError("expected failure")
    assert len(set(messages)) == 1


def test_1581_jira_unknown_key_split():
    cid = _conn("jira")
    calls = []

    def translate(_cid, issue_keys, **kw):
        calls.append(issue_keys)
        if "ZZQ-999" in issue_keys:
            return False, "search failed (400)", {}
        return True, "translated", {"retain_keys": []}

    with patch.object(store, "jira_translate", side_effect=translate):
        result = jobs._run_connector_translate_core(
            {"connection_id": cid, "webhook_record_ids": ["ZZQ-999", "LOC-12"]}, lambda *_: None
        )
    assert ["LOC-12"] in calls and result["ok"]
    assert result["dropped_unknown_keys"] == 1


def test_1582_sync_restart_recovery():
    cid = _conn("zendesk")
    jid = _row(
        status=JobStatus.RUNNING,
        created_at=jobs._PROCESS_STARTED - timedelta(seconds=5),
        payload={"connection_id": cid, "sync_run": True},
    )
    other = _row(
        status=JobStatus.RUNNING,
        created_at=jobs._PROCESS_STARTED - timedelta(seconds=5),
        payload={},
    )
    from app.ports import jobqueue

    with (
        patch.object(jobqueue, "get", return_value=SimpleNamespace(recover=lambda _: 0)),
        patch.object(jobs, "_adopt_once_after_switch", return_value=0),
        patch.object(jobs.config, "ROLE", "all"),
    ):
        jobs.recover_interrupted(at_boot=True)
    with Session(engine) as s:
        assert s.get(Job, jid).status == JobStatus.FAILED
        assert s.get(Job, other).status == JobStatus.RUNNING
    with patch.object(jobs, "_enqueue"), patch.object(jobs, "ensure_workers"):
        new, created = jobs.submit_unique("connector_translate", {"connection_id": cid})
    assert created and new != jid
    # split roles: a web boot fails its own and dead peers' rows, never a live peer's
    from app.services import leader

    old = jobs._PROCESS_STARTED - timedelta(seconds=5)
    live = _row(
        status=JobStatus.RUNNING,
        created_at=old,
        payload={"connection_id": cid, "sync_run": True, "owner": "peer-live"},
    )
    dead = _row(
        status=JobStatus.RUNNING,
        created_at=old,
        payload={"connection_id": cid, "sync_run": True, "owner": "peer-dead"},
    )
    with (
        patch.object(jobs.config, "ROLE", "web"),
        patch.object(leader, "present", side_effect=lambda owner: owner == "peer-live"),
    ):
        assert jobs.fail_interrupted_sync_rows() == 1
    with Session(engine) as s:
        assert s.get(Job, live).status == JobStatus.RUNNING
        assert s.get(Job, dead).status == JobStatus.FAILED


def test_1583_claim_fold_race():
    for sweep in (False, True):
        jid = _row(status=JobStatus.QUEUED, payload={"webhook_record_ids": ["1"]})
        update = jobs._update
        seen = []

        def racing_update(job_id, sweep=sweep, jid=jid, update=update, **kw):
            if kw.get("status") == JobStatus.RUNNING:
                accepted = (
                    webhooks._to_sweep(job_id) if sweep else webhooks._coalesce_into(job_id, ["2"])
                )
                assert accepted == jid
            return update(job_id, **kw)

        with (
            patch.object(jobs, "_update", side_effect=racing_update),
            patch.dict(
                jobs.HANDLERS,
                {"connector_translate": lambda pl, _, seen=seen: seen.append(pl) or {}},
            ),
            patch.object(jobs, "_after_execute"),
        ):
            jobs._execute(jid)
        assert (
            seen[0].get("webhook_sweep") if sweep else seen[0]["webhook_record_ids"] == ["1", "2"]
        )


def test_1586_cimd_network_fairness():
    keys = {mcp_as._cimd_source_key(f"2001:db8:1:{i}::1") for i in range(1, 5)}
    assert len(keys) == 1
    assert mcp_as._cimd_source_key("2001:db8:2::1") not in keys
    assert mcp_as._cimd_source_key("192.0.2.1") == mcp_as._cimd_source_key("192.0.2.4")
    entered, release = threading.Event(), threading.Event()

    def resolve(host, _remaining):
        if host.startswith("stall"):
            entered.set()
            assert release.wait(3)
        return lambda _: ["8.8.8.8"]

    def response(req):
        return httpx.Response(
            200,
            json={
                "client_id": str(req.url),
                "client_name": "Fixture",
                "redirect_uris": ["https://client.example/cb"],
            },
        )

    def fetch(i):
        try:
            mcp_as._fetch_cimd(f"https://stall{i}.example/c.json", f"2001:db8:1:{i}::1")
            return "ok"
        except mcp_as.OAuthError as exc:
            return str(exc)

    with (
        patch.object(mcp_as, "_resolve_cimd_host", side_effect=resolve),
        patch.object(mcp_as, "_TEST_TRANSPORT", httpx.MockTransport(response)),
        ThreadPoolExecutor(max_workers=4) as pool,
    ):
        first = pool.submit(fetch, 1)
        try:
            assert entered.wait(1)
            others = list(pool.map(fetch, (2, 3, 4)))
            assert all("Too many" in x for x in others)
            assert mcp_as._fetch_cimd("https://honest.example/c.json", "2001:db8:2::1")
        finally:
            release.set()
        assert first.result() == "ok"


def test_1630_confluence_bad_page_isolated():
    from app.services.connectors.confluence import ConfluenceConnector

    cf = ConfluenceConnector({}, {})

    def response(_c, path, _params):
        if path.endswith("99999999999999999999"):
            return httpx.Response(400, text="invalid page id")
        return httpx.Response(200, json={"id": "12", "title": "Source", "status": "current"})

    with patch.object(cf, "_get2", side_effect=response):
        rows = cf.discover_articles(article_ids=["99999999999999999999", "12"])
    assert [r["id"] for r in rows] == ["12"]


def test_1531_decoded_json_caps():
    text = "[" + ",".join("{}" for _ in range(60)) + "]"
    cases = [
        (text.encode("utf-32"), "text/plain"),
        (b"\x00\x00\xfe\xff" + text.encode("utf-32-be"), "text/plain"),
        (("data: " + text + "\n\n").encode("cp037"), "text/event-stream; charset=cp037"),
    ]
    cases.append((("data: " + text + "\n\n").encode(), "text/event-stream"))
    with patch.object(base, "RESPONSE_MAX_JSON_TOKENS", 100):
        small = "[" + ",".join("{}" for _ in range(10)) + "]"
        for body, ctype in (
            (small.encode("utf-32"), "text/plain"),
            (("data: " + small + "\n\n").encode("cp037"), "text/event-stream; charset=cp037"),
            (bytes(range(256)) * 4, "application/octet-stream"),
        ):
            base._read_response(
                httpx.Response(200, content=body, headers={"content-type": ctype}), lambda: 30
            )
        for body, ctype in cases:
            try:
                base._read_response(
                    httpx.Response(200, content=body, headers={"content-type": ctype}), lambda: 30
                )
            except base.ResponseTooLarge:
                pass
            else:
                raise AssertionError(ctype)
        try:
            mcp_wire.result_data({"content": [{"type": "text", "text": text}]})
        except base.ResponseTooLarge:
            pass
        else:
            raise AssertionError("nested tool text accepted")


def test_1580_failed_tokens():
    for exc in (
        RuntimeError("abort"),
        jobs.ConnectorRunError("abort"),
        jobs.TransientJobError("abort"),
    ):
        with Session(engine) as s:
            row = Job(kind="connector_translate", status=JobStatus.RUNNING, payload={})
            s.add(row)
            s.commit()
            s.refresh(row)
            jid = row.id
        sink = spend.CostSink()
        sink.add(0.01, {"input_tokens": 400, "output_tokens": 100})
        with patch.dict(
            jobs.HANDLERS, {"connector_translate": lambda *_, exc=exc: (_ for _ in ()).throw(exc)}
        ):
            jobs._run_handler(jid, "connector_translate", {}, lambda *_: None, sink)
        with Session(engine) as s:
            row = s.get(Job, jid)
            assert row.result and row.result["tokens_in"] + row.result["tokens_out"] == 500


def test_1580_other_kinds_keep_result():
    keep = {"tokens_in": 7, "tokens_out": 3}
    jid = _row(kind="translate_document", status=JobStatus.RUNNING, payload={}, result=keep)

    def boom(*_):
        raise RuntimeError("abort")

    with patch.dict(jobs.HANDLERS, {"translate_document": boom}):
        jobs._run_handler(jid, "translate_document", {}, lambda *_: None, spend.CostSink())
    with Session(engine) as s:
        assert s.get(Job, jid).result == keep


def test_1580_retry_tokens_accumulate():
    jid = _row(status=JobStatus.RUNNING, payload={})

    def fail(*_):
        raise jobs.TransientJobError("retry")

    with (
        patch.dict(jobs.HANDLERS, {"connector_translate": fail}),
        patch.object(jobs._worker_ctx, "deferrable", True, create=True),
    ):
        for attempt in range(jobs.RETRY_MAX + 1):
            jobs._update(jid, status=JobStatus.RUNNING)
            sink = spend.CostSink()
            sink.add(0.01, {"input_tokens": 400, "output_tokens": 100})
            jobs._run_handler(jid, "connector_translate", {}, lambda *_: None, sink)
            with Session(engine) as s:
                row = s.get(Job, jid)
                assert row.result["tokens_in"] + row.result["tokens_out"] == 500 * (attempt + 1)
        assert row.status == JobStatus.FAILED


def main():
    init_db()
    ran = set()
    failures = []
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("PASS", name)
            except Exception as exc:
                failures.append(name)
                print("FAIL", name, ascii(str(exc)))
            ran.add(name)
    assert ran == {n for n, f in globals().items() if n.startswith("test_") and callable(f)}
    assert not failures, failures
    print("SEC LOCOS6 JOBS OK")


if __name__ == "__main__":
    main()
