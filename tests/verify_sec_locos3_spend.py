"""Security regressions, 2026-12 run 3, spend group (#1047, #1064,
#1074, #1097, #1098, #1099, #1123, #1131, #1133, #1135, #1136, #1154, #1160, #1165, #1170,
#1171, #1185, #1189, #1190). Offline; throwaway LOC_TMS_DATA_DIR; mock or stub engines only;
ASCII-only prints.

Run directly (python tests/verify_sec_locos3_spend.py) or through test_verify_suites.py.
Final line: "SEC LOCOS3 SPEND OK".
"""

import contextlib
import os
import pathlib
import sys
import types
from datetime import datetime
from unittest.mock import patch

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos3_spend_")

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.db import engine, init_db
from app.main import app
from app.models import (
    Document,
    Job,
    JobStatus,
    Project,
    RunStatus,
    Segment,
    StepRun,
    Workflow,
    WorkflowRun,
    WorkflowStep,
)
from app.services import jobs, project_budgets, settings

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


def _doc(pid, chars=4000, locale="es-ES"):
    with Session(engine) as s:
        d = Document(project_id=pid, filename=f"d{pid}.txt", fmt="txt")
        s.add(d)
        s.commit()
        s.add(Segment(document_id=d.id, target_locale=locale, source_text="x" * chars))
        s.commit()
        return d.id


def _workflow(steps):
    """A workflow with one llm_agent step per provider in `steps`."""
    with Session(engine) as s:
        wf = Workflow(name=f"wf-{len(steps)}-{id(steps)}")
        s.add(wf)
        s.commit()
        ids = []
        for i, prov in enumerate(steps):
            st = WorkflowStep(
                workflow_id=wf.id, order_index=i, step_type="llm_agent", provider=prov
            )
            s.add(st)
            s.commit()
            ids.append(st.id)
        return wf.id, ids


def _price(pid, tokens, provider):
    """One pass of `tokens` source tokens on `provider`, the in-flight estimate's convention."""
    from app.services import reports, spend
    from app.services.providers import est_output_tokens

    usage = {"input_tokens": tokens, "output_tokens": est_output_tokens(tokens)}
    return spend.cost_for_ref(provider, reports._model_for_provider(provider), usage)


# --- 1064 --------------------------------------------------------------------------------
def test_1064_inflight_prices_stamped_provider():
    _ran("test_1064_inflight_prices_stamped_provider")
    pid = _project("p1064", limit=0.05, provider="mock")
    did = _doc(pid, chars=4)
    with Session(engine) as s:
        s.add(
            Job(
                kind="translate_document",
                payload={
                    "document_id": did,
                    "locale": "es-ES",
                    "est_tokens": 100000,
                    "provider": "openai",
                },
                status=JobStatus.QUEUED,
            )
        )
        s.commit()
    ok, _r, msg = project_budgets.project_check(pid)
    _ok(not ok, f"1064 a queued job pinned to a paid engine counts at its price: {msg}")
    print("  1064 in-flight estimate prices the job's stamped provider OK")


# --- 1136 --------------------------------------------------------------------------------
def test_1136_open_run_counts_unvisited_paid_steps():
    _ran("test_1136_open_run_counts_unvisited_paid_steps")
    pid = _project("p1136", provider="mock")
    did = _doc(pid, chars=400000)
    wf_id, step_ids = _workflow(["openai", "openai"])
    one_pass = _price(pid, 100000, "openai")
    _ok(one_pass > 0, f"1136 setup: openai must price ({one_pass})")
    with Session(engine) as s:
        project_budgets.upsert_project_budget(s, pid, one_pass * 1.5)
        run = WorkflowRun(
            workflow_id=wf_id, document_id=did, target_locale="es-ES", status=RunStatus.RUNNING
        )
        s.add(run)
        s.commit()
        # The first step booked an honest 0.0 (a TM-filled pass); the second is still to run.
        s.add(StepRun(workflow_run_id=run.id, step_id=step_ids[0], cost_usd=0.0))
        s.commit()
    project_budgets.forget_budget_state(pid)
    with Session(engine) as s:
        inflight = project_budgets._inflight_usd(s, pid, [did])
    _ok(abs(inflight - one_pass) < 1e-6, f"1136 the unvisited paid step counts: {inflight}")
    ok, _r, msg = project_budgets.project_check(pid)
    _ok(ok, f"1136 one remaining pass fits the cap: {msg}")
    with Session(engine) as s:
        s.add(
            WorkflowRun(
                workflow_id=wf_id, document_id=did, target_locale="de-DE", status=RunStatus.QUEUED
            )
        )
        s.commit()
    ok, _r, msg = project_budgets.project_check(pid)
    _ok(not ok, f"1136 a second open run (two paid steps) passes the cap: {msg}")
    print("  1136 an open run keeps counting its unvisited paid steps OK")


# --- 1047 --------------------------------------------------------------------------------
def test_1047_fanout_members_each_checked():
    _ran("test_1047_fanout_members_each_checked")
    from app.services import orchestrator

    pid = _project("p1047", provider="mock")
    did = _doc(pid, chars=40000, locale="xx-XX")
    wf_id, _ids = _workflow(["openai"])
    per_run = _price(pid, 10000, "openai")
    with Session(engine) as s:
        project_budgets.upsert_project_budget(s, pid, per_run * 4.5)
    project_budgets.forget_budget_state(pid)
    locales = [f"l{i}-XX" for i in range(10)]
    plan = [(wf_id, did, loc, "d1047") for loc in locales]
    with Session(engine) as s:
        out = orchestrator.queue_runs(s, plan, created_by="t1047", start_scheduler=False)
    _ok(len(out["queued"]) == 5, f"1047 keys fan-out admits about cap/run members: {out}")
    _ok(
        len(out["failed"]) == 5 and all(f.get("code") == "project_budget" for f in out["failed"]),
        f"1047 the rest are refused on the budget: {out['failed']}",
    )

    # The batch dispatcher checks each member the same way.
    from app.models import WorkflowBatch
    from app.services import batch_runs_hub

    pid2 = _project("p1047b", provider="mock")
    did2 = _doc(pid2, chars=40000, locale="xx-XX")
    with Session(engine) as s:
        project_budgets.upsert_project_budget(s, pid2, per_run * 4.5)
        b = WorkflowBatch(
            workflow_id=wf_id, document_id=did2, requested_locales=locales, created_by="t"
        )
        s.add(b)
        s.commit()
        bid = b.id
    project_budgets.forget_budget_state(pid2)
    with (
        patch.object(orchestrator.ADMISSION, "notify", lambda *a, **k: None),
        patch.object(orchestrator.ADMISSION, "ensure_started", lambda *a, **k: None),
    ):
        batch_runs_hub._dispatch(bid, [(loc, wf_id) for loc in locales], did2, "t1047")
    with Session(engine) as s:
        rows = s.exec(select(WorkflowRun).where(WorkflowRun.batch_id == bid)).all()
    queued = [r for r in rows if r.status == RunStatus.QUEUED]
    refused = [r for r in rows if r.status == RunStatus.FAILED and "budget" in (r.notes or "")]
    _ok(
        len(queued) == 5 and len(refused) == 5, f"1047 batch: {[(r.status, r.notes) for r in rows]}"
    )
    print("  1047 batch and keys fan-outs admit each member against the project budget OK")


# --- 1099 / 1097 -------------------------------------------------------------------------
_ADV_ROSTER = {"provider": "mock", "source_locale": "en-US", "target_locale": "es-419"}


# --- 1185 / 1189 / 1190 -------------------------------------------------------------------
def _mcp_harness(config_settings, automation):
    import asyncio

    sys.path.insert(0, os.path.join(_ROOT, "integrations", "mcp-server"))
    import server as mcp_server

    sent = []

    class Probe:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    async def fake_post(client_, path, body):
        sent.append((path, body))
        return {"ok": True}

    async def fake_get(client_, path, *a, **k):
        if path == "/api/admin/config":
            return {"ok": True, "settings": dict(config_settings)}
        if path.endswith("/automation"):
            return {"ok": True, **automation}
        return {"ok": True}

    def refused(tool, a):
        try:
            asyncio.run(mcp_server.call_tool_unvalidated(tool, dict(a)))
        except Exception as exc:
            return "person" in str(exc)
        return False

    stack = contextlib.ExitStack()
    stack.enter_context(patch.object(mcp_server, "_client", lambda: Probe()))
    stack.enter_context(patch.object(mcp_server, "_post_json", fake_post))
    stack.enter_context(patch.object(mcp_server, "_get_json", fake_get))
    return stack, sent, refused


def test_1185_mcp_run_cap_tiny_value_refused():
    _ran("test_1185_mcp_run_cap_tiny_value_refused")
    from app.models import ProjectAutomation
    from app.services import project_automation

    stack, sent, refused = _mcp_harness({}, {"run_cap_usd": 5.0})
    with stack:
        a = {"action": "set", "project_id": 1, "run_cap_usd": 1e-7}
        _ok(refused("project_automation", a), "1185 a cap that rounds to 0 is refused")
        _ok(not sent, f"1185 nothing posted: {sent}")
    from app.models import Connection

    pid = _project("p1185")
    with Session(engine) as s:
        conn = Connection(kind="zendesk", name="z1185", config={}, project_id=pid)
        s.add(conn)
        s.commit()
        s.add(
            ProjectAutomation(
                project_id=pid, connection_id=conn.id, run_connection_id=conn.id, run_cap_usd=5.0
            )
        )
        s.commit()
    try:
        project_automation.configure(pid, actor="t", is_admin=True, run_cap_usd=1e-7)
        stored = "accepted"
    except project_automation.AutomationError:
        stored = "refused"
    with Session(engine) as s:
        cap = project_automation.get(s, pid).run_cap_usd
    _ok(stored == "refused" and cap == 5.0, f"1185 configure keeps the cap: {stored} {cap}")
    print("  1185 a per-run cap that rounds to 0 is refused and the cap stays OK")


# --- 1123 --------------------------------------------------------------------------------
def test_1123_failed_text_call_keeps_its_charge():
    _ran("test_1123_failed_text_call_keeps_its_charge")
    from app.services import budgets

    with Session(engine) as s:
        budgets.upsert_budget(s, "ops1123", 1_000_000)
        before = budgets.spend_this_month(s, "ops1123")
    text = "word " * 400
    jid = jobs.reserve_text_call(text, department="ops1123", actor="t1123")
    _ok(jid is not None, "1123 the call is reserved")
    jobs.settle_live_translate(jid, None, error="engine refused")
    with Session(engine) as s:
        after = budgets.spend_this_month(s, "ops1123")
        job = s.get(Job, jid)
    est = int((job.payload or {}).get("est_tokens") or 0)
    _ok(
        job.status == JobStatus.FAILED and after - before >= est > 0,
        f"1123 a failed or refused call still charges its estimate: {before}->{after} est={est}",
    )
    print("  1123 a failed /api/translate/text call keeps its department charge OK")


# --- 1133 --------------------------------------------------------------------------------
def test_1133_engine_reported_usage_bounded():
    _ran("test_1133_engine_reported_usage_bounded")
    import math

    from app.services import spend

    before = spend.spent_this_period()
    booked = spend.record_usage(
        "openai", "gpt-4o", {"input_tokens": 10**308, "output_tokens": 10**12}
    )
    after = spend.spent_this_period()
    _ok(
        math.isfinite(booked) and booked <= 500.0 and math.isfinite(after),
        f"1133 one call books a bounded, finite cost: {booked} ({before} -> {after})",
    )
    _ok(spend.record_external_usd(float("inf")) <= 500.0, "1133 an external cost is bounded")
    _ok(math.isfinite(spend.spent_this_period()), "1133 the install ledger stays finite")
    print("  1133 engine-reported usage cannot book an unbounded install spend OK")


# --- 1135 --------------------------------------------------------------------------------
def test_1135_connector_run_rechecks_budget_per_record():
    _ran("test_1135_connector_run_rechecks_budget_per_record")
    from app.models import Connection
    from app.services import spend

    pid = _project("p1135", limit=1.0)
    did = _doc(pid, chars=40)
    with Session(engine) as s:
        conn = Connection(kind="zendesk", name="z1135", config={}, project_id=pid)
        s.add(conn)
        s.commit()
        job = Job(
            kind="connector_translate",
            payload={"connection_id": conn.id},
            status=JobStatus.RUNNING,
        )
        s.add(job)
        s.commit()
        jid = job.id
    ok, _r, _m = project_budgets.project_check(pid)
    _ok(ok, "1135 setup: the budget has room before the run spends")
    sink = spend.CostSink()
    sink.add(0.4)
    gate = getattr(project_budgets, "connector_record_gate", None)
    _ok(gate is not None, "1135 connector runs re-check the budget per record")
    jt = jobs._CURRENT_JOB.set(jid)
    ct = jobs._CURRENT_JOB_COST.set((0.0, sink))
    try:
        gate(did)  # 0.4 of 1.0 spent: the run carries on
        with Session(engine) as s:
            _ok(s.get(Job, jid).cost_usd == 0.4, "1135 the running cost is on the job row")
        ok, rem, _m = project_budgets.project_check(pid)
        _ok(ok and abs(rem - 0.6) < 1e-6, f"1135 other doors see the running spend: {rem}")
        sink.add(0.7)
        try:
            gate(did)
            _fail("1135 the run must stop once the budget is used up")
        except project_budgets.ConnectorBudgetStop as exc:
            _ok("budget" in str(exc), f"1135 stop message: {exc}")
    finally:
        jobs._CURRENT_JOB_COST.reset(ct)
        jobs._CURRENT_JOB.reset(jt)
    print("  1135 a connector run books its running spend and stops at the budget OK")


# --- 1160 --------------------------------------------------------------------------------
def test_1160_jobs_run_and_image_translate_reserve_under_lock():
    _ran("test_1160_jobs_run_and_image_translate_reserve_under_lock")
    import threading

    from app.services import image_localization as il

    pid = _project("p1160", limit=0.05, provider="openai")
    did = _doc(pid, chars=400)
    payload = {"document_id": did, "locale": "es-ES", "est_tokens": 100000}
    started, release = threading.Event(), threading.Event()

    def _slow_execute(jid):
        started.set()
        release.wait(10)

    budgeted = getattr(jobs, "run_sync_budgeted", None)
    _ok(budgeted is not None, "1160 /api/jobs/run has a locked budgeted insert")
    with patch.object(jobs, "_execute", _slow_execute):
        t = threading.Thread(target=budgeted, args=("translate_document", dict(payload)))
        t.start()
        _ok(started.wait(10), "1160 the first job was admitted")
        try:
            budgeted("translate_document", dict(payload))
            refused = False
        except jobs.LiveBudgetRefused:
            refused = True
        release.set()
        t.join(10)
    _ok(refused, "1160 a concurrent second launch sees the first one's reservation")

    calls = []

    def _refuse(*a, **k):
        calls.append(a)
        raise jobs.LiveBudgetRefused("budget used up")

    from app.services import budgets

    # the unlocked early checks pass (the race window); the locked reservation must still run
    with (
        Session(engine) as s,
        patch.object(jobs, "reserve_live_translate", _refuse),
        patch.object(budgets, "check", lambda *a, **k: (True, None, "")),
        patch.object(project_budgets, "project_check", lambda *a, **k: (True, None, "")),
    ):
        doc = s.get(Document, did)
        try:
            il.translate_image(s, doc, "es-ES", actor="t1160")
            outcome = "ran"
        except il.ImageLocalizationError as exc:
            outcome = str(exc)
    _ok(calls and "budget" in outcome, f"1160 image translate reserves first: {outcome}")
    print("  1160 /api/jobs/run and image translate reserve the budgets under the lock OK")


# --- 1170 / 1171 --------------------------------------------------------------------------
def _exhaust(pid, limit=1.0, spent=5.0):
    with Session(engine) as s:
        project_budgets.upsert_project_budget(s, pid, limit)
        s.add(
            Job(
                kind="translate_document",
                payload={"project_id": pid},
                status=JobStatus.COMPLETED,
                cost_usd=spent,
                created_at=datetime.utcnow(),
                finished_at=datetime.utcnow(),
            )
        )
        s.commit()
    project_budgets.forget_budget_state(pid)


def test_1170_ab_doors_reserve_on_budgets():
    _ran("test_1170_ab_doors_reserve_on_budgets")
    from app.services import context_ab, style_ab

    pid = _project("p1170")
    did = _doc(pid, chars=40)
    with Session(engine) as s:
        res = context_ab.run_ab(s, s.get(Document, did), "es-ES", max_segments=1, actor="t1170")
        _ok(res is not None, "1170 an A/B with room runs")
        rows = s.exec(select(Job).where(Job.created_by == "t1170")).all()
    booked = [j for j in rows if (j.payload or {}).get("editor_ai") == "context_ab"]
    _ok(
        len(booked) == 1 and booked[0].status == JobStatus.COMPLETED,
        f"1170 the A/B is reserved and settled: {[(j.status, j.payload) for j in rows]}",
    )
    _exhaust(pid)
    for mod in (context_ab, style_ab):
        with Session(engine) as s:
            try:
                mod.run_ab(s, s.get(Document, did), "es-ES", max_segments=1, actor="t1170")
                outcome = "ran"
            except context_ab.ABError as exc:
                outcome = str(exc)
        _ok("budget" in outcome, f"1170 {mod.__name__} refused on a used-up budget: {outcome}")
    print("  1170 context and style A/B are reserved on the department and project budgets OK")


def test_1171_lqa_run_reserves_paid_judge():
    _ran("test_1171_lqa_run_reserves_paid_judge")
    from app.services import lqa

    pid = _project("p1171", provider="openai")
    did = _doc(pid, chars=40)
    with Session(engine) as s:
        for sg in s.exec(select(Segment).where(Segment.document_id == did)).all():
            sg.target_text = "hola"
            s.add(sg)
        s.commit()
    _exhaust(pid)
    calls = []

    def _score(*a, **k):
        calls.append(a)
        return {"persisted": True}

    settings.set_many({"security_auth_required": "0"})
    with patch.object(lqa, "score_document", _score):
        r = client.post(
            f"/documents/{did}/lqa/run", data={"locale": "es-ES"}, follow_redirects=False
        )
    _ok(r.status_code == 303 and not calls, f"1171 used-up budget refuses: {r.status_code} {calls}")
    _ok("err=" in r.headers.get("location", ""), f"1171 the refusal is shown: {r.headers}")
    print("  1171 the LQA judge run is reserved on the budgets before any call OK")


# --- 1131 --------------------------------------------------------------------------------
def test_1131_cap_stop_text_has_no_figures():
    _ran("test_1131_cap_stop_text_has_no_figures")
    from app.services import jev_inspector, spend

    msgs = [spend.cap_message(1234.56, 1000.0), jev_inspector._cap_block_message(1234.56, 1000.0)]
    with spend.run_cap(7.5) as sink:
        sink.add(8.0)
        msgs.append(spend.cap_message(8.0, 7.5))
    for m in msgs:
        _ok("cap reached" in m and not any(x in m for x in ("$", "1234", "1000", "7.5", "8.0")), m)
    src = pathlib.Path("app/services/batch_runs_hub.py").read_text(encoding="utf-8")
    _ok("Spend cap reached (${" not in src, "1131 batch notes carry no figures")
    _ok(
        all("—" not in m for m in msgs) and "Spend cap reached —" not in src,
        "1131 the stop text has no em dash (house style)",
    )
    print("  1131 spend-cap stop text carries no dollar figures OK")


# --- 1165 --------------------------------------------------------------------------------
def test_1165_webhook_jobs_capped_per_connection():
    _ran("test_1165_webhook_jobs_capped_per_connection")
    from app.services.connectors import webhooks

    cap = webhooks.WEBHOOK_MAX_QUEUED_PER_CONNECTION
    made = []
    with (
        patch.object(jobs, "ensure_workers", lambda: None),
        patch.object(jobs, "_enqueue", lambda *a, **k: None),
    ):
        for i in range(cap):
            made.append(webhooks.submit_webhook_job(991165, {"connection_id": 991165, "n": i}))
        try:
            webhooks.submit_webhook_job(991165, {"connection_id": 991165, "n": cap})
            refused = False
        except webhooks.WebhookBacklogFull:
            refused = True
        other = webhooks.submit_webhook_job(991166, {"connection_id": 991166})
    _ok(len(made) == cap and refused, f"1165 the {cap + 1}th queued webhook job is refused")
    _ok(other, "1165 another connection is not affected")
    src = pathlib.Path("app/web/api_part2.py").read_text(encoding="utf-8")
    _ok("webhooks.submit_webhook_job(cid, payload" in src, "1165 the intake route uses the cap")
    with Session(engine) as s:
        for jid in [*made, other]:
            j = s.get(Job, jid)
            j.status = JobStatus.FAILED
            s.add(j)
        s.commit()
    print("  1165 webhook connector_translate jobs are capped per connection OK")


def main():
    test_1165_webhook_jobs_capped_per_connection()
    test_1131_cap_stop_text_has_no_figures()
    test_1170_ab_doors_reserve_on_budgets()
    test_1171_lqa_run_reserves_paid_judge()
    test_1160_jobs_run_and_image_translate_reserve_under_lock()
    test_1135_connector_run_rechecks_budget_per_record()
    test_1133_engine_reported_usage_bounded()
    test_1123_failed_text_call_keeps_its_charge()
    test_1185_mcp_run_cap_tiny_value_refused()
    test_1064_inflight_prices_stamped_provider()
    test_1136_open_run_counts_unvisited_paid_steps()
    test_1047_fanout_members_each_checked()
    defined = {
        n
        for n, v in globals().items()
        if n.startswith("test_") and isinstance(v, types.FunctionType)
    }
    missing = sorted(defined - set(_RAN))
    _ok(not missing, f"tests defined but not run: {missing}")
    print("SEC LOCOS3 SPEND OK")


if __name__ == "__main__":
    main()
