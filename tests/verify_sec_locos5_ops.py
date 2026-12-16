"""Security run 5, ops group: bounded outbound replies, worker-loss loops, glossary import cost,
internal DNS oracles and a few memory/thread caps.

Offline only. #1379 onward (the run-5 ops group). Each test fails on the
code before its fix and passes after.
"""

import gzip
import json
import os
import sys
import threading
import time
import traceback
import tracemalloc
from contextlib import contextmanager
from unittest.mock import patch

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos5_ops_")

import httpx

from app.db import init_db

_RAN: list[str] = []


def _gzip_reply(body: bytes, ctype="application/json", status=200):
    gz = gzip.compress(body, 9)
    # stream= (not content=): a raw wire body, which a mock Response would otherwise decode
    # eagerly in the handler.
    return lambda request: httpx.Response(
        status,
        headers={"content-encoding": "gzip", "content-type": ctype},
        stream=httpx.ByteStream(gz),
    )


def _drip_reply(chunks: int, gap: float, ctype="application/json"):
    def handler(request):
        def gen():
            for _ in range(chunks):
                time.sleep(gap)
                yield b" "
            yield b"{}"

        return httpx.Response(200, headers={"content-type": ctype}, stream=_Iter(gen()))

    return handler


class _Iter(httpx.SyncByteStream):
    def __init__(self, it):
        self._it = it

    def __iter__(self):
        yield from self._it


@contextmanager
def _resolver(fn):
    from app.services import egress

    old = egress._RESOLVER
    egress._RESOLVER = fn
    try:
        yield
    finally:
        egress._RESOLVER = old


@contextmanager
def _tenant_door():
    from app.services import access, settings

    tok = settings.REQUEST_DOOR.set(True)
    try:
        with patch.object(access, "multi_org_active", lambda: True):
            yield
    finally:
        settings.REQUEST_DOOR.reset(tok)


# ------------------------------------------------------------------ #1387 / #1393 engine replies


def _warm_profile(name):
    from app.services import engines

    return engines.create_profile(name, "local", base_url="http://127.0.0.1:9/v1")


def test_1387_warmup_reply_with_a_huge_json_graph_is_refused_before_parsing():
    from app.services import model_warmup

    prof = _warm_profile("sec5-warm-bomb")
    # About 1.2 MB of '{},' (well under the byte caps) gzips to a few KB.
    body = b'{"data":[' + b"{}," * 400_000 + b"{}]}"
    model_warmup._transport = httpx.MockTransport(_gzip_reply(body))
    try:
        with model_warmup._client(prof, "http://127.0.0.1:9") as c:
            try:
                c.get("/v1/models").json()
                raise AssertionError("a reply over the JSON token cap must be refused")
            except RuntimeError as exc:
                assert "JSON values" in str(exc), exc
        # The warm-up as a whole swallows it (best effort) and warms nothing.
        assert model_warmup.warm_targets([(prof.id, "m")]) == []
    finally:
        model_warmup._transport = None


def test_1387_warmup_has_a_total_deadline():
    from app.services import model_warmup
    from app.services.providers_common import ProviderStalled

    prof = _warm_profile("sec5-warm-drip")
    model_warmup._transport = httpx.MockTransport(_drip_reply(12, 0.1))
    try:
        with patch.object(model_warmup, "WARM_TOTAL_S", 0.4):
            t0 = time.perf_counter()
            with model_warmup._client(prof, "http://127.0.0.1:9") as c:
                try:
                    c.get("/v1/models").read()
                    raise AssertionError("a dripped reply must stop at the total deadline")
                except ProviderStalled:
                    pass
            assert time.perf_counter() - t0 < 1.0
    finally:
        model_warmup._transport = None


def test_1387_one_warmup_per_engine_and_a_global_cap():
    from app.models import StepType, WorkflowStep
    from app.services import model_warmup

    gate = threading.Event()
    prof = _warm_profile("sec5-warm-once")

    def handler(request):
        gate.wait(10)
        return httpx.Response(200, json={"data": []})

    model_warmup._transport = httpx.MockTransport(handler)
    steps = [
        WorkflowStep(
            workflow_id=1,
            name="s",
            step_type=StepType.LLM_AGENT,
            provider=f"engine:{prof.id}",
            model="m1",
        )
    ]
    try:
        first = model_warmup.start_for_run(steps, run_id=1)
        assert first is not None
        second = model_warmup.start_for_run(steps, run_id=2)
        assert second is None, "a second warm-up of the same engine must not start"
        others = [_warm_profile(f"sec5-warm-cap-{i}") for i in range(model_warmup.MAX_WARM_THREADS)]
        started = []
        for i, p in enumerate(others):
            st = [
                WorkflowStep(
                    workflow_id=1,
                    name="s",
                    step_type=StepType.LLM_AGENT,
                    provider=f"engine:{p.id}",
                    model="m1",
                )
            ]
            started.append(model_warmup.start_for_run(st, run_id=10 + i))
        assert sum(1 for t in started if t is not None) == model_warmup.MAX_WARM_THREADS - 1
        gate.set()
        for t in [first, *started]:
            if t is not None:
                t.join(10)
        assert not model_warmup._IN_FLIGHT
        # Slots are released: the engine warms again on the next run.
        again = model_warmup.start_for_run(steps, run_id=3)
        assert again is not None
        again.join(10)
    finally:
        gate.set()
        model_warmup._transport = None


def test_1393_model_list_is_capped_in_tokens_ids_and_time():
    from app.services import providers_common
    from app.services.providers_part2 import MODEL_LIST_MAX_IDS, local_list_models_result

    base = "http://127.0.0.1:9/v1"
    # A 32 MiB-class graph from a small gzip reply is refused before parsing.
    body = b'{"data":[' + b'{"id":"a"},' * 300_000 + b'{"id":"a"}]}'
    tracemalloc.start()
    t0 = time.perf_counter()
    out = local_list_models_result(base, "k", transport=httpx.MockTransport(_gzip_reply(body)))
    dt = time.perf_counter() - t0
    _cur, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert out == {"models": [], "blocked": False}, out
    assert peak < 40 * 1024 * 1024, f"peak {peak / 1e6:.0f} MB"
    assert dt < 3.0, dt
    # A long (but small-in-tokens) list returns at most MODEL_LIST_MAX_IDS ids.
    rows = [{"id": f"m{i}"} for i in range(MODEL_LIST_MAX_IDS + 500)]
    big = json.dumps({"data": rows}).encode()
    out = local_list_models_result(base, "k", transport=httpx.MockTransport(_gzip_reply(big)))
    assert len(out["models"]) == MODEL_LIST_MAX_IDS, len(out["models"])
    # The probe ceiling applies (not the 1800 s provider default).
    with patch.object(providers_common, "ENGINE_PROBE_TOTAL_S", 0.4):
        t0 = time.perf_counter()
        out = local_list_models_result(
            base, "k", transport=httpx.MockTransport(_drip_reply(12, 0.1))
        )
        assert time.perf_counter() - t0 < 1.0
    assert out.get("models") == [], out


def test_1393_event_stream_tokens_are_counted_per_event():
    from app.services.providers_common import BoundedReplyTransport, _engine_deadline

    def sse(events):
        body = b"".join(b"data: " + e + b"\n\n" for e in events)
        return lambda request: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=body
        )

    def read(handler, ctype_tokens, *, per_event=False):
        t = BoundedReplyTransport(
            httpx.MockTransport(handler),
            _engine_deadline(10),
            max_tokens=ctype_tokens,
            per_event=per_event,
        )
        with httpx.Client(transport=t, base_url="http://x") as c:
            return c.get("/s").read()

    small = [b'{"a":[1,2,3]}'] * 200  # 4 tokens each, 800 in all
    assert read(sse(small), 100, per_event=True)
    try:
        read(sse([b"[" + b"1," * 200 + b"1]"]), 100, per_event=True)
        raise AssertionError("one event over the token cap must be refused")
    except RuntimeError:
        pass
    # A plain JSON reply counts the whole body.
    try:
        read(lambda r: httpx.Response(200, json=[{"a": [1, 2]}] * 200), 100)
        raise AssertionError("a JSON reply over the token cap must be refused")
    except RuntimeError:
        pass


def test_1393_engine_probes_are_capped_per_org_and_install_wide():
    from app.services import engines, providers_common, settings
    from app.services.providers_part2 import local_list_models_result

    class _U:
        def __init__(self, org):
            self.org_id = org

    held = []
    gate = threading.Event()

    def hold(org):
        tok = settings.REQUEST_PRINCIPAL.set(lambda: _U(org))
        try:
            with providers_common.probe_slot():
                held.append(org)
                gate.wait(10)
        finally:
            settings.REQUEST_PRINCIPAL.reset(tok)

    threads = [threading.Thread(target=hold, args=(1,)) for _ in range(2)]
    for t in threads:
        t.start()
    while len(held) < 2:
        time.sleep(0.01)
    try:
        tok = settings.REQUEST_PRINCIPAL.set(lambda: _U(1))
        try:
            out = local_list_models_result(
                "http://127.0.0.1:9/v1",
                "k",
                transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"data": []})),
            )
            assert out.get("busy") is True and out["models"] == [], out
            prof = engines.create_profile(
                "sec5-probe-cap", "local", base_url="http://127.0.0.1:9/v1"
            )
            ok, msg = engines.test_profile(prof.id)
            assert ok is False and msg == providers_common.PROBE_BUSY, msg
        finally:
            settings.REQUEST_PRINCIPAL.reset(tok)
        # Another org still gets a slot (install-wide cap not reached).
        tok = settings.REQUEST_PRINCIPAL.set(lambda: _U(2))
        try:
            with providers_common.probe_slot(), providers_common.probe_slot():  # re-entrant
                pass
        finally:
            settings.REQUEST_PRINCIPAL.reset(tok)
        # The install-wide cap.
        with patch.object(providers_common, "PROBE_MAX_TOTAL", 2):
            try:
                with providers_common.probe_slot():
                    raise AssertionError("the install-wide probe cap must refuse")
            except providers_common.ProbeBusy:
                pass
    finally:
        gate.set()
        for t in threads:
            t.join(10)
    assert not providers_common._PROBE_BY_ORG


# ------------------------------------------------------------------ #1388 / #1461 notify


def _bomb_reply(mb=64):
    return _gzip_reply(b"\0" * (mb * 1024 * 1024), ctype="text/plain")


def test_1388_notify_send_never_decodes_the_reply_and_has_a_total_deadline():
    from app.services import egress, notify

    notify._TEST_TRANSPORT = httpx.MockTransport(_bomb_reply())
    try:
        with _resolver(lambda h: ["93.184.216.34"]):
            tracemalloc.start()
            resp = notify._post("https://hooks.example.com/x", b"{}", {})
            _cur, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
        assert resp.status_code == 200
        assert peak < 16 * 1024 * 1024, f"peak {peak / 1e6:.0f} MB"
        seen = {}
        real = egress.guarded_transport_kwargs

        def spy(*a, **k):
            seen["remaining"] = k.get("remaining")
            return real(*a, **k)

        with (
            patch.object(egress, "guarded_transport_kwargs", spy),
            _resolver(lambda h: ["93.184.216.34"]),
        ):
            notify._post("https://hooks.example.com/x", b"{}", {})
        assert seen.get("remaining") is not None, "the send must carry a total deadline"
        left = seen["remaining"]()
        assert 0 < left <= notify.SEND_TOTAL_S
    finally:
        notify._TEST_TRANSPORT = None


def test_1388_test_sends_are_capped_install_wide():
    from app.services import notify

    held = []
    try:
        while notify._TEST_SLOTS.acquire(blocking=False):
            held.append(1)
        assert len(held) == notify.TEST_CONCURRENCY

        class _Ch:
            id = 987654
            customer_id = None
            org_id = None
            last_test_at = last_test_ok = last_test_message = None

        class _S:
            def add(self, o):
                pass

            def commit(self):
                pass

        with (
            patch.object(notify, "outbound_enabled", lambda: True),
            patch.object(
                notify, "send_facts", lambda *a, **k: (_ for _ in ()).throw(AssertionError("sent"))
            ),
            patch.object(notify.audit, "log", lambda **k: None),
        ):
            out = notify.test_send(_S(), _Ch())
        assert out["ok"] is False and "try again" in out["message"], out
    finally:
        for _ in held:
            notify._TEST_SLOTS.release()


def test_1461_notify_unresolvable_destination_reads_like_a_blocked_one():
    from app.services import egress, notify

    refused = set()
    for answer in (["10.1.2.3"], ["169.254.169.254"], []):
        with _resolver(lambda h, a=answer: list(a)):
            try:
                notify.validate_url("webhook", "https://hook.corp.example/x")
                raise AssertionError(f"{answer} must be refused at save")
            except notify.NotifyError as exc:
                refused.add(str(exc))
    assert refused == {notify.REFUSED_TEXT}, refused

    # A name that stops resolving after save: the test send says the same as a blocked one.
    def nx(request):
        err = httpx.ConnectError("could not resolve", request=request)
        err.__cause__ = egress.ResolveFailed("could not resolve x for the pre-connect check")
        raise err

    notify._TEST_TRANSPORT = httpx.MockTransport(nx)
    try:
        with _resolver(lambda h: ["93.184.216.34"]):
            try:
                notify._post("https://hooks.example.com/x", b"{}", {})
                raise AssertionError("must raise")
            except notify.NotifyError as exc:
                assert REFUSED_IN(str(exc), notify.REFUSED_TEXT) and not exc.retryable, exc
    finally:
        notify._TEST_TRANSPORT = None


def REFUSED_IN(text, refused):
    return refused in text and "ConnectError" not in text


# ------------------------------------------------------------------ #1402 / #1480 vendors


def _vendor():
    from app.models import Vendor

    return Vendor(name="sec5 vendor", endpoint_url="https://vendor.example.com/intake", config={})


def test_1402_vendor_dispatch_and_notice_never_decode_the_reply():
    from app.services import vendor_dispatch_hub as hub

    v = _vendor()
    bomb1, bomb2 = httpx.MockTransport(_bomb_reply()), httpx.MockTransport(_bomb_reply())
    with _resolver(lambda h: ["93.184.216.34"]):
        tracemalloc.start()
        resp = hub._native_send(v, {"claim_token": "c"}, transport=bomb1)
        r2 = hub.post_signed_message(v, {"claim_token": "c"}, transport=bomb2)
        _cur, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
    assert resp.status_code == 200 and r2.status_code == 200
    assert peak < 16 * 1024 * 1024, f"peak {peak / 1e6:.0f} MB"


def test_1402_vendor_send_has_a_total_deadline():
    from app.services import egress
    from app.services import vendor_dispatch_hub as hub

    seen = {}
    real = egress.guarded_transport_kwargs

    def spy(*a, **k):
        seen["remaining"] = k.get("remaining")
        return real(*a, **k)

    with (
        patch.object(egress, "guarded_transport_kwargs", spy),
        _resolver(lambda h: ["93.184.216.34"]),
    ):
        hub._native_send(
            _vendor(),
            {"claim_token": "c"},
            transport=httpx.MockTransport(lambda r: httpx.Response(200)),
            timeout=7.0,
        )
    assert seen.get("remaining") is not None
    assert 0 < seen["remaining"]() <= 7.0


def test_1402_vendor_sweeps_stop_at_their_budget():
    from app.services import vendor_dispatch, vendor_return

    calls = []

    class _Leg:
        def __init__(self, i):
            self.id = i
            self.vendor_id = i

    with (
        patch.object(vendor_return, "VENDOR_SWEEP_BUDGET_S", -1.0),
        patch.object(vendor_return, "pollable_legs", lambda *a, **k: [_Leg(1), _Leg(2), _Leg(3)]),
        patch.object(vendor_return, "poll_leg", lambda *a, **k: calls.append(1)),
    ):
        out = vendor_return.poll_due_legs(None)
    assert out["polled"] == 0 and not calls, out
    import app.services.vendor_return_common as vrc

    with (
        patch.object(vrc, "VENDOR_SWEEP_BUDGET_S", -1.0),
        patch.object(vendor_dispatch, "due_retry_legs", lambda *a, **k: [_Leg(1), _Leg(2)]),
        patch.object(vendor_dispatch, "retry_leg", lambda *a, **k: calls.append(1)),
    ):
        out = vendor_dispatch.retry_due_legs(None)
    assert out["retried"] == 0 and not calls, out


def test_1402_vendor_retry_sweep_round_robins_vendors():
    from app.services import vendor_dispatch

    class _Leg:
        def __init__(self, i, v):
            self.id, self.vendor_id = i, v

    order = []
    legs = [_Leg(1, "slow"), _Leg(2, "slow"), _Leg(3, "slow"), _Leg(4, "a"), _Leg(5, "b")]
    with (
        patch.object(vendor_dispatch, "due_retry_legs", lambda *a, **k: legs),
        patch.object(
            vendor_dispatch, "retry_leg", lambda s, leg, **k: order.append(leg.id) or "retry_wait"
        ),
    ):
        vendor_dispatch.retry_due_legs(None)
    assert order == [1, 4, 5, 2, 3], order


def test_1402_shared_bounded_reply_client_caps_bytes_and_total_time():
    from app.services import egress, vendor_return

    with _resolver(lambda h: ["93.184.216.34"]):
        kw = egress.bounded_reply_kwargs(
            "vendor_return",
            total_s=10,
            max_bytes=256 * 1024,
            transport=httpx.MockTransport(_bomb_reply()),
        )
        with httpx.Client(**kw) as c:
            try:
                c.get("https://vendor.example.com/r").read()
                raise AssertionError("a gzip bomb must be refused under the byte cap")
            except egress.ReplyTooLarge:
                pass
        kw = egress.bounded_reply_kwargs(
            "vendor_return",
            total_s=0.4,
            max_bytes=256 * 1024,
            transport=httpx.MockTransport(_drip_reply(12, 0.1)),
        )
        t0 = time.perf_counter()
        with httpx.Client(**kw) as c:
            try:
                c.get("https://vendor.example.com/r").read()
                raise AssertionError("a dripped reply must stop at the total deadline")
            except httpx.ReadTimeout:
                pass
        assert time.perf_counter() - t0 < 1.0
    # The vendor poll reads through it, under POLL_TOTAL_S.
    with open(vendor_return.__file__, encoding="utf-8") as fh:
        src = fh.read()
    assert "bounded_reply_kwargs(" in src and "total_s=POLL_TOTAL_S" in src
    assert vendor_return.POLL_TOTAL_S <= 15.0


def test_1480_vendor_blocked_and_unresolvable_targets_read_and_end_the_same():
    from app.services import egress
    from app.services import vendor_dispatch_hub as hub
    from app.services.connectors.base import ConnectorError
    from app.services.vendor_dispatch_common import VENDOR_TARGET_REFUSED, sanitize_error

    def nx(request):
        err = httpx.ConnectError("could not resolve", request=request)
        err.__cause__ = egress.ResolveFailed(
            "could not resolve vendor.example.com for the pre-connect check: [Errno -2] "
            "Name or service not known"
        )
        raise err

    outcomes = set()
    with _resolver(lambda h: ["10.0.0.5"]):
        try:
            hub._native_send(_vendor(), {"claim_token": "c"}, transport=httpx.MockTransport(nx))
        except ConnectorError as exc:
            outcomes.add(("ConnectorError", str(exc)))
    with _resolver(lambda h: ["93.184.216.34"]):
        try:
            hub._native_send(_vendor(), {"claim_token": "c"}, transport=httpx.MockTransport(nx))
        except ConnectorError as exc:
            outcomes.add(("ConnectorError", str(exc)))
    assert outcomes == {("ConnectorError", VENDOR_TARGET_REFUSED)}, outcomes
    # Stored text collapses too.
    assert sanitize_error("Blocked target: 'x' resolves to a non-public address.") == (
        VENDOR_TARGET_REFUSED
    )
    assert sanitize_error("could not resolve h for the pre-connect check") == VENDOR_TARGET_REFUSED
    assert sanitize_error("dispatch to h returned HTTP 503") != VENDOR_TARGET_REFUSED


# ------------------------------------------------------------------ #1442 tenant engines


def test_1442_tenant_engine_nxdomain_refused_like_private_and_models_collapsed():
    from app.services import engines, providers_part2

    prof = engines.create_profile("sec5-1442", "local", base_url="http://127.0.0.1:9/v1")
    with _tenant_door():
        texts = set()
        for answer in (["10.9.8.7"], ["169.254.1.1"], []):
            with _resolver(lambda h, a=answer: list(a)):
                texts.add(engines.tenant_target_refused("http://llm.corp.example:8080/v1"))
        assert texts == {engines.TENANT_TARGET_REFUSED}, texts

        for res in (
            {"models": [], "blocked": False, "unreachable": True},
            {"models": [], "blocked": True, "error": "Blocked target: detail"},
        ):
            with (
                _resolver(lambda h: ["93.184.216.34"]),
                patch.object(
                    providers_part2, "local_list_models_result", lambda *a, r=res, **k: dict(r)
                ),
            ):
                out = engines.list_models(prof.id, "http://llm.example.com/v1")
            assert out == {"models": [], "blocked": True}, out


# ------------------------------------------------------------------ #1448 image fit cache


def test_1448_fit_cache_keys_hold_bounded_text():
    from app.services import image_localization as il

    il._fit_text_to_box_cached.cache_clear()
    tracemalloc.start()
    base = tracemalloc.get_traced_memory()[0]
    for i in range(6):
        text = (f"word{i} " * 200_000)[:1_000_000]
        il.fit_text_to_box(text, 200, 80)
        del text
    kept = tracemalloc.get_traced_memory()[0] - base
    tracemalloc.stop()
    il._fit_text_to_box_cached.cache_clear()
    assert kept < 2_000_000, f"the fit cache kept {kept / 1e6:.1f} MB of region text"


# ------------------------------------------------------------------ #1391 / #1515 worker loss


def _lost_job(kind, payload):
    from sqlmodel import Session

    from app.db import engine
    from app.models import Job, JobQueue, JobQueueState, JobStatus

    with Session(engine) as s:
        job = Job(kind=kind, status=JobStatus.QUEUED, payload=payload)
        s.add(job)
        s.commit()
        s.refresh(job)
        s.add(JobQueue(job_id=job.id, kind=kind, payload=payload, state=JobQueueState.PENDING))
        s.commit()
        return job.id


def _claim_then_die(jid):
    from datetime import datetime, timedelta

    from sqlmodel import Session, select

    from app.db import engine
    from app.models import Job, JobQueue, JobQueueState, JobStatus

    with Session(engine) as s:
        row = s.exec(
            select(JobQueue).where(JobQueue.job_id == jid, JobQueue.state == JobQueueState.PENDING)
        ).one()
        row.state = JobQueueState.RUNNING
        row.worker = "gone-host:1:x/loc-job-0"
        row.lease_expires_at = datetime.utcnow() - timedelta(minutes=5)
        j = s.get(Job, jid)
        j.status = JobStatus.RUNNING
        s.add(row)
        s.add(j)
        s.commit()


def _mark_running(jid):
    from datetime import datetime, timedelta

    from sqlmodel import Session, select

    from app.db import engine
    from app.models import JobQueue, JobQueueState

    with Session(engine) as s:
        row = s.exec(select(JobQueue).where(JobQueue.job_id == jid)).one()
        row.state = JobQueueState.RUNNING
        row.lease_expires_at = datetime.utcnow() + timedelta(minutes=5)
        s.add(row)
        s.commit()


def test_1515_requeue_keeps_the_worker_loss_streak():
    from sqlmodel import Session

    from app.db import engine
    from app.models import Job, JobStatus
    from app.ports import jobqueue
    from app.services import jobs

    jid = _lost_job("sec5_crashy", {})
    q = jobqueue.DbJobQueue()
    with patch.object(jobs, "ensure_workers", lambda *a, **k: None):
        for _ in range(jobqueue.MAX_WORKER_LOSSES - 1):
            _claim_then_die(jid)
            assert q.recover(at_boot=False) == 1
            # Between crashes the job is claimed and deferred (the #613 engine-cap requeue).
            _mark_running(jid)
            q.requeue(jid, delay=0, error="engine at its parallel-job cap")
        _claim_then_die(jid)
        assert q.recover(at_boot=False) == 0
    with Session(engine) as s:
        assert s.get(Job, jid).status == JobStatus.FAILED


def test_1391_lost_connector_automation_job_pauses_its_automation():
    from app.services import project_automation

    settled, paused = [], []

    class _Row:
        id = 4242
        project_id = 77

    jid = _lost_job("connector_translate", {"automation_id": 4242})

    real_get = project_automation.Session.get

    def fake_get(self, model, ident, *a, **k):
        if model is project_automation.ProjectAutomation and ident == 4242:
            return _Row()
        return real_get(self, model, ident, *a, **k)

    with (
        patch.object(project_automation.Session, "get", fake_get),
        patch.object(
            project_automation, "_settle", lambda aid, **k: settled.append((aid, k.get("ok")))
        ),
        patch.object(
            project_automation, "pause", lambda pid, **k: paused.append((pid, k.get("automatic")))
        ),
    ):
        from app.ports import jobqueue
        from app.services import jobs

        q = jobqueue.DbJobQueue()
        with patch.object(jobs, "ensure_workers", lambda *a, **k: None):
            for _ in range(jobqueue.MAX_WORKER_LOSSES):
                _claim_then_die(jid)
                q.recover(at_boot=False)
    assert settled == [(4242, False)], settled
    assert paused == [(77, True)], paused


# ------------------------------------------------------------------ #1379 / #1380 glossary import


def _glossary(name):
    from sqlmodel import Session

    from app.db import engine
    from app.models import Glossary, GlossaryPair

    with Session(engine) as s:
        g = Glossary(name=name)
        s.add(g)
        s.commit()
        s.refresh(g)
        s.add(GlossaryPair(glossary_id=g.id, source_locale="en", target_locale="fr"))
        s.commit()
        return g.id


def _import(gid, doc):
    from sqlmodel import Session

    from app.db import engine
    from app.services import glossary_concepts

    with Session(engine) as s:
        out = glossary_concepts.from_v1(s, gid, doc)
        s.commit()
        return out


def _homonym_doc(n, domain_tag):
    return {
        "schema": "glossary-concept/v1",
        "concepts": [
            {
                "homonym_group": "g",
                "domain": f"{domain_tag}{i}",
                "terms": [
                    {"locale": "en", "term": "bank", "status": "preferred"},
                    {"locale": "fr", "term": f"banque{i}", "status": "preferred"},
                ],
            }
            for i in range(n)
        ],
    }


def test_1379_homonym_bucket_reimport_is_linear():
    times = {}
    for n in (300, 600):
        gid = _glossary(f"sec5-1379-{n}")
        _import(gid, _homonym_doc(n, "a"))
        t0 = time.perf_counter()
        out = _import(gid, _homonym_doc(n, "b"))
        times[n] = time.perf_counter() - t0
        assert out["concepts_replaced"] == n, out
    assert times[600] < 3.2 * times[300] + 0.5, times


def test_1380_concept_terms_are_capped_and_target_pick_is_linear():
    from app.services import glossary_concepts_part5 as p5
    from app.services.glossary_concepts_common import ConceptError

    gid = _glossary("sec5-1380")
    too_many = {
        "schema": "glossary-concept/v1",
        "concepts": [
            {
                "terms": [
                    {"locale": "en" if i % 2 else "fr", "term": f"t{i}", "status": "preferred"}
                    for i in range(p5.MAX_CONCEPT_TERMS + 1)
                ]
            }
        ],
    }
    try:
        _import(gid, too_many)
        raise AssertionError("a concept over MAX_CONCEPT_TERMS must be refused")
    except ConceptError as exc:
        assert "terms" in str(exc)
    # At the cap, alternating source and target terms import in well under a second or two.
    at_cap = {
        "schema": "glossary-concept/v1",
        "concepts": [
            {
                "terms": [
                    {"locale": "en" if i % 2 else "fr", "term": f"t{i}", "status": "preferred"}
                    for i in range(p5.MAX_CONCEPT_TERMS)
                ]
            }
        ],
    }
    gid2 = _glossary("sec5-1380b")
    t0 = time.perf_counter()
    _import(gid2, at_cap)
    assert time.perf_counter() - t0 < 6.0


def test_1380_target_picker_matches_pick_target_term():
    from app.models import GlossaryTerm
    from app.services.glossary_concepts_common import _pick_target_term, _target_picker

    terms = [
        GlossaryTerm(id=1, concept_id=1, locale="fr", term="a", status="admitted"),
        GlossaryTerm(id=2, concept_id=1, locale="fr", term="b", status="preferred"),
        GlossaryTerm(id=3, concept_id=1, locale="", term="c", status="preferred"),
        GlossaryTerm(id=4, concept_id=1, locale="fr-CA", term="d", status="preferred"),
        GlossaryTerm(id=5, concept_id=1, locale="en", term="e", status="preferred"),
    ]
    for tl in ("fr", "fr-FR", "en", "de"):
        pick = _target_picker(terms, tl, source_locale="en")
        for ex in (None, 1, 2, 3, 4, 5, 99):
            want = _pick_target_term(terms, tl, exclude_id=ex, source_locale="en")
            assert pick(ex) is want, (tl, ex)


if __name__ == "__main__":
    init_db()
    failures = []
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        try:
            fn()
            _RAN.append(name)
            print(f"PASS {name}", flush=True)
        except Exception:
            _RAN.append(name)
            failures.append(name)
            print(f"FAIL {name}", flush=True)
            traceback.print_exc()
    assert not failures, f"failed cases: {failures}"
    missing = {n for n, _ in tests} - set(_RAN)
    assert not missing, f"tests that never ran: {missing}"
    print("SEC LOCOS5 OPS OK")
