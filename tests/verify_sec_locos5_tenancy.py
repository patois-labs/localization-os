"""Security run 5, tenancy group: regression tests.

  [id-reuse] every model table with an integer id never reuses a deleted row's id on SQLite
         (AUTOINCREMENT, added in place at boot), which closes the "job outlives a deleted
         object" class: #1389 segment/workflowrun, #1401 #1475 segmenttm/project, #1412 #1434
         connection, #1447 glossary, #1473 workflowrun, #1474 document, #1476 segmenttm, #1511
         advancedrun. The boot conversion keeps data, indexes and triggers, is idempotent, and
         rolls back whole when the edited schema does not parse.
  [1389] a workflow run whose row was deleted with its document counts as superseded.
  [1434] patch_config_nested leaves a connection alone when it is not the pinned run's row.
  [1511] the Advanced harness cancel poll reads a deleted run as cancelled.
  [1476] semantic hits hydrate only the TM row the scoped vector was written for.
  [1394] under multi-org the per-actor inbox lookup is org-scoped.
  [1444] erase rewrites the per-actor inbox key and generated name.
  [1445] the operator finish of a scoped erase skips an address a live account now holds.
  [1446] a scoped erase places a WorkflowStep by its workflow, not a NULL-org glossary pin.
  [1453] a legacy NULL-org job keeps the org of its content after its address changes hands.

Final line: "SEC LOCOS5 TENANCY OK".
"""

import functools
import os
import sys
import tempfile

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos5_ten_")

from sqlalchemy import text
from sqlmodel import Session, select

from app import db
from app.db import engine, init_db
from app.models import Customer, Organization, Project, Role, User
from app.services import access, security, settings

PW = "SecLocos5-Tenancy-Pass-2026-x"  # pregate: allow-secret throwaway fixture login
ADMIN_A = "sec5ten-admin-a@example.com"
ADMIN_B = "sec5ten-admin-b@example.com"

FIX: dict = {}
_RAN: list = []


def _ran(fn):
    """Record that a test_ function actually ran (checked at the end of main)."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        out = fn(*args, **kwargs)
        _RAN.append(fn.__name__)
        return out

    return wrapper


def _set_gate(on: bool):
    settings.set_many({"multi_org_enabled": "1" if on else "0"})
    settings.invalidate_cache()
    assert access.multi_org_active() is on


def _fixture():
    init_db()
    with Session(engine) as s:
        org_a = Organization(name="Org A ten5")
        org_b = Organization(name="Org B ten5")
        s.add(org_a)
        s.add(org_b)
        s.commit()
        s.refresh(org_a)
        s.refresh(org_b)
        FIX["org_a"], FIX["org_b"] = org_a.id, org_b.id
    security.create_user(ADMIN_A, ADMIN_A, Role.ADMIN, PW, org_id=FIX["org_a"])
    security.create_user(ADMIN_B, ADMIN_B, Role.ADMIN, PW, org_id=FIX["org_b"])
    with Session(engine) as s:
        for key in ("a", "b"):
            org_id = FIX[f"org_{key}"]
            cust = Customer(name=f"Ten5 client {key}", org_id=org_id)
            s.add(cust)
            s.commit()
            s.refresh(cust)
            proj = Project(
                name=f"Ten5 proj {key}",
                customer_id=cust.id,
                org_id=org_id,
                source_locale="en-US",
                target_locales="fr-FR",
            )
            s.add(proj)
            s.commit()
            s.refresh(proj)
            FIX[f"cust_{key}"], FIX[f"proj_{key}"] = cust.id, proj.id
    settings.set_many({"security_auth_required": "1"})
    settings.invalidate_cache()


def _uid(email):
    with Session(engine) as s:
        return s.exec(select(User).where(User.email == email)).first().id


def _put(obj):
    with Session(engine) as s:
        s.add(obj)
        s.commit()
        s.refresh(obj)
        return obj.id


def _drop(model, rid):
    with Session(engine) as s:
        s.delete(s.get(model, rid))
        s.commit()


def _never_reused(model, make):
    """Create a row (the newest of its table), delete it, create another: the new row must not
    take the freed id (SQLite hands out max(rowid)+1 without AUTOINCREMENT)."""
    first = _put(make())
    _drop(model, first)
    second = _put(make())
    assert second != first, (model.__tablename__, "reused the deleted id", first)
    return second


@_ran
def test_id_reuse_every_table_autoincrement():
    want = db._id_pk_tables()
    assert len(want) > 80, len(want)
    with engine.connect() as c:
        rows = c.exec_driver_sql("SELECT name, sql FROM sqlite_master WHERE type='table'").all()
    plain = sorted(n for n, sql in rows if n in want and not db._has_autoinc(sql))
    assert not plain, ("tables that still reuse ids", plain)
    assert db.AUTOINC_STATUS == {"ok": True, "unconverted": []}, db.AUTOINC_STATUS
    # the keyword is matched as a declaration, not as any substring of the table text
    assert not db._has_autoinc("CREATE TABLE t (id INTEGER NOT NULL, autoincrement_note TEXT)")
    assert db._has_autoinc("CREATE TABLE t (id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT)")
    # the admin health page names tables that can still reuse ids (fail-open boot)
    from types import SimpleNamespace

    from app.web import health

    saved = dict(db.AUTOINC_STATUS)
    try:
        db.AUTOINC_STATUS.update(ok=False, unconverted=["segment"])
        body = health._health_details(SimpleNamespace(scope={})).body.decode()
        assert "id_reuse_guard" in body and "segment" in body, body
    finally:
        db.AUTOINC_STATUS.update(saved)
    body = health._health_details(SimpleNamespace(scope={})).body.decode()
    assert "id_reuse_guard" not in body, body
    print(f"  [id-reuse] all {len(want)} integer-id model tables are AUTOINCREMENT (health: ok)")


@_ran
def test_id_reuse_issue_tables_never_reuse():
    from app.models import (
        AdvancedMission,
        AdvancedRun,
        Connection,
        Document,
        Glossary,
        Segment,
        SegmentTM,
        TermCandidate,
        Workflow,
        WorkflowRun,
    )

    pa = FIX["proj_a"]
    _never_reused(Project, lambda: Project(name="reuse p", org_id=FIX["org_a"]))
    doc = _never_reused(Document, lambda: Document(project_id=pa, filename="r.txt", fmt="txt"))
    _never_reused(
        Segment,
        lambda: Segment(
            document_id=doc, target_locale="fr-FR", order_index=0, source_text="s", status="new"
        ),
    )
    _never_reused(
        SegmentTM,
        lambda: SegmentTM(
            project_id=pa,
            source_locale="en-US",
            target_locale="fr-FR",
            source_text="tm src",
            target_text="tm tgt",
            source_hash="sec5-reuse",
        ),
    )
    _never_reused(
        Connection, lambda: Connection(kind="jira", name="r", config={}, org_id=FIX["org_a"])
    )
    gid = _never_reused(Glossary, lambda: Glossary(name="reuse g", org_id=FIX["org_a"]))
    wf = _put(Workflow(name="reuse wf", org_id=FIX["org_a"]))
    _never_reused(
        WorkflowRun, lambda: WorkflowRun(workflow_id=wf, document_id=doc, target_locale="fr-FR")
    )
    mission = _put(AdvancedMission(project_id=pa, org_id=FIX["org_a"], name="reuse m"))
    _never_reused(
        AdvancedRun, lambda: AdvancedRun(mission_id=mission, project_id=pa, org_id=FIX["org_a"])
    )
    _never_reused(
        TermCandidate,
        lambda: TermCandidate(glossary_id=gid, source_term="t", source_document_id=doc),
    )
    print(
        "  [id-reuse] #1389 #1401 #1412 #1434 #1447 #1473 #1474 #1475 #1476 #1511: segment, "
        "segmenttm, project, document, connection, glossary, workflowrun, advancedrun and "
        "termcandidate never hand a deleted row's id to the next insert"
    )


def _alembic_db():
    """A fresh real-install DB (alembic upgrade head) in its own folder, with its own engine."""
    from alembic.config import Config
    from sqlalchemy import create_engine

    from alembic import command

    d = tempfile.mkdtemp(prefix="loctms_sec5_autoinc_")
    url = "sqlite:///" + os.path.join(d, "loc_tms.db").replace("\\", "/")
    cfg = Config(os.path.join(_ROOT, "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(_ROOT, "alembic"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    return create_engine(url)


def _schema_rows(eng, kind):
    with eng.connect() as c:
        return sorted(
            c.exec_driver_sql(
                "SELECT name, tbl_name, sql FROM sqlite_master WHERE type=?", (kind,)
            ).all()
        )


@_ran
def test_id_reuse_boot_conversion_keeps_data_and_schema():
    eng = _alembic_db()
    with eng.begin() as c:
        for i in range(3):
            c.exec_driver_sql(
                "INSERT INTO organization (name, created_at) VALUES (?, '2026-01-01')", (f"o{i}",)
            )
        c.exec_driver_sql(
            "CREATE TRIGGER sec5_probe AFTER DELETE ON organization BEGIN SELECT 1; END"
        )
        c.exec_driver_sql("DELETE FROM organization WHERE id = (SELECT max(id) FROM organization)")
        before_max = c.exec_driver_sql("SELECT max(id) FROM organization").scalar()
        before_rows = c.exec_driver_sql("SELECT * FROM organization ORDER BY id").all()
    idx, trg = _schema_rows(eng, "index"), _schema_rows(eng, "trigger")
    want = db._id_pk_tables()
    with eng.connect() as c:
        plain = [
            n
            for n, sql in c.exec_driver_sql("SELECT name, sql FROM sqlite_master").all()
            if n in want and "AUTOINCREMENT" not in (sql or "").upper()
        ]
    assert len(plain) > 80, ("the alembic DB should start without AUTOINCREMENT", len(plain))
    db._ensure_sqlite_autoincrement(eng)
    with eng.connect() as c:
        left = [
            n
            for n, sql in c.exec_driver_sql("SELECT name, sql FROM sqlite_master").all()
            if n in want and "AUTOINCREMENT" not in (sql or "").upper()
        ]
        assert not left, left
        assert c.exec_driver_sql("PRAGMA integrity_check").scalar() == "ok"
        assert c.exec_driver_sql("PRAGMA foreign_key_check").all() == []
        after_rows = c.exec_driver_sql("SELECT * FROM organization ORDER BY id").all()
    assert after_rows == before_rows, "the conversion changed stored rows"
    assert _schema_rows(eng, "index") == idx, "an index changed"
    assert _schema_rows(eng, "trigger") == trg, "a trigger changed"
    with eng.begin() as c:
        nid = c.exec_driver_sql(
            "INSERT INTO organization (name, created_at) VALUES ('n', '2026-01-02') RETURNING id"
        ).scalar()
        assert nid == before_max + 1, (nid, before_max)
        c.exec_driver_sql("DELETE FROM organization WHERE id = ?", (nid,))
        again = c.exec_driver_sql(
            "INSERT INTO organization (name, created_at) VALUES ('m', '2026-01-02') RETURNING id"
        ).scalar()
        assert again == nid + 1, ("id reused after the conversion", again, nid)
    # idempotent: a converted DB is left alone (no schema version bump)
    with eng.connect() as c:
        ver = c.exec_driver_sql("PRAGMA schema_version").scalar()
    db._ensure_sqlite_autoincrement(eng)
    with eng.connect() as c:
        assert c.exec_driver_sql("PRAGMA schema_version").scalar() == ver
    eng.dispose()
    print("  [id-reuse] boot conversion of an alembic DB keeps rows, indexes and triggers")


@_ran
def test_id_reuse_bad_edit_rolls_back_whole():
    eng = _alembic_db()
    with eng.connect() as c:
        master = c.exec_driver_sql("SELECT type, name, sql FROM sqlite_master ORDER BY name").all()
    real = db._autoinc_rewrite_checked

    def broken(table, sql):
        new = real(table, sql)
        if table == "organization" and new:
            return new.replace("AUTOINCREMENT", "AUTOINCREMENT,,")  # does not parse
        return new

    db._autoinc_rewrite_checked = broken
    try:
        db._ensure_sqlite_autoincrement(eng)  # logs, never raises
    finally:
        db._autoinc_rewrite_checked = real
    eng.dispose()
    with eng.connect() as c:
        assert c.exec_driver_sql("SELECT count(*) FROM organization").scalar() >= 1
        after = c.exec_driver_sql("SELECT type, name, sql FROM sqlite_master ORDER BY name").all()
        assert c.exec_driver_sql("PRAGMA integrity_check").scalar() == "ok"
    assert after == master, "a failed conversion must leave the schema exactly as it was"
    # shapes the rewrite does not understand are skipped, never guessed at
    for sql in (
        "CREATE TABLE t (id VARCHAR NOT NULL, PRIMARY KEY (id))",
        "CREATE TABLE t (id INTEGER NOT NULL, b INTEGER NOT NULL, PRIMARY KEY (id, b))",
        "CREATE TABLE t (id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, x TEXT)",
        "CREATE TABLE t (key VARCHAR NOT NULL, PRIMARY KEY (key))",
    ):
        assert db._autoinc_rewrite_checked("t", sql) is None, sql
    good = 'CREATE TABLE "t" (\n\tid INTEGER NOT NULL, \n\tx TEXT, \n\tPRIMARY KEY (id)\n)'
    assert "PRIMARY KEY AUTOINCREMENT" in db._autoinc_rewrite_checked("t", good)
    print("  [id-reuse] a conversion that does not parse rolls back; odd shapes are skipped")


@_ran
def test_id_reuse_concurrent_boot_logs_info():
    import logging

    from sqlalchemy import create_engine

    eng2 = _alembic_db()
    eng1 = create_engine(eng2.url)  # another process booting the same DB
    records = []

    class _Grab(logging.Handler):
        def emit(self, record):
            records.append(record)

    grab = _Grab()
    db.log.addHandler(grab)
    level = db.log.level
    db.log.setLevel(logging.INFO)
    real = db._autoinc_rewrite_checked
    state = {"fired": False}

    def racing(table, sql):
        if not state["fired"]:
            state["fired"] = True
            db._ensure_sqlite_autoincrement(eng1)  # the other process wins the race
        return real(table, sql)

    db._autoinc_rewrite_checked = racing
    try:
        db._ensure_sqlite_autoincrement(eng2)
    finally:
        db._autoinc_rewrite_checked = real
        db.log.removeHandler(grab)
        db.log.setLevel(level)
    assert state["fired"]
    warned = [r.getMessage() for r in records if r.levelno >= logging.WARNING]
    assert not warned, warned
    assert any("already converted by another process" in r.getMessage() for r in records)
    assert db.AUTOINC_STATUS["ok"] is True, db.AUTOINC_STATUS
    with eng2.connect() as c:
        assert c.exec_driver_sql("PRAGMA integrity_check").scalar() == "ok"
    eng1.dispose()
    eng2.dispose()
    print("  [id-reuse] a boot that loses the race to another process logs INFO, changes nothing")


@_ran
def test_id_reuse_nullability_rebuild_keeps_high_water_mark():
    def _seq():
        with engine.connect() as c:
            return c.exec_driver_sql(
                "SELECT seq FROM sqlite_sequence WHERE name = 'languageset'"
            ).scalar()

    from app.models import LanguageSet

    first = _put(LanguageSet(name="sec5 ls a"))
    top = _put(LanguageSet(name="sec5 ls b"))
    _drop(LanguageSet, top)
    assert first < top and _seq() == top, (_seq(), top)
    db._rebuild_table_nullable("languageset", {"name"})
    assert _seq() == top, ("the rebuild dropped the high-water mark", _seq(), top)
    db._ensure_sqlite_autoincrement()
    assert db.AUTOINC_STATUS["ok"] is True, db.AUTOINC_STATUS
    nid = _put(LanguageSet(name="sec5 ls c"))
    assert nid == top + 1, ("a nullability rebuild let a deleted id be reused", nid, top)
    print("  [id-reuse] a nullability rebuild keeps the id high-water mark")


@_ran
def test_1389_deleted_run_is_superseded():
    from app.models import Document, Workflow, WorkflowRun
    from app.services.orchestrator_part4 import _abort_if_superseded

    doc = _put(Document(project_id=FIX["proj_a"], filename="1389.txt", fmt="txt"))
    wf = _put(Workflow(name="1389 wf", org_id=FIX["org_a"]))
    rid = _put(WorkflowRun(workflow_id=wf, document_id=doc, target_locale="fr-FR"))
    with Session(engine) as s:
        run = s.get(WorkflowRun, rid)
        assert _abort_if_superseded(s, run) is False, "a live run is not superseded"
        _drop(WorkflowRun, rid)
        assert _abort_if_superseded(s, run) is True, "a deleted run must write nothing back"
    print("  [1389] a run deleted with its document discards its write-back")


@_ran
def test_1434_patch_config_nested_respects_pin():
    from datetime import timedelta

    from app.models import Connection
    from app.services.connectors import run_ctx
    from app.services.connectors import store as cstore

    cid = _put(Connection(kind="wordpress", name="1434", config={}, org_id=FIX["org_a"]))
    with Session(engine) as s:
        pinned_row = s.get(Connection, cid)
        s.expunge(pinned_row)
    # the row now holding the id is another org's (what id reuse produced before the fix)
    with Session(engine) as s:
        row = s.get(Connection, cid)
        row.org_id = FIX["org_b"]
        row.created_at = row.created_at + timedelta(seconds=5)
        s.add(row)
        s.commit()
    with run_ctx.pinned(pinned_row):
        cstore.patch_config_nested(cid, {"wordpress_written": {"add": {"k": "v"}}})
    with Session(engine) as s:
        assert "wordpress_written" not in (s.get(Connection, cid).config or {})
    cstore.patch_config_nested(cid, {"wordpress_written": {"add": {"k": "v"}}})
    with Session(engine) as s:
        assert s.get(Connection, cid).config["wordpress_written"] == {"k": "v"}
    print("  [1434] patch_config_nested leaves a row that is not the pinned run's alone")


@_ran
def test_1394_per_actor_inbox_is_org_scoped():
    from app.services import routing

    _set_gate(True)
    addr = "inbox-1394@x.test"
    with Session(engine) as s:
        a = routing.ensure_department_inbox(s, "", addr, org_id=FIX["org_a"])
        a_id, a_org = a.id, a.org_id
    with Session(engine) as s:
        b = routing.ensure_department_inbox(s, "", addr, org_id=FIX["org_b"])
        assert b.id != a_id and b.org_id == FIX["org_b"], (b.id, b.org_id)
        none = routing.ensure_department_inbox(s, "", addr, org_id=access.BLOCKED_ORG_ID)
        assert none.id not in (a_id, b.id) and none.org_id is None, (none.id, none.org_id)
    with Session(engine) as s:
        again = routing.ensure_department_inbox(s, "", addr, org_id=FIX["org_a"])
        assert again.id == a_id and a_org == FIX["org_a"]
    _set_gate(False)
    print("  [1394] a per-actor inbox is found only in the caller's own org")


@_ran
def test_1444_erase_rewrites_inbox_key_and_name():
    from app.services import gdpr_common, routing

    addr = "erased-1444@a.test"
    security.create_user(addr, addr, Role.LINGUIST, PW, org_id=FIX["org_a"])
    with Session(engine) as s:
        pid = routing.ensure_department_inbox(s, "", addr).id
    ok, msg = gdpr_common.erase_user(_uid(addr), "operator", caller_org_id=None)
    assert ok, msg
    with Session(engine) as s:
        p = s.get(Project, pid)
        assert addr not in (p.inbox_key or "") and addr not in p.name, (p.inbox_key, p.name)
        leaks = s.exec(
            select(Project.id).where(
                (Project.inbox_key.contains(addr)) | (Project.name.contains(addr))
            )
        ).all()
        assert not leaks, leaks
    print("  [1444] erase leaves no address in a per-actor inbox key or name")


@_ran
def test_1445_operator_finish_skips_reused_address():
    from app.models import Job, Setting
    from app.services import gdpr_common

    _set_gate(True)
    addr = "reused-1445@x.test"
    security.create_user(addr, addr, Role.LINGUIST, PW, org_id=FIX["org_b"])
    _put(Project(name="1445 b", org_id=FIX["org_b"], created_by=addr, customer_id=FIX["cust_b"]))
    uid = _uid(addr)
    with Session(engine) as s:
        u = s.get(User, uid)
        u.org_id = FIX["org_a"]
        s.add(u)
        s.commit()
    ok, msg = gdpr_common.erase_user(uid, ADMIN_A, caller_org_id=FIX["org_a"])
    assert ok, msg
    with Session(engine) as s:
        assert s.get(Setting, f"gdpr_erase_pending:{uid}") is not None
    # a different live account takes the freed address in org B
    security.create_user(addr, addr, Role.LINGUIST, PW, org_id=FIX["org_b"])
    live = _uid(addr)
    jid = _put(Job(kind="note", payload={}, created_by=addr, org_id=FIX["org_b"]))
    ok, msg = gdpr_common.erase_user(uid, "operator", caller_org_id=None)
    assert ok, msg
    with Session(engine) as s:
        assert s.get(Job, jid).created_by == addr, "the live account's job lost its owner"
        assert s.get(User, live).email == addr and s.get(User, live).active
        assert s.get(Setting, f"gdpr_erase_pending:{uid}") is not None, "marker kept for review"
    _set_gate(False)
    print("  [1445] the operator finish never sweeps an address a live account now holds")


@_ran
def test_1446_step_placed_by_workflow_not_glossary():
    from app.models import Glossary, Workflow, WorkflowStep
    from app.services import gdpr_common

    _set_gate(True)
    addr = "reviewer-1446@a.test"
    security.create_user(addr, addr, Role.LINGUIST, PW, org_id=FIX["org_a"])
    legacy = _put(Glossary(name="pre-gate glossary", org_id=None))
    wf = _put(Workflow(name="1446 wf", org_id=FIX["org_a"]))
    sid = _put(
        WorkflowStep(
            workflow_id=wf, step_type="human_review", assignee_email=addr, glossary_id=legacy
        )
    )
    ok, msg = gdpr_common.erase_user(_uid(addr), ADMIN_A, caller_org_id=FIX["org_a"])
    assert ok, msg
    with Session(engine) as s:
        assert s.get(WorkflowStep, sid).assignee_email != addr
    _set_gate(False)
    print("  [1446] a scoped erase reaches a step that pins a NULL-org glossary")


@_ran
def test_1453_legacy_job_keeps_content_org():
    from app.models import Job
    from app.services import gdpr_common, jobs

    _set_gate(True)
    addr = "orphan-1453@x.test"  # no account holds it: a pre-#1288 erase left the job
    jid = _put(
        Job(kind="note", payload={"project_id": FIX["proj_b"]}, created_by=addr, org_id=None)
    )
    with Session(engine) as s:
        assert jobs.job_org_id(s.get(Job, jid)) == FIX["org_b"]
    security.create_user(addr, addr, Role.LINGUIST, PW, org_id=FIX["org_a"])
    with Session(engine) as s:
        assert jobs.job_org_id(s.get(Job, jid)) == FIX["org_b"], "org A took the job over"
    ok, msg = gdpr_common.erase_user(_uid(addr), ADMIN_A, caller_org_id=FIX["org_a"])
    assert ok, msg
    with Session(engine) as s:
        row = s.get(Job, jid)
        assert row.org_id == FIX["org_b"], row.org_id
        assert jobs.job_org_id(row) == FIX["org_b"]
    _set_gate(False)
    print("  [1453] a legacy job stays with its content's org when its address changes hands")


def main():
    _fixture()
    try:
        test_id_reuse_every_table_autoincrement()
        test_id_reuse_issue_tables_never_reuse()
        test_id_reuse_boot_conversion_keeps_data_and_schema()
        test_id_reuse_bad_edit_rolls_back_whole()
        test_id_reuse_concurrent_boot_logs_info()
        test_1389_deleted_run_is_superseded()
        test_1434_patch_config_nested_respects_pin()
        test_1394_per_actor_inbox_is_org_scoped()
        test_1444_erase_rewrites_inbox_key_and_name()
        test_1445_operator_finish_skips_reused_address()
        test_1446_step_placed_by_workflow_not_glossary()
        test_1453_legacy_job_keeps_content_org()
        test_id_reuse_nullability_rebuild_keeps_high_water_mark()
    finally:
        with Session(engine) as s:
            s.exec(text("SELECT 1"))
        settings.set_many({"security_auth_required": "0", "multi_org_enabled": "0"})
        settings.invalidate_cache()
    defined = {n for n, v in globals().items() if n.startswith("test_") and callable(v)}
    assert defined == set(_RAN), sorted(defined ^ set(_RAN))
    print("SEC LOCOS5 TENANCY OK")


if __name__ == "__main__":
    main()
