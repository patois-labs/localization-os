"""Security regressions, 2026-12 run 5, spend group (#1378, #1383,
#1384, #1397, #1398, #1441, #1443 and the rest of the run-5 spend tickets). Offline; throwaway
LOC_TMS_DATA_DIR; mock or stub engines only; ASCII-only prints.

Run directly (python tests/verify_sec_locos5_spend.py) or through test_verify_suites.py.
Final line: "SEC LOCOS5 SPEND OK".
"""

import os
import sys
import threading
import types
from unittest.mock import patch

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos5_spend_")

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.db import engine, init_db
from app.main import app
from app.models import Document, Job, Project, Segment
from app.services import jobs, project_budgets

init_db()
client = TestClient(app)
_RAN: list[str] = []


def _fail(msg):
    print("FAIL:", ascii(msg))
    sys.exit(1)


def _ok(cond, msg):
    if not cond:
        _fail(msg)


def _ran(name):
    _RAN.append(name)


def _project(name, limit=None, provider="mock"):
    with Session(engine) as s:
        p = Project(name=name, source_locale="en-US", default_provider=provider)
        s.add(p)
        s.commit()
        s.refresh(p)
        pid = p.id
        if limit is not None:
            project_budgets.upsert_project_budget(s, pid, limit)
    project_budgets.forget_budget_state(pid)
    return pid


def _doc(pid, chars=40, locale="es-ES", mode=None, target=None):
    with Session(engine) as s:
        d = Document(project_id=pid, filename=f"d{pid}.txt", fmt="txt")
        if mode is not None:
            d.mode = mode
        s.add(d)
        s.commit()
        s.add(
            Segment(
                document_id=d.id, target_locale=locale, source_text="x" * chars, target_text=target
            )
        )
        s.commit()
        return d.id


def _org_profile(name, kind, base_url="", model="gpt-4o", api_key=""):
    from app.models import EngineProfile, Organization
    from app.services import engines

    with Session(engine) as s:
        org = Organization(name=name)
        s.add(org)
        s.commit()
        prof = EngineProfile(
            name=f"{name}-engine",
            kind=kind,
            base_url=base_url,
            model=model,
            org_id=org.id,
            api_key_enc=engines.enc_key(api_key) if api_key else "",
        )
        s.add(prof)
        s.commit()
        return prof.id, org.id


def _org_row(oid):
    from app.models import SpendLedger
    from app.services import spend

    with Session(engine) as s:
        row = s.get(SpendLedger, f"{spend.period_key()}:org{oid}")
        return float(row.accumulated_usd) if row is not None else 0.0


_BIG = {"input_tokens": 1_000_000, "output_tokens": 1_000_000}


def test_1397_engine_ref_case_books_org_row():
    _ran("test_1397_engine_ref_case_books_org_row")
    from app.services import access, spend

    pid, oid = _org_profile("org1397", "openai_compatible", base_url="https://e.example.com/v1")
    with patch.object(access, "multi_org_active", lambda: True):
        for ref in (f"ENGINE:{pid}", f" Engine:{pid} ", f"engine:0{pid}", f"engine: {pid}"):
            install_before, org_before = spend.spent_this_period(), _org_row(oid)
            booked = spend.record_usage(ref, "gpt-4o", _BIG)
            _ok(booked > 0, f"1397 setup: {ref!r} is priced")
            _ok(
                spend.spent_this_period() == install_before,
                f"1397 {ref!r} stays off the install row",
            )
            _ok(_org_row(oid) > org_before, f"1397 {ref!r} books the org row")
    # The run_completion seam resolves the booking row at call start with the same parse.
    import inspect

    from app.services import providers

    src = inspect.getsource(providers.run_completion)
    _ok(
        src.count("org_id=book_org") >= 2 and "spend.booking_org(provider_name)" in src,
        "1397 run_completion books both legs on the row resolved at call start",
    )
    print("  1397 upper-case and padded engine refs book the org row OK")


def test_1398_org_profile_on_install_slot_books_install_row():
    _ran("test_1398_org_profile_on_install_slot_books_install_row")
    from app import config
    from app.services import access, settings, spend

    blank, oid_a = _org_profile("org1398a", "local", base_url="", model="")
    same, _oid_b = _org_profile("org1398b", "local", base_url="https://SLOT.example.com:443/x")
    own, oid_c = _org_profile("org1398c", "local", base_url="https://own.example.com/v1")
    settings.set_many({"spend_cap_usd": "10"})
    try:
        with (
            patch.object(access, "multi_org_active", lambda: True),
            patch.object(config, "LOCAL_BASE_URL", "https://slot.example.com/v1"),
        ):
            for ref in (f"engine:{blank}", f"engine:{same}"):
                before = spend.spent_this_period()
                spend.record_usage(ref, "", _BIG)
                _ok(
                    spend.spent_this_period() > before,
                    f"1398 {ref} on the install slot books the install row",
                )
            _ok(_org_row(oid_a) == 0.0, "1398 nothing booked on the keyless org row")
            _ok(spend.would_block()[0], "1398 the install cap sees the slot spend")
            # An org's local engine on its own host still books its own row (#1306).
            before = spend.spent_this_period()
            spend.record_usage(f"engine:{own}", "", _BIG)
            _ok(spend.spent_this_period() == before, "1398 own-host local engine stays off")
            _ok(_org_row(oid_c) > 0, "1398 own-host local engine books its org row")
    finally:
        settings.set_many({"spend_cap_usd": "0"})
    print("  1398 an org profile on the install slot books the install spend cap OK")


def test_1383_full_text_body_with_target_reserves_body():
    _ran("test_1383_full_text_body_with_target_reserves_body")
    from app.models import TransMode
    from app.services.segment import est_tokens

    pid = _project("p1383")
    body = 40_000
    did = _doc(pid, chars=body, mode=TransMode.FULL_TEXT, target="already translated")
    stamp = jobs.estimate_translate_stamp(did, "es-ES")
    _ok(
        stamp["est_tokens"] >= est_tokens("x" * body),
        f"1383 a translated full-text body reserves the body: {stamp}",
    )
    # A segmented document with every target filled still reserves nothing to send.
    did2 = _doc(pid, chars=body, target="done")
    _ok(jobs.estimate_translate_stamp(did2, "es-ES")["est_tokens"] == 1, "1383 segmented done")
    print("  1383 a full-text body with a target reserves its whole body OK")


def test_1384_parallel_sync_runs_see_each_other():
    _ran("test_1384_parallel_sync_runs_see_each_other")
    from app.models import Connection
    from app.services import spend

    pid = _project("p1384", limit=1.0)
    did = _doc(pid)
    with Session(engine) as s:
        conn = Connection(kind="document360", name="d1384", config={}, project_id=pid)
        s.add(conn)
        s.commit()
        cid = conn.id
    started, release = threading.Event(), threading.Event()
    out: dict = {}

    def run_a(cid_, actor="", **kw):
        spend.record_external_usd(0.6)
        project_budgets.connector_record_gate(did)  # flushes 0.6 onto A's running row
        spend.record_external_usd(0.6)
        jobs.flush_running_cost()
        started.set()
        release.wait(10)
        return True, "a done", {}

    def run_b(cid_, actor="", **kw):
        try:
            project_budgets.connector_record_gate(did)
        except project_budgets.ConnectorBudgetStop:
            return False, "stopped", {"stopped": True}
        spend.record_external_usd(0.6)
        return True, "b spent", {}

    ta = threading.Thread(
        target=lambda: out.setdefault("a", jobs.connector_run_recorded(cid, run_a, actor="t"))
    )
    ta.start()
    _ok(started.wait(10), "1384 setup: run A started")
    with Session(engine) as s:
        running = s.exec(
            select(Job).where(Job.kind == "connector_translate", Job.status == "running")
        ).all()
    _ok(running and running[0].cost_usd >= 1.2 - 1e-9, "1384 run A's running cost is on its row")
    ok_b, msg_b, sum_b = jobs.connector_run_recorded(cid, run_b, actor="t")
    release.set()
    ta.join(10)
    _ok(not ok_b and sum_b.get("stopped"), f"1384 a parallel sync run sees run A: {msg_b}")
    _ok(out.get("a", (False,))[0], "1384 run A finished")
    with Session(engine) as s:
        rows = s.exec(
            select(Job).where(Job.kind == "connector_translate", Job.created_by == "t")
        ).all()
    _ok(
        len(rows) == 1 and rows[0].status == "completed" and abs(rows[0].cost_usd - 1.2) < 1e-9,
        f"1384 one finished row with the run's cost, none for the stopped run: "
        f"{[(r.status, r.cost_usd) for r in rows]}",
    )
    print("  1384 parallel synchronous connector runs see each other's spend OK")


def _latest_job(**payload_eq):
    with Session(engine) as s:
        rows = s.exec(select(Job).order_by(Job.id.desc())).all()
    for j in rows:
        p = j.payload or {}
        if all(p.get(k) == v for k, v in payload_eq.items()):
            return j
    return None


def test_1454_reserved_call_settles_real_tokens():
    _ran("test_1454_reserved_call_settles_real_tokens")
    from app.services import spend

    pid = _project("p1454", provider="openai")
    did = _doc(pid)
    with jobs.reserved_call(did, "lqa", est_in=100, est_out=150, actor="", department=""):
        spend.record_usage("openai", "gpt-4o", {"input_tokens": 200, "output_tokens": 5000})
    job = _latest_job(document_id=did, editor_ai="lqa")
    res = (job.result if job else None) or {}
    _ok(
        int(res.get("tokens_out") or 0) >= 5000 and int(res.get("tokens_in") or 0) >= 200,
        f"1454 the judge's real tokens settle the department meter: {res}",
    )
    # A block refused before its first paid call releases its reservation.
    did2 = _doc(pid)
    try:
        with jobs.reserved_call(did2, "lqa", est_in=100, est_out=150, actor="", department=""):
            raise RuntimeError("refused before any call")
    except RuntimeError:
        pass
    job2 = _latest_job(document_id=did2, editor_ai="lqa")
    r2 = (job2.result if job2 else None) or {}
    _ok(
        job2 is not None and not (r2.get("tokens_in") or r2.get("tokens_out")),
        f"1454 a block that booked nothing releases its estimate: {r2}",
    )
    print("  1454 a reserved call settles with the larger of estimate and real tokens OK")


def test_1491_failed_billed_editor_call_keeps_billed_cost():
    _ran("test_1491_failed_billed_editor_call_keeps_billed_cost")
    from app.services import settings, spend
    from app.web import documents as docs_web

    settings.set_many({"security_auth_required": "0"})
    pid = _project("p1491", provider="openai")
    did = _doc(pid, chars=20)
    with Session(engine) as s:
        sid = s.exec(select(Segment.id).where(Segment.document_id == did)).first()

    def billed_failure(*a, **k):
        cost = spend.record_usage("openai", "gpt-4o", {"input_tokens": 50, "output_tokens": 14000})
        return {"text": "", "usage": None, "cost_usd": cost, "error": "finish=length"}

    with patch.object(docs_web, "run_completion", billed_failure):
        client.post(f"/segments/{sid}/alternates")
    job = _latest_job(document_id=did, editor_ai="alternates")
    _ok(job is not None, "1491 setup: the alternates call was reserved")
    res = job.result or {}
    _ok(
        job.cost_usd is not None and job.cost_usd > 0,
        f"1491 the billed cost is on the row for the project meter: {job.cost_usd}",
    )
    _ok(
        int(res.get("tokens_out") or 0) >= 14000,
        f"1491 the billed tokens are on the department meter: {res}",
    )
    print("  1491 a failed but billed editor call keeps what it billed OK")


def test_1493_lqa_admission_has_a_per_org_share():
    _ran("test_1493_lqa_admission_has_a_per_org_share")
    import inspect

    from app.web import documents_tm_only_delivery_empty_g as lqa_web

    try:
        _ok(not lqa_web._lqa_admit(91, "a", "a1@x.test", 7), "1493 org 7 first run")
        _ok(not lqa_web._lqa_admit(92, "a", "a2@x.test", 7), "1493 org 7 second run")
        _ok(lqa_web._lqa_admit(93, "a", "a3@x.test", 7), "1493 org 7 third run is refused")
        _ok(not lqa_web._lqa_admit(94, "a", "b1@x.test", 8), "1493 another org still admitted")
        lqa_web._lqa_release(91, "a")
        _ok(not lqa_web._lqa_admit(95, "a", "a3@x.test", 7), "1493 a freed org slot is reused")
    finally:
        lqa_web._LQA_RUNS.clear()
        lqa_web._LQA_RUN_ORGS.clear()
    _ok(
        "_lqa_org(session, doc)" in inspect.getsource(lqa_web.lqa_run),
        "1493 the route passes the document's org",
    )
    print("  1493 LQA run admission keeps a per-org share OK")


def _dept_user(email, dept, limit, spent):
    from datetime import datetime

    from app.models import User
    from app.services import budgets, security

    with Session(engine) as s:
        if security.get_by_email(email) is None:
            s.add(User(email=email, role="linguist", department=dept))
            s.commit()
        budgets.upsert_budget(s, dept, limit)
        if spent:
            s.add(
                Job(
                    kind="translate_document",
                    payload={"department": dept.lower()},
                    status="completed",
                    result={"tokens_in": spent, "tokens_out": 0},
                    created_by=email,
                    created_at=datetime.utcnow(),
                )
            )
            s.commit()


def test_1424_connector_runs_answer_to_department_budget():
    _ran("test_1424_connector_runs_answer_to_department_budget")
    from app.models import Connection
    from app.services import budgets, spend

    _dept_user("c1424@example.test", "d1424", 1000, 1500)
    _dept_user("k1424@example.test", "k1424", 100_000, 0)
    pid = _project("p1424")
    did = _doc(pid)
    with Session(engine) as s:
        conn = Connection(kind="document360", name="d1424", config={}, project_id=pid)
        s.add(conn)
        s.commit()
        cid = conn.id
    calls = []

    def run(cid_, actor="", **kw):
        try:
            project_budgets.connector_record_gate(did)
        except project_budgets.ConnectorBudgetStop as exc:
            return False, str(exc), {"stopped": True}
        calls.append(1)
        spend.record_usage("openai", "gpt-4o", {"input_tokens": 300, "output_tokens": 200})
        return True, "ok", {}

    ok, msg, summary = jobs.connector_run_recorded(cid, run, actor="c1424@example.test")
    _ok(not ok and summary.get("stopped") and not calls, f"1424 capped member stopped: {msg}")
    with Session(engine) as s:
        before = budgets.spend_this_month(s, "k1424")
    ok, msg, _sum = jobs.connector_run_recorded(cid, run, actor="k1424@example.test")
    _ok(ok, f"1424 setup: an uncapped member's run ran: {msg}")
    with Session(engine) as s:
        after = budgets.spend_this_month(s, "k1424")
    _ok(
        after - before >= 500, f"1424 the run's tokens reach the department meter: {after - before}"
    )
    print("  1424 connector runs are gated by and counted on the department budget OK")


def test_1512_open_workflow_runs_count_on_department_meter():
    _ran("test_1512_open_workflow_runs_count_on_department_meter")
    from app.models import Workflow, WorkflowRun, WorkflowStep
    from app.services import budgets, orchestrator

    email = "w1512@example.test"
    _dept_user(email, "d1512", 5000, 0)
    pid = _project("p1512")
    did = _doc(pid, chars=40000)
    with Session(engine) as s:
        wf = Workflow(name="wf1512")
        s.add(wf)
        s.commit()
        s.add(WorkflowStep(workflow_id=wf.id, order_index=0, step_type="llm_agent", provider="x"))
        s.commit()
        wid = wf.id
    _ok(budgets.check("d1512")[0], "1512 setup: the department has room")
    with Session(engine) as s:
        _ok(not orchestrator._project_budget_refusal(s, did, email), "1512 first run admitted")
        s.add(
            WorkflowRun(
                workflow_id=wid,
                document_id=did,
                target_locale="es-ES",
                created_by=email,
                status="queued",
            )
        )
        s.commit()
    _ok(not budgets.check("d1512")[0], "1512 a queued run's paid steps count as in flight")
    with Session(engine) as s:
        _ok(
            orchestrator._project_budget_refusal(s, did, email),
            "1512 the next fan-out member is refused",
        )
    print("  1512 open workflow runs count on the department meter OK")


def test_1512_evalrun_estimate_migration_on_seeded_db():
    _ran("test_1512_evalrun_estimate_migration_on_seeded_db")
    import datetime as _dt
    import tempfile

    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import MetaData, create_engine, inspect, text

    from alembic import command

    cfg = Config(os.path.join(_ROOT, "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(_ROOT, "alembic"))
    heads = ScriptDirectory.from_config(cfg).get_heads()
    _ok(heads == ["e3b7c5a9d2f4"], f"1512 one alembic head, the estimate column: {heads}")
    with tempfile.TemporaryDirectory(prefix="loctms_mig1512_") as fresh:
        url = "sqlite:///" + os.path.join(fresh, "loc_tms.db").replace("\\", "/")
        cfg.set_main_option("sqlalchemy.url", url)
        command.upgrade(cfg, "813a9758cc56")
        eng = create_engine(url)
        md = MetaData()
        md.reflect(bind=eng)

        def _fill(table, known):
            row = dict(known)
            for col in table.columns:
                if col.name in row or col.primary_key or col.nullable:
                    continue
                if col.server_default is not None:
                    continue
                t = col.type.__class__.__name__.lower()
                row[col.name] = (
                    0
                    if "int" in t
                    else False
                    if "bool" in t
                    else 0.0
                    if "float" in t
                    else _dt.datetime(2026, 1, 1)
                    if "date" in t or "time" in t
                    else ""
                )
            return row

        with eng.begin() as conn:
            dsid = conn.execute(
                md.tables["evaldataset"].insert(), _fill(md.tables["evaldataset"], {"name": "m"})
            ).inserted_primary_key[0]
            cid = conn.execute(
                md.tables["evalcandidate"].insert(),
                _fill(md.tables["evalcandidate"], {"name": "m"}),
            ).inserted_primary_key[0]
            conn.execute(
                md.tables["evalrun"].insert(),
                _fill(
                    md.tables["evalrun"],
                    {"dataset_id": dsid, "candidate_id": cid, "status": "running"},
                ),
            )
        eng.dispose()
        command.upgrade(cfg, "head")
        eng = create_engine(url)
        col = {c["name"]: c for c in inspect(eng).get_columns("evalrun")}["estimated_tokens"]
        _ok(not col["nullable"], f"1512 estimated_tokens is NOT NULL: {col}")
        with eng.connect() as conn:
            got = conn.execute(text("SELECT estimated_tokens FROM evalrun")).scalar_one()
        _ok(got == 0, f"1512 a legacy run reserves nothing after the upgrade: {got}")
        eng.dispose()
        command.downgrade(cfg, "813a9758cc56")
        eng = create_engine(url)
        cols = {c["name"] for c in inspect(eng).get_columns("evalrun")}
        eng.dispose()
        _ok("estimated_tokens" not in cols, "1512 the downgrade drops the column")
    print("  1512 the EvalRun estimate migration runs on a seeded DB OK")


def _capped_project(name):
    from datetime import datetime

    pid = _project(name, limit=0.5)
    with Session(engine) as s:
        s.add(
            Job(
                kind="translate_document",
                payload={"project_id": pid},
                status="completed",
                result={"tokens_in": 1, "tokens_out": 1},
                cost_usd=1.0,
                created_by="t",
                created_at=datetime.utcnow(),
                finished_at=datetime.utcnow(),
            )
        )
        s.commit()
    project_budgets.forget_budget_state(pid)
    return pid


def test_1415_upload_ocr_answers_to_project_budget():
    _ran("test_1415_upload_ocr_answers_to_project_budget")
    import inspect

    from app.services import ingest, ocr

    capped = _capped_project("p1415")
    calls = []

    def call_fn():
        calls.append(1)
        return "text", {"input_tokens": 1000, "output_tokens": 100}

    with jobs.paid_ingest_scope(capped, "", "ocr"):
        text, msg = ocr._guarded_vision_call("openai", "gpt-4o", 100, call_fn)
    _ok(text is None and msg and not calls, f"1415 OCR refused at the project cap: {msg}")
    free = _project("p1415b", limit=100.0)
    with jobs.paid_ingest_scope(free, "", "ocr"):
        ocr._guarded_vision_call("openai", "gpt-4o", 100, call_fn)
    job = _latest_job(project_id=free, editor_ai="ocr")
    _ok(
        job is not None and (job.cost_usd or 0) > 0,
        "1415 the OCR spend is booked where the project meter reads it",
    )
    _ok("paid_ingest_scope(" in inspect.getsource(ingest.ingest_document), "1415 upload scope")
    print("  1415 upload OCR is gated by and booked on the project budget OK")


def test_1449_image_ingest_answers_to_project_budget():
    _ran("test_1449_image_ingest_answers_to_project_budget")
    import inspect

    from app.services import image_localization as il

    capped = _capped_project("p1449")
    calls = []
    with (
        patch.object(il, "vision_call_override", lambda png, prompt: calls.append(1) or "t"),
        jobs.paid_ingest_scope(capped, "", "image_ingest"),
    ):
        out = il._guarded_vision_call(b"png", "prompt", "openai")
    _ok(out is None and not calls, f"1449 a vision call is refused at the project cap: {out}")
    _ok("paid_ingest_scope(" in inspect.getsource(il.ingest_image), "1449 upload scope")
    print("  1449 image ingest vision calls answer to the project budget OK")


def main():
    test_1397_engine_ref_case_books_org_row()
    test_1398_org_profile_on_install_slot_books_install_row()
    test_1383_full_text_body_with_target_reserves_body()
    test_1384_parallel_sync_runs_see_each_other()
    test_1454_reserved_call_settles_real_tokens()
    test_1491_failed_billed_editor_call_keeps_billed_cost()
    test_1493_lqa_admission_has_a_per_org_share()
    test_1424_connector_runs_answer_to_department_budget()
    test_1512_open_workflow_runs_count_on_department_meter()
    test_1512_evalrun_estimate_migration_on_seeded_db()
    test_1415_upload_ocr_answers_to_project_budget()
    test_1449_image_ingest_answers_to_project_budget()
    defined = {
        n
        for n, v in globals().items()
        if n.startswith("test_") and isinstance(v, types.FunctionType)
    }
    missing = sorted(defined - set(_RAN))
    _ok(not missing, f"tests defined but not run: {missing}")
    print("SEC LOCOS5 SPEND OK")


if __name__ == "__main__":
    main()
