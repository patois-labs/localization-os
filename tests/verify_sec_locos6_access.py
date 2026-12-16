"""Offline regressions for security run 6 access findings."""

import asyncio
import inspect
import os
import sys
import time
import traceback
from contextlib import ExitStack, nullcontext, suppress
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos6_access_")

from sqlmodel import Session, select

from app.db import engine, init_db
from app.models import Connection, Customer, Job, Organization, Project, ProjectMember, Role, User
from app.services import access, apikeys, security, settings
from app.services import project_automation as pa
from app.services.connectors import store, store_common


def put(row):
    with Session(engine) as s:
        s.add(row)
        s.commit()
        s.refresh(row)
        s.expunge(row)
        return row


def credentialed(kind, cfg=None):
    return put(
        Connection(
            kind=kind,
            name=kind,
            config=cfg or {},
            secret_enc=store.enc_secret({"api_token": "offline-fixture"}),
        )
    )


def test_1532_drupal_prefix():
    c = credentialed("drupal", {"api_prefix": "jsonapi"})
    assert store_common.scope_admin_error(
        "drupal", c, {"api_prefix": "other/jsonapi"}, caller_is_admin=False
    )
    assert config_api_response(c, {"api_prefix": "other/jsonapi"}).status_code == 403
    response = web_update(c, {"api_prefix": "other/jsonapi"}, {})
    assert "ok=0" in response.headers["location"]
    assert store.get(c.id).config["api_prefix"] == "jsonapi"


def test_1533_zendesk_identity():
    c = credentialed("zendesk", {"subdomain": "example"})
    with Session(engine) as s:
        row = s.get(Connection, c.id)
        row.secret_enc = store.enc_secret({"email": "agent@example.test", "api_token": "fixture"})
        s.add(row)
        s.commit()
    with suppress(store.ConnectorError):
        store.update(c.id, c.name, {}, {"email": "admin@example.test", "api_token": ""})
    saved = store.dec_secret(store.get(c.id).secret_enc)
    assert saved.get("email") == "agent@example.test" or not saved.get("api_token"), saved
    response = web_update(c, {}, {"email": "admin@example.test", "api_token": ""})
    assert "ok=0" in response.headers["location"] and "Zendesk" in response.headers["location"]
    assert store.dec_secret(store.get(c.id).secret_enc)["email"] == "agent@example.test"
    store.update(c.id, c.name, {}, {"email": "admin@example.test", "api_token": "replacement"})
    assert store.dec_secret(store.get(c.id).secret_enc)["email"] == "admin@example.test"


def test_1540_category_override():
    for kind, key in (("zendesk", "section_id"), ("freshdesk", "folder_id")):
        assert pa._scope_refusal(kind, {key: "999"}, False, {"category_id": "100"})


def test_1541_list_exclusions():
    for kind in ("strapi", "contentful", "shopify", "hubspot", "drupal", "sanity", "sitecore"):
        cfg = {"exclude_fields": "internal_notes,sku"}
        c = credentialed(kind, cfg)
        new = {"exclude_fields": ["internal_notes", "sku"]}
        assert store_common.scope_admin_error(kind, c, new, caller_is_admin=False), kind
        assert pa._scope_refusal(kind, new, False, cfg), kind
        assert config_api_response(c, new).status_code == 403, kind


def test_1565_member_ring():
    a, b = put(Customer(name="A")), put(Customer(name="B"))
    p = put(Project(name="A", customer_id=a.id))
    u = put(User(email="other@example.test", role=Role.TRANSLATOR, customer_id=b.id))
    with Session(engine) as s:
        ok, msg = access.add_member(s, p.id, u.email)
        assert not ok and msg == f"No account with email {u.email}."
        assert not s.exec(select(ProjectMember).where(ProjectMember.project_id == p.id)).all()
    inactive = put(User(email="inactive@example.test", customer_id=a.id, active=False))
    own = put(User(email="own@example.test", customer_id=a.id))
    staff = put(User(email="staff@example.test"))
    with Session(engine) as s:
        assert access.add_member(s, p.id, inactive.email) == (
            False,
            f"No account with email {inactive.email}.",
        )
        assert access.add_member(s, p.id, own.email)[0]
        assert access.add_member(s, p.id, staff.email)[0]


def test_1568_comment_switch():
    assert store_common.scope_admin_error(
        "jira", credentialed("jira"), {"translate_comments": "1"}, caller_is_admin=False
    )


def test_1578_old_creator():
    from app.models import DataExportRun
    from app.services import data_export, job_history, jobs
    from app.web import jobs_ui

    now = datetime.utcnow()
    u = put(User(email="reused@example.test", role=Role.TRANSLATOR, created_at=now))
    j = put(
        Job(
            kind="api_task",
            created_by=u.email,
            created_at=now - timedelta(days=1),
            error="old private error",
            result={"private": "old response"},
        )
    )
    with Session(engine) as s:
        assert not job_history._api_task_listed(s, u, j)
        with patch.object(access, "can_see_all", return_value=False):
            rows, _ = job_history.unified_history(s, u, type="job")
            assert j.id not in [r.id for r in rows]
        u.role = Role.MANAGER
        with patch.object(security, "auth_required", return_value=True):
            rows, _ = job_history.unified_history(s, u, type="job")
            old = next(r for r in rows if r.id == j.id)
            assert old.result == {} and old.error != j.error
    request, _ = request_for(u)
    with (
        patch.object(security, "auth_required", return_value=True),
        patch.object(security, "session_user", return_value=u),
    ):
        out = jobs_ui._api_task_status(request, j, jobs.status_dict_for(j, u))
        assert "private" not in out["result"] and out["error"] != j.error
    export = DataExportRun(actor=u.email, scope_kind="self", started_at=j.created_at)
    scope = SimpleNamespace(scope_kind="self", scope_ref=None, clamp=None)
    with (
        patch.object(data_export, "_resolve_scope", return_value=scope),
        patch.object(data_export, "artifact_exceeds_role", return_value=False),
        patch.object(data_export, "_org_val", return_value=None),
    ):
        assert not data_export.user_owns_run(u, export)


def test_1530_move_revokes_scim():
    from fastapi.testclient import TestClient

    from app.main import app
    from app.services import scim

    a, b = put(Organization(name="move-A")), put(Organization(name="move-B"))
    u = put(User(email="move-admin@example.test", role=Role.ADMIN, org_id=a.id))
    put(User(email="stay-admin@example.test", role=Role.ADMIN, org_id=a.id))
    target = put(User(email="target@example.test", role=Role.TRANSLATOR, org_id=b.id))
    _, token = apikeys.create_key(u.id, scopes="scim")
    _, normal = apikeys.create_key(u.id, scopes="api")
    settings.set_many(
        {"security_auth_required": "1", "multi_org_enabled": "1", "scim_enabled": "1"}
    )
    try:
        assert scim.resolve_identity(token)["org_id"] == a.id
        with Session(engine) as s:
            access.move_user_to_org(s, u.id, b.id)
        client = TestClient(app)
        headers = {"Authorization": "Bearer " + token}
        for method, path, body in (
            ("GET", "/scim/v2/Users", None),
            ("DELETE", f"/scim/v2/Users/{target.id}", None),
            ("POST", "/scim/v2/Users", {"userName": "planted@example.test"}),
        ):
            r = client.request(method, path, headers=headers, json=body)
            assert r.status_code == 401, r.text
        with Session(engine) as s:
            assert s.get(User, target.id).active
            assert not s.exec(select(User).where(User.email == "planted@example.test")).first()
        assert apikeys.verify_key(normal) is not None
    finally:
        settings.set_many(
            {"security_auth_required": "0", "multi_org_enabled": "0", "scim_enabled": "0"}
        )


def test_1566_move_preserves_orphan():
    from app.services import jobs

    now = datetime.utcnow()
    a, b, c = [put(Organization(name="orphan-" + n)) for n in "ABC"]
    conn = put(Connection(name="old content", kind="jira", org_id=a.id))
    u = put(User(email="orphan@example.test", role=Role.LINGUIST, org_id=b.id, created_at=now))
    old = put(
        Job(
            kind="connector_translate",
            created_by=u.email,
            created_at=now - timedelta(days=2),
            payload={"connection_id": conn.id},
        )
    )
    recent = put(
        Job(kind="connector_translate", created_by=u.email, created_at=now + timedelta(seconds=1))
    )
    with Session(engine) as s:
        access.move_user_to_org(s, u.id, c.id)
        assert s.get(Job, old.id).org_id is None
        assert s.get(Job, recent.id).org_id == b.id
        assert jobs.job_org_id(s.get(Job, old.id)) == a.id


def test_1597_federated_reactivation():
    from app.services import ldap_auth, scim

    for provider in ("ldap", "oidc", "saml"):
        u = put(
            User(
                email=f"disabled-{provider}@example.test",
                role=Role.ADMIN,
                auth_source=provider,
                active=False,
            )
        )
        for fields in ({"active": True}, {"external_id": "new-directory-link"}):
            try:
                scim._apply_user_fields(u.id, None, "fixture", **fields)
            except scim.ScimError as e:
                assert e.status == 409
            else:
                raise AssertionError(f"Revived or adopted {provider} account")
        with Session(engine) as s:
            assert not s.get(User, u.id).active
        if provider == "ldap":
            assert ldap_auth.get_or_create_ldap_user(u.email, "Disabled") == (
                None,
                "This account has been disabled.",
            )
    u = put(User(email="precreated@example.test", active=False, auth_source="local"))
    scim._apply_user_fields(u.id, None, "fixture", active=True)
    with Session(engine) as s:
        assert s.get(User, u.id).active


def test_1572_rediscover_sanitizes():
    from app.services.connectors.salesforce_common import salesforce_rediscover_fields
    from app.services.connectors.store_common_leaf import TARGET_UNREACHABLE

    c = credentialed("salesforce")
    for msg in (
        "Blocked target: internal.test resolves to a non-public address.",
        "could not resolve internal.test for the pre-connect check: name unknown",
    ):
        with patch.object(store, "build_fresh", side_effect=RuntimeError(msg)):
            ok, shown, _ = salesforce_rediscover_fields(c.id)
        assert not ok and shown == TARGET_UNREACHABLE, shown


def test_1568_restricted_comments_skipped():
    from app.services.connectors.jira import JiraConnector

    comments = [
        {"id": "public", "body": {"type": "doc"}},
        {"id": "role", "visibility": {"type": "role", "value": "Administrators"}},
        {"id": "group", "visibility": {"type": "group", "value": "secret"}},
        {
            "id": "internal",
            "properties": [{"key": "sd.public.comment", "value": {"internal": True}}],
        },
        {"id": "internal-flag", "jsdPublic": False},
    ]
    connector = JiraConnector({}, {})
    response = SimpleNamespace(status_code=200, json=lambda: {"comments": comments})
    with (
        patch.object(connector, "_client", return_value=nullcontext(None)),
        patch.object(connector, "_self_account_id", return_value="bot"),
        patch.object(connector, "_get", return_value=response),
    ):
        assert [c["id"] for c in connector.fetch_comments("TEST-1")] == ["public"]


def test_1540_listings_intersect():
    from app.services.connectors.freshdesk import FreshdeskConnector
    from app.services.connectors.zendesk import ZendeskConnector

    for cls, child in ((ZendeskConnector, "section_id"), (FreshdeskConnector, "folder_id")):
        c = cls({"category_id": "100", child: "999"}, {})
        outside = {"id": 1, child: 999, "category_id": 555}
        with ExitStack() as stack:
            stack.enter_context(patch.object(c, "_client", return_value=nullcontext(None)))
            stack.enter_context(patch.object(c, "_paginate", return_value=[outside]))
            if cls is FreshdeskConnector:
                stack.enter_context(patch.object(c, "_fetch_article", return_value=outside))
            else:
                # Zendesk articles carry no category_id: the section object is asked.
                section = {"section": {"id": 999, "category_id": 555}}
                stack.enter_context(
                    patch.object(
                        c,
                        "_get",
                        return_value=SimpleNamespace(status_code=200, json=lambda s=section: s),
                    )
                )
            assert c.discover_articles() == []

    # The real Zendesk article shape (section_id only) still lists under a category alone,
    # and a section that belongs to the category still lists.
    article = {"id": 2, "section_id": 7, "label_names": []}
    for cfg, section in (
        ({"category_id": "100"}, None),
        ({"category_id": "100", "section_id": "7"}, {"section": {"id": 7, "category_id": 100}}),
    ):
        c = ZendeskConnector(cfg, {})
        with ExitStack() as stack:
            stack.enter_context(patch.object(c, "_client", return_value=nullcontext(None)))
            stack.enter_context(patch.object(c, "_paginate", return_value=[article]))
            stack.enter_context(patch.object(c, "_charge_record", side_effect=lambda a: a))
            stack.enter_context(
                patch.object(
                    c,
                    "_get",
                    return_value=SimpleNamespace(status_code=200, json=lambda s=section: s),
                )
            )
            assert [a["id"] for a in c.discover_articles()] == [2], cfg


def request_for(user):
    from starlette.requests import Request

    ident = {"kind": "user", "user": user, "actor": user.email, "org_id": user.org_id}
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/",
            "headers": [],
            "state": {"resolved_api_identity": ident},
        }
    )
    request.form = AsyncMock(return_value={})
    return request, ident


def config_api_response(conn, cfg):
    from app.web import api, deps

    req, ident = request_for(User(id=65432, email="edit@example.test", role=Role.LINGUIST))
    fn = api.api_connector_update
    with (
        patch.dict(fn.__globals__, {"_conn_cid_gate": lambda *a, **k: (ident, None)}),
        patch.object(deps, "request_json", AsyncMock(return_value={"config": cfg})),
        patch.object(security, "auth_required", return_value=True),
    ):
        return asyncio.run(fn(cid=conn.id, request=req))


def web_update(conn, cfg, secret):
    from app.web import connectors

    user = User(id=65432, email="edit@example.test", role=Role.LINGUIST)
    req, _ = request_for(user)
    fn = connectors.connection_update
    gates = {
        "_ai_block": lambda *a: (user, None),
        "_conn_or_404": lambda *a: (conn, None),
        "_conn_write_block": lambda *a: None,
        "_form_to_cfg_secret": lambda *a: (cfg, secret),
        "_actor_email": lambda *a: user.email,
        "_my_customer_id": lambda *a: None,
    }
    with (
        patch.dict(fn.__globals__, gates),
        patch.object(security, "auth_required", return_value=True),
    ):
        return asyncio.run(fn(cid=conn.id, request=req))


def long_routes(cases):
    import anyio

    from app.web import deps, streaming

    user = User(id=87654, email="long@example.test", role=Role.LINGUIST)
    conn = credentialed("jira")

    async def run(fn, worker, result):
        req, ident = request_for(user)
        gates = {
            "_conn_gate": lambda *a, **k: (ident, None),
            "_conn_cid_gate": lambda *a, **k: (ident, None),
            "_ai_block": lambda *a, **k: (user, None),
            "_conn_or_404": lambda *a, **k: (conn, None),
            "_conn_write_block": lambda *a, **k: None,
            "_actor_email": lambda *a: user.email,
            "_form_to_cfg_secret": lambda *a: ({}, {"api_token": "fixture"}),
            "_r3_gate": lambda *a: (ident, None, None),
            "_connection_in_org": lambda *a: conn,
            "_json": AsyncMock(return_value={"secret": {"api_token": "fixture"}}),
        }

        def remote(*a, **k):
            time.sleep(0.15)
            return result

        async def call():
            if inspect.iscoroutinefunction(fn):
                return await fn(cid=conn.id, request=req)
            return await anyio.to_thread.run_sync(lambda: fn(cid=conn.id, request=req))

        with (
            patch.dict(fn.__globals__, gates),
            patch.object(store, worker, side_effect=remote),
            patch.object(streaming, "LONG_PER_PRINCIPAL", 2),
        ):
            tasks = [asyncio.create_task(call()) for _ in range(5)]
            await asyncio.sleep(0.04)
            # A short sync route and the parse pool retain capacity during remote work.
            assert await asyncio.wait_for(anyio.to_thread.run_sync(lambda: 7), 0.5) == 7
            assert await deps.offload_parse(lambda: 9) == 9
            statuses = [r.status_code for r in await asyncio.gather(*tasks)]
            assert statuses.count(429) == 3, (fn.__name__, statuses)

    for case in cases:
        asyncio.run(run(*case))


def test_1547_long_remote_doors():
    from app.web import api, api_part3, connectors

    long_routes(
        [
            (api_part3.api_pull, "pull_connection", (True, "ok", 1)),
            (api_part3.api_push, "push_connection", (True, "ok", 1)),
            (api.api_connector_test, "test_connection", (True, "ok")),
            (api.api_connector_browse, "containers", []),
            (connectors.connection_browse_containers, "containers", []),
        ]
    )


def test_1549_long_rotation():
    from app.web import api_cli_misc_6, connectors

    long_routes(
        [
            (connectors.connection_rotate, "rotate_secret", (True, "ok")),
            (api_cli_misc_6.api_connector_secret_set, "rotate_secret", (True, "ok")),
        ]
    )


def test_1606_blank_source_webhooks():
    from app.web import api, deps

    u = User(id=54321, email="airtable@example.test", role=Role.LINGUIST)
    c = credentialed("airtable", {"base_id": "appFake", "table": "tblFake"})
    req, ident = request_for(u)

    async def check(fn):
        with (
            patch.dict(fn.__globals__, {"_conn_gate": lambda *a, **k: (ident, None)}),
            patch.object(deps, "request_json", AsyncMock(return_value={"source_field": "secret"})),
            patch.object(deps, "offload_long", AsyncMock(return_value=(True, "ok", {}))) as remote,
            patch.object(security, "auth_required", return_value=True),
        ):
            response = await fn(cid=c.id, request=req)
            assert response.status_code == 403
            remote.assert_not_called()

    for fn in (api.api_airtable_webhook, api.api_airtable_webhook_register):
        asyncio.run(check(fn))


def test_1610_admin_unlock():
    from app.services import login_throttle
    from app.web import api_cli_users

    u = put(User(email="locked-admin@example.test", role=Role.ADMIN))
    target = put(User(email="locked-member@example.test", role=Role.TRANSLATOR))
    req, ident = request_for(u)
    fn = api_cli_users.api_user_unlock
    with (
        patch.dict(
            fn.__globals__,
            {"_gate_admin": lambda *a: (ident, None, None), "_admin_block": lambda *a: None},
        ),
        patch.object(login_throttle, "unlock", return_value={"ok": True}) as unlock,
    ):
        settings.set_many({"remote_admin_enabled": "0"})
        assert fn(req, u.id).status_code == 404
        unlock.assert_not_called()
        assert fn(req, target.id).status_code == 200
        settings.set_many({"remote_admin_enabled": "1"})
        assert fn(req, u.id).status_code == 200
        settings.set_many({"remote_admin_enabled": "0"})


def test_1596_background_department():
    from app.models import JobStatus
    from app.services import budgets, jobs, scheduler

    u = put(User(email="scheduled@example.test", role=Role.LINGUIST, department="capped"))
    creator = put(User(email="creator@example.test", role=Role.LINGUIST, department="webhook"))
    c = put(Connection(kind="jira", name="scheduled", created_by=creator.email))
    scheduler.set_schedule(c.id, 15, actor=u.email)
    with patch.object(jobs, "ensure_workers"), patch.object(jobs, "_enqueue"):
        one = jobs.submit(
            "connector_translate", {"connection_id": c.id, "actor": "webhook"}, actor="webhook"
        )
        # Unique submission with a distinct dedupe key exercises the scheduler/ping-pull path.
        two, _ = jobs.submit_unique(
            "connector_translate",
            {"connection_id": c.id, "actor": "scheduler", "scheduled": True},
            actor="scheduler",
            dedupe_key="scheduled",
        )
    with Session(engine) as s:
        for jid, owner in ((one, creator), (two, u)):
            j = s.get(Job, jid)
            assert j.created_by == owner.email and j.payload["actor"] == owner.email
            assert j.payload["department"] == owner.department
            j.status = JobStatus.COMPLETED
            j.result = {"tokens_in": 10, "tokens_out": 5}
            s.add(j)
        s.commit()
        assert budgets.spend_this_month(s, "capped") == 15
        assert budgets.spend_this_month(s, "webhook") == 15
        budgets.upsert_budget(s, "capped", 10)
    token = jobs._CONNECTOR_ACTOR.set(u.email)
    try:
        assert jobs.connector_dept_refusal()
    finally:
        jobs._CONNECTOR_ACTOR.reset(token)
    # Attribution must not bypass the existing webhook backlog limit (#1165/#1278).
    from app.services.connectors import webhooks

    with patch.object(jobs, "ensure_workers"), patch.object(jobs, "_enqueue"):
        for i in range(webhooks.WEBHOOK_MAX_QUEUED_PER_CONNECTION + 2):
            webhooks.submit_webhook_job(
                c.id, {"connection_id": c.id, "actor": "webhook", "webhook_record_ids": [str(i)]}
            )
    with Session(engine) as s:
        queued = s.exec(select(Job).where(Job.status == JobStatus.QUEUED)).all()
        assert len([j for j in queued if (j.payload or {}).get("connection_id") == c.id]) == 5
    # Attributing to a real user must not move a connection's jobs into another org.
    foreign = put(Organization(name="moved-schedule-owner"))
    with Session(engine) as s:
        moved = s.get(User, u.id)
        moved.org_id = foreign.id
        s.add(moved)
        s.commit()
    # The run is not refused (a raise would abort the scheduler tick): it stays the
    # pseudo-actor's, whose org resolves from the connection.
    with (
        patch.object(access, "multi_org_active", return_value=True),
        patch.object(jobs, "ensure_workers"),
        patch.object(jobs, "_enqueue"),
    ):
        jid = jobs.submit("connector_translate", {"connection_id": c.id}, actor="scheduler")
    with Session(engine) as s:
        j = s.get(Job, jid)
        assert j.created_by == "scheduler" and j.org_id != foreign.id, j


def main():
    init_db()
    ran, failed = set(), []
    tests = {n: f for n, f in globals().items() if n.startswith("test_") and callable(f)}
    for name, fn in tests.items():
        ran.add(name)
        try:
            fn()
            print("PASS", name)
        except Exception:
            failed.append(name)
            traceback.print_exc()
    assert ran == set(tests), "Every module-level test must run"
    assert not failed, failed
    print("verify_sec_locos6_access OK")


if __name__ == "__main__":
    main()
