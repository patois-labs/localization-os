"""Offline regressions for run 6 spend findings.

Documented in: docs/architecture/cost-and-budgets.md
"""

import contextvars
import io
import os
import sys
import types
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos6_spend_")
from sqlmodel import Session, select
from starlette.requests import Request

from app.db import engine, init_db
from app.models import Job, Project, StringKey
from app.services import budgets, jobs, project_budgets, spend
from tests.verify_sec_locos5_spend import _capped_project, _dept_user, _doc, _project

init_db()
RAN = set()


def request(path="/", method="POST"):
    return Request(
        {
            "type": "http",
            "method": method,
            "path": path,
            "headers": [],
            "query_string": b"",
            "session": {},
            "state": {"csp_nonce": "test"},
            "client": ("127.0.0.1", 1),
        }
    )


def test_1537_failed_ingest_is_billed():
    actor = "failed1537@example.test"
    _dept_user(actor, "failed1537", 10000, 0)
    pid = _project("failed1537", 1)
    try:
        with jobs.paid_ingest_scope(pid, actor, "ocr"):
            spend.record_usage("openai", "gpt-4o", {"input_tokens": 500, "output_tokens": 100})
            raise ValueError("late parse failure")
    except ValueError:
        pass
    with Session(engine) as s:
        assert budgets.spend_this_month(s, "failed1537") == 600
        row = s.exec(select(Job).where(Job.created_by == actor)).one()
        assert row.status == "failed" and row.cost_usd > 0
    assert project_budgets.project_check(pid)[1] < 1
    # an upload that books nothing (most uploads: no OCR, or a free engine) writes no row
    with Session(engine) as s:
        before = len(s.exec(select(Job)).all())
    with jobs.paid_ingest_scope(pid, actor, "ocr"):
        assert jobs.current_job_id() is None
    with Session(engine) as s:
        assert len(s.exec(select(Job)).all()) == before


def test_1567_1625_parallel_ingest_and_connector_tokens():
    actor = "parallel1567@example.test"
    _dept_user(actor, "parallel1567", 1000, 0)
    pid = _project("parallel1567", 0.002)
    ctx1, ctx2 = contextvars.Context(), contextvars.Context()
    first = jobs.paid_ingest_scope(pid, actor, "ocr")
    second = jobs.paid_ingest_scope(pid, actor, "ocr")
    ctx1.run(first.__enter__)
    ctx2.run(second.__enter__)
    try:
        ctx1.run(spend.record_usage, "openai", "gpt-4o", {"input_tokens": 600})
        ctx2.run(spend.record_usage, "openai", "gpt-4o", {"input_tokens": 600})
        assert ctx2.run(jobs.paid_ingest_refusal)
        with Session(engine) as s:
            assert budgets.spend_this_month(s, "parallel1567") == 1200
        assert not project_budgets.project_check(pid)[0]
    finally:
        ctx2.run(second.__exit__, None, None, None)
        ctx1.run(first.__exit__, None, None, None)
    with Session(engine) as s:
        row = Job(kind="connector_translate", status="running", created_by=actor, payload={})
        s.add(row)
        s.commit()
        s.refresh(row)
        jid = row.id
    with spend.cost_scope() as sink:
        sink.add(0.1, {"input_tokens": 5000})
        jt = jobs._CURRENT_JOB.set(jid)
        ct = jobs._CURRENT_JOB_COST.set((0, sink))
        try:
            jobs.flush_running_cost()
        finally:
            jobs._CURRENT_JOB_COST.reset(ct)
            jobs._CURRENT_JOB.reset(jt)
    with Session(engine) as s:
        assert budgets.spend_this_month(s, "parallel1567") == 6200


def test_1538_template_identity_provenance():
    from datetime import datetime

    from app.services import key_files_bridge as bridge

    for variant in ("rename", "delete"):
        pid = _project("template1538" + variant)
        with Session(engine) as s:
            p = s.get(Project, pid)
            old = StringKey(project_id=pid, namespace="app", name="secret", is_hidden=True)
            s.add(old)
            s.commit()
            data = b"secret = confidential text\n"
            bridge.save_template(p, "app", "properties", data)
            if variant == "rename":
                old.name = "internal"
            else:
                old.deleted_at = datetime.utcnow()
            s.add(old)
            s.commit()
            s.add(StringKey(project_id=pid, namespace="app", name="secret"))
            s.commit()
            assert bridge.template_names_hidden_key(s, p, "app", data, "properties")
            bridge.save_template(p, "app", "properties", b"secret = public text\n")
            assert not bridge.template_names_hidden_key(
                s, p, "app", b"secret = public text\n", "properties"
            )


def test_1577_escalation_bounded_before_crop():
    from PIL import Image

    from app import config
    from app.services import image_localization as images

    data = io.BytesIO()
    Image.new("RGB", (1200, 1200)).save(data, format="PNG")
    regions = [{"confidence": 0, "bbox_axis_aligned": [0, 0, 1200, 1200]} for _ in range(100)]
    calls = []

    def vision(data, *args):
        assert max(Image.open(io.BytesIO(data)).size) <= 1024
        calls.append(1)
        return "text"

    with (
        patch.object(images, "_vision_live", return_value=True),
        patch.object(images, "_guarded_vision_call", vision),
    ):
        images.escalate_recognition(data.getvalue(), regions, "mock")
        assert len(calls) == 10
    with (
        patch.object(images, "_vision_live", return_value=True),
        patch.object(spend, "would_block", return_value=(True, 1, 1)),
        patch.object(images, "open_raster", side_effect=AssertionError("crop after refusal")),
    ):
        images.escalate_recognition(data.getvalue(), [{"confidence": 0}], "mock")
    from PIL.PngImagePlugin import PngInfo

    info = PngInfo()
    info.add_text("loc_tms_regions", '[{"text": "Hi", "bbox": [0, 0, 50, 20], "confidence": 0}]')
    sidecar = io.BytesIO()
    Image.new("RGB", (100, 100)).save(sidecar, format="PNG", pnginfo=info)
    assert images.MockDetector().detect(sidecar.getvalue())[0]["confidence"] == 0
    with patch.object(config, "IS_TEST", False):
        # outside test mode the uploaded sidecar cannot ask for escalation
        found = images.MockDetector().detect(sidecar.getvalue())
        assert found and found[0]["confidence"] >= images.VLM_CONFIDENCE_THRESHOLD


def test_1587_foreign_warmup_never_dials():
    from app.services import access, ai_optout, engines, model_warmup

    prof = types.SimpleNamespace(enabled=True, kind="local", model="model", org_id=2)
    with (
        patch.object(model_warmup, "_step_refs", return_value=[("engine:123", "model")]),
        patch.object(engines, "get_profile", return_value=prof),
        patch.object(access, "multi_org_active", return_value=True),
        ai_optout.scope(project_id=_project("warm1587")),
        patch.object(model_warmup, "_client", side_effect=AssertionError("foreign warmup dial")),
    ):
        assert model_warmup.collect_targets([object()]) == []
        assert model_warmup.start_for_run([object()]) is None


def test_1595_private_and_absent_dns_are_identical():

    from app.services import egress, providers_common, qe_jev

    judge = qe_jev.JevTarget(
        kind="jev_local",
        base_url="http://judge.example",
        key="",
        model="m",
        confidence_floor=None,
        meaning_floor=None,
        timeout_s=1,
        priced=False,
        provider_ref="engine:123",
        profile_id=123,
        tenant=True,
    )
    results = []
    try:
        for answers in (["10.0.0.1"], []):
            egress.set_test_resolver(lambda host, answers=answers: answers)
            with providers_common.tenant_egress(True):
                try:
                    providers_common.local_engine_client_kwargs(judge.base_url, timeout=1)
                    raise AssertionError("DNS target accepted")
                except egress.EgressBlocked as exc:
                    assert str(exc) == "Tenant engine target refused."
            trace = {}
            results.append(
                (
                    qe_jev.score_segment("hello", "bonjour", "en", "fr", judge=judge, trace=trace),
                    trace,
                )
            )
        assert results[0] == results[1], results
        # dial time (a rebinding name): no answer and a private answer give one error
        dial = []
        for answers in (["10.0.0.1"], []):
            backend = egress._PeerCheckedBackend(
                None, "engine_tenant", egress.EgressBlocked, resolver=lambda h, a=answers: a
            )
            try:
                backend._pinned_connect("judge.example", 80)
                raise AssertionError("dial accepted")
            except Exception as exc:
                dial.append((type(exc), str(exc)))
        assert dial[0] == dial[1] == (egress.EgressBlocked, "Tenant engine target refused."), dial
    finally:
        egress.set_test_resolver(None)


def test_1598_author_and_assist_reserve_department():
    from app.services import assist_settings_keys_registered as assist
    from app.services import egress, providers
    from app.services import setup_author_part2 as author

    actor = "author1598@example.test"
    _dept_user(actor, "author1598", 1000, 1000)
    with patch.object(providers, "run_completion", side_effect=AssertionError("provider past cap")):
        try:
            author._author_json("mock", "system", "prompt", actor=actor)
            raise AssertionError("author not refused")
        except author.SetupAuthorError as exc:
            assert exc.status == 429
        token = egress.CALLER_ACTOR.set(actor)
        try:
            try:
                assist._complete("system", "prompt", provider="mock", tap_origin="test")
                raise AssertionError("assist not refused")
            except assist.AssistError as exc:
                assert exc.status == 429
        finally:
            egress.CALLER_ACTOR.reset(token)
    actor = "success1598@example.test"
    _dept_user(actor, "success1598", 100000, 0)

    def completion(*args, **kwargs):
        spend.record_usage("openai", "gpt-4o", {"input_tokens": 20000, "output_tokens": 20000})
        return {"text": "{}", "error": None}

    with patch.object(providers, "run_completion", completion):
        assert author._author_json("mock", "system", "prompt", actor=actor) == {}
    with Session(engine) as s:
        assert budgets.spend_this_month(s, "success1598") >= 40000


def test_1614_editor_settles_all_attempts():
    from app.web.documents import _editor_ai_settle

    jid = jobs.reserve_editor_call("text", None, "alternates")
    with spend.cost_scope() as sink:
        sink.add(1, {"input_tokens": 40000, "output_tokens": 30000})
        sink.add(0.1, {"input_tokens": 40000, "output_tokens": 60})
        _editor_ai_settle(
            jid, {"tokens_in": 40000, "tokens_out": 60, "cost_usd": 1.1}, sink, "failed"
        )
    with Session(engine) as s:
        row = s.get(Job, jid)
        assert row.result["tokens_in"] == 80000 and row.result["tokens_out"] == 30060
    from app.kernel import translate
    from app.web.api_part2 import _translate_text_blocking

    actor = "text1614@example.test"
    _dept_user(actor, "text1614", 200000, 0)

    def complete(*args, **kwargs):
        spend.record_usage("openai", "gpt-4o", {"input_tokens": 40000, "output_tokens": 30000})
        spend.record_usage("openai", "gpt-4o", {"input_tokens": 40000, "output_tokens": 60})
        return {
            "text": "bonjour",
            "error": None,
            "provider_used": "openai",
            "cost_usd": 1.1,
            "usage": {"input_tokens": 40000, "output_tokens": 60},
        }

    ident = {
        "kind": "user",
        "actor": actor,
        "user": types.SimpleNamespace(department="text1614", org_id=None, customer_id=None),
    }
    with patch.object(translate, "translate_text_once", complete):
        assert (
            _translate_text_blocking(ident, {}, "hello", "en-US", "fr-FR", "mock", {}).status_code
            == 200
        )
    with Session(engine) as s:
        assert budgets.spend_this_month(s, "text1614") == 110060


def test_1615_glossary_refused_before_provider():
    from app.services import security
    from app.web import documents_document_level_context_o as web

    pid = _capped_project("glossary1615")
    did = _doc(pid)
    with (
        Session(engine) as s,
        patch.object(web, "_visibility_block", return_value=None),
        patch.object(security, "auth_required", return_value=False),
        patch.object(
            web.glossary, "build_from_text", side_effect=AssertionError("provider past cap")
        ),
    ):
        response = web.glossary_suggest(did, request(), s)
        assert response.status_code == 429


def test_1618_all_author_routes_admit():
    """The project author route takes an editor AI admission; the workflow author routes run as
    author jobs (this edition's background drafts), which take a bounded background-call slot
    or answer busy, and never run a second draft per person and kind."""
    import inspect

    from app.web import author_jobs, background_calls, deps, workflows
    from app.web import projects_project_rename_delete_sp as projects

    req = request()
    slots = [deps.editor_ai_admit(req), deps.editor_ai_admit(req)]
    assert all(slots)
    try:
        assert projects.author_project_json(request=req).status_code == 429
    finally:
        for slot in slots:
            slot.release()
    for fn in (
        workflows.author_step_prompt_json,
        workflows.author_step_prompt,
        workflows.workflow_author,
    ):
        src = inspect.getsource(fn)
        assert "_author_job_json(" in src or "_author_job_page(" in src, fn.__name__
    held = []
    while background_calls._SLOTS.acquire(blocking=False):
        held.append(1)
    try:
        try:
            author_jobs.start(
                "step_prompt",
                actor="busy1618@example.test",
                org_id=None,
                params={"workflow_id": 1},
                work=lambda _s: (200, {"ok": True}),
            )
        except author_jobs.Busy:
            pass
        else:
            raise AssertionError("an author job started with every background slot held")
    finally:
        for _ in held:
            background_calls._SLOTS.release()


def main():
    tests = [
        test_1537_failed_ingest_is_billed,
        test_1567_1625_parallel_ingest_and_connector_tokens,
        test_1538_template_identity_provenance,
        test_1577_escalation_bounded_before_crop,
        test_1587_foreign_warmup_never_dials,
        test_1595_private_and_absent_dns_are_identical,
        test_1598_author_and_assist_reserve_department,
        test_1614_editor_settles_all_attempts,
        test_1615_glossary_refused_before_provider,
        test_1618_all_author_routes_admit,
    ]
    for test in tests:
        test()
        RAN.add(test.__name__)
        print(test.__name__, "OK")
    assert {
        name
        for name, value in globals().items()
        if name.startswith("test_") and isinstance(value, types.FunctionType)
    } == RAN
    print("SEC LOCOS6 SPEND OK")


if __name__ == "__main__":
    main()
