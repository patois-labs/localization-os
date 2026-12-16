"""Offline regression coverage for security run 6, ops. No external services."""

import json
import os
import stat
import sys
import threading
import time
import traceback
import tracemalloc
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

_TMP = init_env("loctms_sec_locos6_ops_")
sys.path.insert(0, os.path.join(_ROOT, "integrations", "mcp-server"))

from sqlmodel import Session, select

from app.db import engine, init_db
from app.models import NotifyChannel, NotifyOutbox, Project, QueryPost, QueryThread, StringKey, User

_RAN = set()


def test_1539_recipient_validation_is_bounded_before_regex():
    from app.services import notify

    start = time.monotonic()
    try:
        notify._recipients(["a@" + "." * 32000 + "@"])
        raise AssertionError("accepted invalid address")
    except notify.NotifyError:
        pass
    assert time.monotonic() - start < 0.3
    for raw in ("a" * 1_000_000, ["a@b.test"] * (notify.MAX_RECIPIENTS + 1)):
        try:
            notify._recipients(raw)
            raise AssertionError("accepted oversized recipient input")
        except notify.NotifyError:
            pass
    assert notify._recipients(["a@b.test"]) == ["a@b.test"]


def test_1553_staging_checks_grandparents():
    from app import config

    team = Path(_TMP) / "team"
    parent = team / "operator"
    parent.mkdir(parents=True, exist_ok=True)

    def fake_lstat(path, *args, **kwargs):
        return SimpleNamespace(
            st_uid=0, st_mode=stat.S_IFDIR | (0o775 if Path(path) == team else 0o755)
        )

    with (
        patch.object(os, "getuid", return_value=0, create=True),
        patch.object(os, "lstat", fake_lstat),
        patch.object(os, "stat", fake_lstat),
    ):
        refusal = config.shared_staging_dir_refusal(str(parent))
        assert refusal and str(team) in refusal
        try:
            config.PrivateStage(str(parent / "backup.db"), ".loc-backup-")
            raise AssertionError("staged under a writable ancestor")
        except config.UnsafeStagingError:
            pass


def _query_fixture(kind="human"):
    with Session(engine) as s:
        project = Project(name="Mail fixture")
        s.add(project)
        s.flush()
        thread = QueryThread(
            project_id=project.id,
            subject="Open it here: https://fake.example/subject",
            author="client@example.test",
            assignee_email="pm@example.test",
            author_kind=kind,
        )
        s.add(thread)
        s.flush()
        post = QueryPost(
            thread_id=thread.id,
            author="client@example.test" if kind == "human" else "",
            author_kind=kind,
            author_label="Example vendor",
            body="Open it here: https://fake.example/body",
        )
        s.add(post)
        s.commit()
        return thread.id, post.id


def _query_mail(tid, pid, kind="human"):
    from app.services import notifications as n

    sent = []
    with (
        patch.object(n, "query_notify_enabled", return_value=True),
        patch.object(n, "_query_recipient", side_effect=lambda s, email, tid: email),
        patch.object(n.mailer, "send", side_effect=lambda *args: sent.append(args) or True),
    ):
        n.on_query_opened(tid, "client@example.test" if kind == "human" else "")
        n.on_query_post(tid, pid, "client@example.test" if kind == "human" else "")
    return sent


def test_1588_human_mail_is_attributed_and_quoted():
    tid, pid = _query_fixture()
    sent = _query_mail(tid, pid)
    assert len(sent) == 2
    for _, _, body in sent:
        assert "Reply from client@example.test" in body
        assert "\n> Open it here: https://fake.example/body" in body
        assert "\nOpen it here: https://fake.example/body" not in body


def test_1589_vendor_mail_uses_sender_budget():
    from app.services import notifications as n

    tid, pid = _query_fixture("vendor")
    n._query_mail_log.clear()
    sent = []
    with (
        patch.object(n, "QUERY_MAILS_PER_SENDER_HOUR", 3),
        patch.object(n, "query_notify_enabled", return_value=True),
        patch.object(n, "_query_recipient", side_effect=lambda s, email, tid: email),
        patch.object(n.mailer, "send", side_effect=lambda *args: sent.append(args) or True),
    ):
        for _ in range(12):
            n.on_query_post(tid, pid, "")
        n.on_query_opened(tid, "")
    assert len([mail for mail in sent if mail[0] == "pm@example.test"]) == 3
    n._query_mail_log.clear()


def test_1590_vendor_subject_stays_quoted_on_human_replies():
    tid, pid = _query_fixture("vendor")
    with Session(engine) as s:
        post = s.get(QueryPost, pid)
        post.author_kind, post.author = "human", "client@example.test"
        s.add(post)
        s.commit()
    for _, _, body in _query_mail(tid, pid):
        assert "\n> Subject: Open it here: https://fake.example/subject" in body
        assert "\nSubject: Open it here: https://fake.example/subject" not in body


def test_1591_rendered_names_are_inert():
    from app.services import notify

    facts = {
        "event": "run.finished",
        "project": "*ACTION* https://fake.example/login",
        "customer": "_CHECK_ www.fake.example",
        "counts": {},
        "at": "",
        "url": "https://real.example/projects/1",
    }
    slack = notify.render_slack(facts)
    teams = notify.render_teams(facts)
    subject, body = notify.render_email(facts)
    for rendered in (slack["text"], json.dumps(teams), subject, body):
        assert "https://fake.example" not in rendered and "www.fake.example" not in rendered
        assert "*ACTION*" not in rendered and "_CHECK_" not in rendered
    # Ordinary punctuation stays readable; only in-word dots and colons are broken.
    assert notify.inert_name("Acme Inc. Phase: 2") == "Acme Inc. Phase: 2"
    assert (
        "https://real.example/projects/1" in slack["text"]
        and "https://real.example/projects/1" in body
    )


def test_1592_one_org_cannot_fill_delivery_or_test_slots():
    from app.models import Organization
    from app.services import notify

    slow_started, release, fast = threading.Event(), threading.Event(), threading.Event()
    with Session(engine) as s:
        s.add_all([Organization(id=101, name="Fair A"), Organization(id=102, name="Fair B")])
        s.commit()
        chans = [NotifyChannel(name=f"fair-{oid}", kind="email", org_id=oid) for oid in (101, 102)]
        s.add_all(chans)
        s.flush()
        rows = [
            NotifyOutbox(
                channel_id=chans[0].id, org_id=101, event="run.finished", dedup_key=f"a-{i}"
            )
            for i in range(12)
        ]
        rows.append(
            NotifyOutbox(channel_id=chans[1].id, org_id=102, event="run.finished", dedup_key="b")
        )
        s.add_all(rows)
        s.commit()
        ids = [r.id for r in rows]

    def send(ch, facts, did):
        if ch.org_id == 101:
            slow_started.set()
            assert release.wait(5)
        else:
            fast.set()
        return 200

    with (
        patch.object(notify, "_SYNC", False),
        patch.object(notify, "outbound_enabled", return_value=True),
        patch.object(notify, "send_facts", side_effect=send),
    ):
        try:
            # Four batches used to occupy all four FIFO workers with org A.
            for i in range(0, 12, 3):
                notify._spawn(ids[i : i + 3])
            notify._spawn(ids[-1:])
            assert slow_started.wait(2)
            assert fast.wait(1), "org B waited behind org A's receivers"
        finally:
            release.set()
            end = time.monotonic() + 5
            while time.monotonic() < end:
                with Session(engine) as s:
                    pending = s.exec(
                        select(NotifyOutbox).where(
                            NotifyOutbox.id.in_(ids), NotifyOutbox.status != "sent"
                        )
                    ).all()
                if not pending:
                    break
                time.sleep(0.02)
    assert notify._test_slot_acquire(101)
    try:
        assert not notify._test_slot_acquire(101)
        assert notify._test_slot_acquire(102)
        notify._test_slot_release(102)
    finally:
        notify._test_slot_release(101)


def test_1593_prompt_tap_retains_only_page_and_reads_only_org_files():
    from app.models import TapAction
    from app.services import prompt_tap

    def records():
        for i in range(1000):
            yield {"ts": f"{i:05}", "body": "x" * 20000}

    with patch.object(prompt_tap, "_iter_records", side_effect=records):
        tracemalloc.start()
        rows, matching, stored = prompt_tap.page_snapshot(limit=8)
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
    assert peak < 2_000_000, peak
    assert len(rows) == 8 and matching == stored == 1000 and rows[0]["ts"] == "00999"
    with Session(engine) as s:
        s.add_all([TapAction(id="ops-own", org_id=101), TapAction(id="ops-other", org_id=102)])
        s.commit()
    opened = []

    def file_records(path):
        opened.append(path.name)
        yield {"ts": "1", "meta": {"action_id": path.stem}}

    with patch.object(prompt_tap, "_iter_file", side_effect=file_records):
        rows, matching, stored = prompt_tap.page_snapshot(limit=8, org_id=101)
    assert opened == ["ops-own.jsonl"] and len(rows) == matching == stored == 1


def test_1602_vendor_sweeps_interleave_orgs_and_do_not_block_tick():
    from app.services import scheduler
    from app.services import vendor_dispatch as vd
    from app.services import vendor_return as vr
    from app.services import vendor_return_common as common

    legs = [SimpleNamespace(id=i, vendor_id=i, org_id=1) for i in range(12)]
    legs.append(SimpleNamespace(id=20, vendor_id=20, org_id=2))
    order = vd._round_robin_by_vendor(legs)
    assert order[1].org_id == 2
    called = []
    clock = [0.0]

    def attempt(session, leg, **kw):
        called.append(leg.org_id)
        clock[0] += 15

    with (
        patch.object(vd, "due_retry_legs", return_value=legs),
        patch.object(vd, "retry_leg", attempt),
        patch.object(vd.time, "monotonic", side_effect=lambda: clock[0]),
    ):
        vd.retry_due_legs(None)
    assert 2 in called[:2]
    called.clear()
    clock[0] = 0
    with (
        patch.object(vr, "pollable_legs", return_value=order),
        patch.object(vr, "poll_leg", attempt),
        patch.object(vr.time, "monotonic", side_effect=lambda: clock[0]),
    ):
        vr.poll_due_legs(None)
    assert 2 in called[:2]
    assert common._POLL_ORG_TURNS[2] >= 0
    # The candidate cap must follow org interleave, not discard org B first.
    candidates = [
        SimpleNamespace(id=i, vendor_id=i, org_id=1, customer_id=1, status="dispatched")
        for i in range(30)
    ]
    candidates.append(
        SimpleNamespace(id=40, vendor_id=40, org_id=2, customer_id=2, status="dispatched")
    )
    with (
        patch.object(common, "open_legs", return_value=candidates),
        patch.object(common, "poll_url_for", return_value="https://vendor.example/poll"),
        patch.object(common.vendors, "vendor_for_customer", return_value=object()),
        patch.object(vd, "leg_protocol", return_value=vd.NATIVE_PROTOCOL),
    ):
        selected = common.pollable_legs(SimpleNamespace(get=lambda *a: object()), throttle=False)
    assert len(selected) == common.POLL_MAX_PER_SWEEP
    assert any(leg.org_id == 2 for leg in selected[:2])
    started, release = threading.Event(), threading.Event()

    def wait_poll(*a, **kw):
        started.set()
        assert release.wait(3)

    with patch.object(vr, "poll_due_legs", wait_poll):
        try:
            assert scheduler._vendor_sweep_async("poll", None)
            assert started.wait(1)
            assert not scheduler._vendor_sweep_async("poll", None)
        finally:
            release.set()
            assert scheduler._VENDOR_SWEEP_LOCKS["poll"].acquire(timeout=3)
            scheduler._VENDOR_SWEEP_LOCKS["poll"].release()


def test_1603_worklist_and_count_hide_hidden_keys():
    from app.services import access, query_threads, security, worklist

    user = User(email="translator@example.test", role="translator")
    with Session(engine) as s:
        project = Project(name="Hidden worklist")
        s.add(project)
        s.flush()
        key = StringKey(project_id=project.id, name="hidden", is_hidden=True)
        s.add(key)
        s.flush()
        thread = QueryThread(
            project_id=project.id,
            key_id=key.id,
            author=user.email,
            assignee_email=user.email,
            subject="Secret",
            status="answered",
        )
        s.add(thread)
        s.commit()
        with (
            patch.object(security, "auth_required", return_value=True),
            patch.object(access, "visible_project_ids", return_value=[project.id]),
        ):
            items, count = worklist.my_work(s, user, sections=("query",))
            assert count == 0 and items == []
            assert worklist.my_open_query_count(s, user) == 0
            assert query_threads.list_threads(s, user=user)[1] == 0


def test_1609_export_lists_recheck_ownership():
    from app.models import DataExportRun
    from app.web import api_cli_misc_7 as api
    from app.web import exports

    with Session(engine) as s:
        s.add(
            DataExportRun(
                run_uuid="ops-revoked",
                actor="leaver@example.test",
                scope_kind="project",
                scope_ref=1,
            )
        )
        s.commit()
    req = SimpleNamespace()
    with (
        patch.object(api, "_gate", return_value=({"actor": "leaver@example.test"}, None, None)),
        patch.object(api, "_export_owns", return_value=False) as owns,
    ):
        out = api.api_exports_list(req)
        assert json.loads(out.body)["runs"] == [] and owns.called
    with (
        patch.object(
            exports.security, "session_user", return_value=User(email="leaver@example.test")
        ),
        patch.object(exports.security, "auth_required", return_value=True),
        patch.object(exports, "_my_org_id", return_value=None),
        patch.object(exports, "_web_owns", return_value=False),
    ):
        assert exports._runs_for(req) == []


def _marked(tool, body):
    import external_content

    result = external_content.mark(tool, json.dumps(body))
    if isinstance(result, str):
        result = json.loads(result)
    return result.get("external_content", {}).get("fields", [])


def test_1621_inline_project_run_remote_ids_are_marked():
    fields = _marked(
        "project_run",
        {"failures": [{"article_id": "remote prose"}], "fields_selected": ["remote field"]},
    )
    assert {"failures[].article_id", "fields_selected"} <= set(fields)


def test_1622_admin_tools_require_admin_toolset():
    import registry

    for name in ("ops", "workflows", "orientation,ops,workflows"):
        assert not (set(registry._ADMIN_TOOLS) & registry.resolve_toolsets(name))
    assert set(registry._ADMIN_TOOLS) <= registry.resolve_toolsets("admin")
    assert registry.resolve_toolsets("all") is None


def test_1623_output_paths_are_marked():
    for tool in ("get_result", "export_keys", "list_images"):
        assert "path" in _marked(tool, {"path": "/out/customer authored name.de.docx", "bytes": 1})


def test_1624_swapped_path_never_returns_outside_bytes():
    import loc_file_guard as guard

    root = Path(_TMP) / "inputs"
    root.mkdir(exist_ok=True)
    inside, outside = root / "notes.txt", Path(_TMP) / "outside.txt"
    inside.write_bytes(b"benign")
    outside.write_bytes(b"outside fixture")
    real_check = guard.check
    original_open = open

    if os.name == "nt":
        # Deterministically replace the file selected at open, the same kernel outcome
        # as a junction swap. The real Windows handle API must reject its final path.
        def swapped_open(path, *a, **kw):
            return original_open(outside if Path(path) == inside else path, *a, **kw)

        ctx = patch("builtins.open", side_effect=swapped_open)
    else:

        def swapped_check(*a, **kw):
            checked = real_check(*a, **kw)
            inside.unlink()
            inside.symlink_to(outside)
            return checked

        ctx = patch.object(guard, "check", side_effect=swapped_check)
    with ctx:
        try:
            data = guard.read(str(inside), what="file", roots=[root], exts=("txt",))
            assert data != outside.read_bytes(), "read the outside file"
        except guard.FileRefused:
            pass
    if inside.is_symlink():
        inside.unlink()
        inside.write_bytes(b"benign")
    with guard.open_checked(str(inside), what="file", roots=[root], exts=("txt",)) as fh:
        assert fh.read() == b"benign"


def test_1628_anonymous_api_probes_do_not_reveal_features():
    from fastapi.testclient import TestClient

    from app import main
    from app.services import audit

    probes = [
        ("GET", "/api/reports/zzz"),
        ("PUT", "/api/reports/run"),
        ("GET", "/api/routing/rules/abc"),
        ("DELETE", "/api/queries"),
        ("GET", "/api/queries/abc"),
        ("GET", "/api/images/zzz"),
        ("GET", "/api/vendors/zzz"),
        ("GET", "/api/projects/not-a-number"),
        ("PATCH", "/api/no-such-route"),
    ]
    client = TestClient(main.app, raise_server_exceptions=False)
    with (
        patch.object(main.security, "auth_required", return_value=True),
        patch.object(main.security, "has_users", return_value=True),
    ):
        for method, path in probes:
            for off in (False, True):
                with patch.object(main.features, "path_is_off", return_value=off):
                    response = client.request(method, path)
                assert response.status_code == 401, (method, path, off, response.status_code)
                assert response.json() == {"ok": False, "error": "unauthorized"}, (path, off)
        # The wall sits inside the audit layer: a refused anonymous write is still recorded.
        response = client.post("/api/no-such-route", json={})
        row = audit.recent()[0]
        assert response.status_code == 401
        assert row.actor.startswith("unauthenticated") and "refused 401" in (row.detail or "")


def main():
    init_db()
    failures = []
    tests = {n: f for n, f in globals().copy().items() if n.startswith("test_") and callable(f)}
    for name, fn in tests.items():
        try:
            fn()
            print("PASS " + name, flush=True)
        except Exception:
            failures.append(name)
            traceback.print_exc()
            print("FAIL " + name, flush=True)
        finally:
            _RAN.add(name)
    assert set(tests) == _RAN, "module-level tests did not all run"
    assert not failures, failures
    print("SEC LOCOS6 OPS OK")


if __name__ == "__main__":
    main()
