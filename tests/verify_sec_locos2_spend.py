"""Security regressions, 2026-12 review, spend group (#823, #824,
#832, #837, #838, #841). Offline; throwaway LOC_TMS_DATA_DIR; ASCII-only prints.

  823  connector translate runs honour the project's monthly budget at the shared seam
       (translate_now, a direct per-kind translate, the connector_translate job), the
       synchronous door books its spend on a Job row the project meter counts, and image
       translation checks the project budget too.
  824  an SDLTM whose cells all share ONE overflow chain is refused once the segment data
       read exceeds the file's own size (no unbounded read or retained text).
  837  a kept Idempotency-Key answer replays only to a key with the same scopes, and
       GET /api/jobs/{id} withholds an api_task response from a narrower key.
  838  MCP manage_install action=jev_try goes through the dispatcher's plan_id binding and
       the human-approval mode like every spend tool.
  841  root-level keyfiles stay ignored by git (the history finding itself is an owner check).

Run directly (python tests/verify_sec_locos2_spend.py) or through test_verify_suites.py.
Final line: "SEC LOCOS2 SPEND OK".
"""

import asyncio
import contextlib
import json
import os
import struct
import sys
import types
from datetime import datetime
from unittest.mock import patch

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos2_spend_")

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.db import engine, init_db
from app.main import app
from app.models import Connection, Document, Job, JobStatus, Project, Role
from app.services import apikeys, jobs, project_budgets, security, settings, spend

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


def _auth_on():
    settings.set_many({"security_auth_required": "1", "multi_org_enabled": "0"})
    settings.invalidate_cache()


def _auth_off():
    settings.set_many({"security_auth_required": "0", "multi_org_enabled": "0"})
    settings.invalidate_cache()


def _project(name):
    with Session(engine) as s:
        p = Project(name=name, source_locale="en-US")
        s.add(p)
        s.commit()
        s.refresh(p)
        return p.id


def _exhaust(pid, limit=1.0, spent=5.0):
    """A project budget of `limit` USD with `spent` USD of completed AI jobs this month."""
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


def _enforced(pid):
    with Session(engine) as s:
        return project_budgets.project_spend_this_month(s, pid)["enforced_usd"]


# --- 823 ---------------------------------------------------------------------------------
def test_823_connector_runs_honour_project_budget():
    _ran("test_823_connector_runs_honour_project_budget")
    from app.services import image_localization
    from app.services.connectors import store

    pid = _project("sec823-budget")
    _exhaust(pid)
    _ok(not project_budgets.project_check(pid)[0], "823 setup: budget must be used up")
    with Session(engine) as s:
        conn = Connection(kind="zendesk", name="z823", config={}, project_id=pid)
        s.add(conn)
        s.commit()
        s.refresh(conn)
        cid = conn.id
    calls = []

    def _no_egress(*a, **k):
        calls.append(a)
        raise RuntimeError("sentinel: the run reached the connector")

    with (
        patch.object(store, "build_fresh", _no_egress),
        patch.object(store, "pull_connection", _no_egress),
    ):
        ok, msg, summary = store.translate_now(cid, actor="sec823")
        _ok(ok and "budget" in msg and summary.get("skipped_archived"), f"823 translate_now: {msg}")
        ok, msg, _sum = store.zendesk_translate(cid, actor="sec823")
        _ok(ok and "budget" in msg, f"823 direct zendesk_translate: {msg}")
        job = jobs.run_sync("connector_translate", {"connection_id": cid, "actor": "scheduler"})
        res = job.result or {}
        _ok(
            job.status == JobStatus.COMPLETED and "budget" in str(res.get("message")),
            f"823 scheduler job: {job.status} {res}",
        )
        _ok(calls == [], f"823: no connector call may run over budget, got {len(calls)}")
        # Control: with room in the budget the same run does reach the connector.
        with Session(engine) as s:
            project_budgets.upsert_project_budget(s, pid, 1000.0)
        project_budgets.forget_budget_state(pid)
        with contextlib.suppress(RuntimeError):
            store.translate_now(cid, actor="sec823")
        _ok(calls, "823 control: an in-budget run must reach the connector")

    # The synchronous door books its spend on a connector_translate Job row.
    before = _enforced(pid)

    def _booked(cid_, actor="", transport=None):
        spend.record_external_usd(0.25)
        return True, "done", {"created": 1}

    with patch.object(store, "translate_now", _booked):
        ok, _msg, _s = jobs.translate_now_recorded(cid, actor="sec823")
    _ok(ok, "823 recorded run")
    after = _enforced(pid)
    _ok(abs(after - before - 0.25) < 1e-6, f"823 sync door spend metered: {before} -> {after}")

    # Image translation checks the project budget before any engine call.
    _exhaust(pid, limit=1.0, spent=5000.0)
    with Session(engine) as s:
        doc = Document(project_id=pid, filename="i.png", fmt="image")
        s.add(doc)
        s.commit()
        s.refresh(doc)
        try:
            image_localization.translate_image(s, doc, "fr-FR", actor="sec823")
            _fail("823 image translate must refuse over the project budget")
        except image_localization.ImageLocalizationError as exc:
            _ok("budget" in str(exc), f"823 image refusal names the budget: {exc}")
    print("  823 connector seam + job + sync-door metering + image budget OK")


def _threshold_alerts(pid):
    from app.models import AuditLog

    with Session(engine) as s:
        rows = s.exec(select(AuditLog).where(AuditLog.action == "budget.threshold")).all()
    return [r for r in rows if f"project={pid} " in str(r.detail)]


def test_823_connector_skip_fires_threshold_alerts():
    _ran("test_823_connector_skip_fires_threshold_alerts")
    from app.services.connectors import store

    def _conn(pid):
        with Session(engine) as s:
            c = Connection(kind="zendesk", name=f"z823t{pid}", config={}, project_id=pid)
            s.add(c)
            s.commit()
            s.refresh(c)
            return c.id

    calls = []

    def _no_egress(*a, **k):
        calls.append(a)
        raise RuntimeError("sentinel: the run reached the connector")

    with (
        patch.object(store, "build_fresh", _no_egress),
        patch.object(store, "pull_connection", _no_egress),
    ):
        # 100 percent: the refused connector run is the crossing and alerts.
        p100 = _project("sec823-alert-100")
        _exhaust(p100, limit=1.0, spent=5.0)
        before = len(_threshold_alerts(p100))
        store.translate_now(_conn(p100), actor="sec823")
        got = _threshold_alerts(p100)
        _ok(len(got) == before + 1, f"823 100% alert on the connector skip: {before} -> {len(got)}")
        # 80 percent: an allowed run alerts the 80 band before it starts.
        p80 = _project("sec823-alert-80")
        _exhaust(p80, limit=10.0, spent=8.5)
        _ok(project_budgets.project_check(p80)[0], "823 80% project is still allowed")
        before = len(_threshold_alerts(p80))
        with contextlib.suppress(RuntimeError):
            store.translate_now(_conn(p80), actor="sec823")
        got = _threshold_alerts(p80)
        _ok(len(got) == before + 1, f"823 80% alert on an allowed connector run: {len(got)}")
    print("  823 connector budget skip and allowed runs fire the 80/100 alerts OK")


# --- 824 ---------------------------------------------------------------------------------
_PAGE = 512


def _varint(v):
    if v < 0x80:
        return bytes([v])
    out = [v & 0x7F]
    v >>= 7
    while v:
        out.append((v & 0x7F) | 0x80)
        v >>= 7
    return bytes(reversed(out))


def _record(values):
    types_, body = b"", b""
    for v in values:
        if v is None:
            types_ += _varint(0)
        elif isinstance(v, int):
            types_ += _varint(1)
            body += struct.pack(">b", v)
        else:
            b = v.encode("utf-8")
            types_ += _varint(2 * len(b) + 13)
            body += b
    hlen = len(types_) + 1
    if hlen >= 0x80:
        hlen = len(types_) + 2
    return _varint(hlen) + types_ + body


def _local_size(p):
    x, m = _PAGE - 35, ((_PAGE - 12) * 32 // 255) - 23
    if p <= x:
        return p
    k = m + ((p - m) % (_PAGE - 4))
    return k if k <= x else m


def _btree_page(kind, cells, *, offset=0, right=0):
    page = bytearray(_PAGE)
    hdr = 12 if kind == 0x05 else 8
    end, ptrs = _PAGE, []
    for c in cells:
        end -= len(c)
        page[end : end + len(c)] = c
        ptrs.append(end)
    page[offset] = kind
    struct.pack_into(">HHHB", page, offset + 1, 0, len(cells), end, 0)
    if kind == 0x05:
        struct.pack_into(">I", page, offset + 8, right)
    for i, p in enumerate(ptrs):
        struct.pack_into(">H", page, offset + hdr + 2 * i, p)
    return bytes(page)


def _shared_chain_sdltm(src_seg, tgt_seg, rows):
    """A hand-built SQLite file: every translation_units cell declares the same large
    payload and points at the SAME overflow chain (SQLite does not check chain ownership)."""
    while True:
        payload = _record([None, src_seg, tgt_seg])
        local = _local_size(len(payload))
        if local < 60:
            break
        tgt_seg += " "
    tail = payload[local:]
    chain_pages = -(-len(tail) // (_PAGE - 4))
    per_leaf = 9
    leaves = -(-rows // per_leaf)
    first_leaf, first_chain = 3, 3 + leaves
    leaf_pages, keys, rid = [], [], 0
    for _ in range(leaves):
        cells = []
        for _ in range(min(per_leaf, rows - rid)):
            rid += 1
            cells.append(
                _varint(len(payload))
                + _varint(rid)
                + payload[:local]
                + struct.pack(">I", first_chain)
            )
        leaf_pages.append(_btree_page(0x0D, cells))
        keys.append(rid)
    icells = [struct.pack(">I", first_leaf + i) + _varint(keys[i]) for i in range(leaves - 1)]
    root = _btree_page(0x05, icells, right=first_leaf + leaves - 1)
    chain = []
    for i in range(chain_pages):
        part = tail[i * (_PAGE - 4) : (i + 1) * (_PAGE - 4)]
        nxt = first_chain + i + 1 if i + 1 < chain_pages else 0
        pg = struct.pack(">I", nxt) + part
        chain.append(pg + b"\x00" * (_PAGE - len(pg)))
    sql = (
        "CREATE TABLE translation_units(id INTEGER PRIMARY KEY, source_segment TEXT, "
        "target_segment TEXT)"
    )
    mrec = _record(["table", "translation_units", "translation_units", 2, sql])
    page1 = bytearray(_btree_page(0x0D, [_varint(len(mrec)) + _varint(1) + mrec], offset=100))
    hdr = bytearray(100)
    hdr[0:16] = b"SQLite format 3\x00"
    struct.pack_into(">H", hdr, 16, _PAGE)
    hdr[18:24] = bytes([1, 1, 0, 64, 32, 32])
    for off, val in ((24, 1), (28, first_chain + chain_pages - 1), (40, 1), (44, 4), (56, 1)):
        struct.pack_into(">I", hdr, off, val)
    struct.pack_into(">I", hdr, 92, 1)
    struct.pack_into(">I", hdr, 96, 3045000)
    page1[0:100] = hdr
    return bytes(page1) + root + b"".join(leaf_pages) + b"".join(chain)


def _seg(text, culture):
    return (
        '<?xml version="1.0" encoding="utf-16"?><Segment><Elements><Text><Value>'
        f"{text}</Value></Text></Elements><CultureName>{culture}</CultureName></Segment>"
    )


def test_824_sdltm_shared_overflow_chain_refused():
    _ran("test_824_sdltm_shared_overflow_chain_refused")
    from app.services import tm_sdltm

    data = _shared_chain_sdltm(_seg("a" * 20000, "en-US"), _seg("b" * 20000, "de-DE"), 300)
    _ok(len(data) < 100_000, f"824 fixture is small: {len(data)}")
    try:
        res = tm_sdltm.read_sdltm_units(data)
        held = sum(len(u[2]) + len(u[3]) for u in res["units"])
        _fail(
            f"824 a {len(data)}-byte file must not yield {len(res['units'])} units / {held} chars"
        )
    except tm_sdltm.SdltmError as exc:
        _ok("more segment data than its own size" in str(exc), f"824 message: {exc}")
    # An honest file still reads (the same segments, stored once per row).
    import sqlite3
    import tempfile

    fd, path = tempfile.mkstemp(suffix=".sdltm")
    os.close(fd)
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE translation_units(id INTEGER PRIMARY KEY, source_segment TEXT, "
        "target_segment TEXT)"
    )
    for _ in range(3):
        con.execute(
            "INSERT INTO translation_units(source_segment, target_segment) VALUES (?, ?)",
            (_seg("a" * 2000, "en-US"), _seg("b" * 2000, "de-DE")),
        )
    con.commit()
    con.close()
    with open(path, "rb") as fh:
        honest = fh.read()
    os.unlink(path)
    res = tm_sdltm.read_sdltm_units(honest)
    _ok(len(res["units"]) == 3, f"824 honest file reads: {res['skipped_by_code']}")
    print("  824 shared overflow chain refused, honest file reads OK")


# --- 832 / 837 shared fixtures -----------------------------------------------------------
_USERS: dict = {}


def _user(role):
    if role not in _USERS:
        u = security.create_user(f"sec-{role}@x.com", role.title(), role, f"{role}-password-123")
        _USERS[role] = u
    return _USERS[role]


def _key(role, scopes):
    _row, raw = apikeys.create_key(_user(role).id, f"sec-{role}", scopes=scopes)
    return raw


# --- 837 ---------------------------------------------------------------------------------
def test_837_kept_answers_bound_to_key_scopes():
    _ran("test_837_kept_answers_bound_to_key_scopes")
    _auth_on()
    try:
        docs = {"X-Loc-Token": _key(Role.ADMIN, "api docs")}
        base = {"X-Loc-Token": _key(Role.ADMIN, "api")}
        files = {"file": ("hello.txt", b"Hello world.\n", "text/plain")}
        idem = {"Idempotency-Key": "sec837-idem-0001"}
        r = client.post("/api/documents", files=files, headers={**docs, **idem})
        _ok(r.status_code == 200, f"837 docs upload: {r.status_code} {r.text[:200]}")
        jid = int(r.headers["X-Loc-Job-Id"])
        r = client.post("/api/documents", files=files, headers=base)
        _ok(r.status_code == 403, f"837 control: base key refused by the route: {r.status_code}")
        r = client.post("/api/documents", files=files, headers={**base, **idem})
        _ok(
            r.status_code == 403 and r.headers.get("Idempotent-Replayed") is None,
            f"837 base key must not replay the docs answer: {r.status_code} {r.text[:200]}",
        )
        r = client.get(f"/api/jobs/{jid}", headers=base)
        res = (r.json() or {}).get("result") or {}
        _ok(
            r.status_code in (200, 404) and "response" not in res and "response_text" not in res,
            f"837 base key must not read the kept body: {r.status_code} {r.text[:300]}",
        )
        r = client.get(f"/api/jobs/{jid}", headers=docs)
        _ok(
            r.status_code == 200 and "response" in (r.json().get("result") or {}),
            f"837 the docs key still reads its own kept answer: {r.text[:300]}",
        )
        r = client.post("/api/documents", files=files, headers={**docs, **idem})
        _ok(
            r.status_code == 200 and r.headers.get("Idempotent-Replayed") == "true",
            f"837 same-scope replay still works: {r.status_code}",
        )
    finally:
        _auth_off()
    print("  837 replay + job status bound to the key's scopes OK")


def test_837_kept_answers_follow_project_visibility():
    _ran("test_837_kept_answers_follow_project_visibility")
    from app.services import access

    pid = _project("sec837-visibility")
    u = security.create_user("sec837-tr@x.com", "Tr", Role.TRANSLATOR, "translator-password-123")
    with Session(engine) as s:
        _ok(access.add_member(s, pid, u.email)[0], "837 add member")
    _row, raw = apikeys.create_key(u.id, "sec837", scopes="api docs")
    h = {"X-Loc-Token": raw}
    settings.set_many({"project_scoping": "1"})
    settings.invalidate_cache()
    _auth_on()
    try:
        files = {"file": ("v.txt", b"Visible text.\n", "text/plain")}
        data = {"project_id": str(pid)}
        idem = {"Idempotency-Key": "sec837-vis-0001"}
        r = client.post("/api/documents", files=files, data=data, headers={**h, **idem})
        _ok(r.status_code == 200, f"837 member upload: {r.status_code} {r.text[:200]}")
        jid = int(r.headers["X-Loc-Job-Id"])
        with Session(engine) as s:
            payload = s.get(Job, jid).payload or {}
        _ok(
            pid in (payload.get("touched_projects") or []),
            f"837 touched project recorded: {payload}",
        )
        r = client.post("/api/documents", files=files, data=data, headers={**h, **idem})
        _ok(r.headers.get("Idempotent-Replayed") == "true", "837 member replay still works")
        with Session(engine) as s:
            _ok(access.remove_member(s, pid, u.id), "837 remove member")
        r = client.post("/api/documents", files=files, data=data, headers={**h, **idem})
        _ok(
            r.status_code == 404 and r.headers.get("Idempotent-Replayed") is None,
            f"837 removed member must not replay: {r.status_code} {r.text[:200]}",
        )
        r = client.get(f"/api/jobs/{jid}", headers=h)
        res = (r.json() or {}).get("result") or {}
        _ok(
            "response" not in res and "response_text" not in res,
            f"837 removed member must not read the kept body: {r.status_code} {r.text[:300]}",
        )
    finally:
        _auth_off()
        settings.set_many({"project_scoping": "0"})
        settings.invalidate_cache()
    print("  837 kept answers follow the caller's current project visibility OK")


# --- 838 ---------------------------------------------------------------------------------
def test_838_mcp_jev_try_plan_binding():
    _ran("test_838_mcp_jev_try_plan_binding")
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
        return {"ok": True, "verdict": "pass"}

    async def fake_get(client_, path, *a, **k):
        return {"ok": True}

    args = {
        "action": "jev_try",
        "engine_id": 7,
        "source": "Pay ten euros.",
        "target": "Zahlen Sie zehn Euro.",
        "source_locale": "en",
        "target_locale": "de",
    }

    def call(a):
        return asyncio.run(mcp_server.call_tool_unvalidated("manage_install", dict(a)))

    env = dict(os.environ)
    env.pop("LOC_STUDIO_MCP_HUMAN_CONFIRM", None)
    with (
        patch.dict(os.environ, env, clear=True),
        patch.object(mcp_server, "_client", lambda: Probe()),
        patch.object(mcp_server, "_post_json", fake_post),
        patch.object(mcp_server, "_get_json", fake_get),
    ):
        # A first call that is already confirmed, with no plan_id, sends nothing.
        try:
            call({**args, "confirm": ["jev_try"]})
            _fail("838 a confirmed jev_try without plan_id must be refused")
        except Exception as exc:
            _ok("plan_id" in str(exc), f"838 refusal names plan_id: {exc}")
        _ok(sent == [], f"838 nothing sent without a plan: {sent}")
        plan = json.loads(call(args))
        _ok(plan.get("plan") is True and plan.get("plan_id") and sent == [], f"838 plan: {plan}")
        # Changed arguments do not ride on the plan.
        try:
            call(
                {**args, "target": "other text", "confirm": ["jev_try"], "plan_id": plan["plan_id"]}
            )
            _fail("838 a changed argument must be refused")
        except Exception:
            pass
        _ok(sent == [], f"838 changed arguments sent nothing: {sent}")
        plan = json.loads(call(args))
        done = json.loads(call({**args, "confirm": ["jev_try"], "plan_id": plan["plan_id"]}))
        _ok(len(sent) == 1 and done.get("verdict") == "pass", f"838 planned try runs once: {sent}")
        # require mode: a client that cannot show an approval prompt never spends.
        os.environ["LOC_STUDIO_MCP_HUMAN_CONFIRM"] = "require"
        plan = json.loads(call(args))
        try:
            call({**args, "confirm": ["jev_try"], "plan_id": plan["plan_id"]})
            _fail("838 require mode must refuse a client that cannot elicit")
        except Exception as exc:
            _ok("approve" in str(exc), f"838 require refusal: {exc}")
        _ok(len(sent) == 1, f"838 require mode sent nothing: {sent}")
        # Other actions of the tool are untouched by the spend contract.
        out = call({"action": "get_config"})
        _ok("plan_id" not in out, f"838 get_config is not planned: {out[:200]}")
    print("  838 manage_install jev_try: plan_id binding + human approval OK")


# --- 841 ---------------------------------------------------------------------------------
def test_841_root_keyfiles_ignored():
    _ran("test_841_root_keyfiles_ignored")
    with open(os.path.join(_ROOT, ".gitignore"), encoding="utf-8") as fh:
        lines = {ln.strip() for ln in fh}
    for name in ("/.enc_key", "/.session_secret", "data/"):
        _ok(name in lines or name.lstrip("/") in lines, f"841 .gitignore must cover {name}")
    print("  841 root-level keyfiles stay git-ignored OK")


# --- 917 ---------------------------------------------------------------------------------
class _StopLaunch(Exception):
    pass


def _paused_run_917(context):
    from app.models import RunStatus, Workflow, WorkflowRun

    pid = _project("p917")
    with Session(engine) as s:
        doc = Document(project_id=pid, filename="v.txt", fmt="txt")
        wf = Workflow(name="wf917")
        s.add(doc)
        s.add(wf)
        s.commit()
        run = WorkflowRun(
            workflow_id=wf.id,
            document_id=doc.id,
            target_locale="es-ES",
            status=RunStatus.PAUSED,
            context=context,
        )
        s.add(run)
        s.commit()
        return run.id


def _resume_captures(context):
    """Resume a PAUSED run through resume_run_async with one changed segment and return
    the actors _capture_resume_edits was called with (the launch itself is stopped)."""
    from app.services import orchestrator

    run_id = _paused_run_917(context)
    view = {"segments": ["Hola Acme Cloud.", "Dos."], "segment_count": 2}
    calls = []
    seed = orchestrator.SEG_JOINER.join(["Hola Acme Rivalia.", "Dos."])
    with (
        patch.object(orchestrator, "paused_review", lambda _s, _r: view),
        patch.object(
            orchestrator,
            "_capture_resume_edits",
            lambda _s, _r, _b, _a, actor="": calls.append(actor),
        ),
        patch.object(orchestrator._db, "commit_launch", side_effect=_StopLaunch("stop")),
        Session(engine) as s,
        contextlib.suppress(_StopLaunch),
    ):
        orchestrator.resume_run_async(s, run_id, "es-ES", seed, actor="admin@example.com")
    return calls


def test_917_vendor_resume_not_captured_as_human_edit():
    _ran("test_917_vendor_resume_not_captured_as_human_edit")
    # Control: an operator resume of the same shape IS captured under the operator.
    human = _resume_captures(None)
    _ok(human == ["admin@example.com"], f"917 operator resume must capture: {human}")
    # A vendor-return resume (_resume_kind=vendor, set by vendor_return_common._resume_leg)
    # must write no RESUME_EDIT evidence under the admin who uploaded or polled it.
    vendor = _resume_captures({"_resume_kind": "vendor"})
    _ok(vendor == [], f"917 vendor return resume must not be captured: {vendor}")
    print("  917 vendor return resume writes no human resume-edit capture OK")


# --- 891 ---------------------------------------------------------------------------------
def test_891_project_budget_counts_inflight_work():
    _ran("test_891_project_budget_counts_inflight_work")
    from app.models import RunStatus, Segment, Workflow, WorkflowRun

    with Session(engine) as s:
        p = Project(name="p891", source_locale="en-US", default_provider="openai")
        s.add(p)
        s.commit()
        pid = p.id
        project_budgets.upsert_project_budget(s, pid, 0.05)
        doc = Document(project_id=pid, filename="d891.txt", fmt="txt")
        s.add(doc)
        s.commit()
        did = doc.id
    project_budgets.forget_budget_state(pid)
    ok0, _r, _m = project_budgets.project_check(pid)
    _ok(ok0, "891 an unspent project budget allows a submission")

    # A QUEUED translate job (no result, no stored cost yet) with ~$0.10 of stamped work.
    with Session(engine) as s:
        j = Job(
            kind="translate_document",
            payload={"document_id": did, "locale": "es-ES", "est_tokens": 100000},
            status=JobStatus.QUEUED,
        )
        s.add(j)
        s.commit()
        jid = j.id
    ok1, _r, msg = project_budgets.project_check(pid)
    _ok(not ok1, f"891 queued work above the remaining budget must refuse the next submit: {msg}")
    _ok(_enforced(pid) == 0.0, "891 the meter still shows booked spend only")

    # Once the job finishes with a booked cost under the cap, the estimate is replaced.
    with Session(engine) as s:
        j = s.get(Job, jid)
        j.status = JobStatus.COMPLETED
        j.cost_usd = 0.01
        j.finished_at = datetime.utcnow()
        s.add(j)
        s.commit()
    ok2, _r, _m = project_budgets.project_check(pid)
    _ok(ok2, "891 a finished job counts its booked cost, not the estimate")

    # A workflow run that has not booked a step cost yet counts its source estimate.
    with Session(engine) as s:
        s.add(Segment(document_id=did, target_locale="es-ES", source_text="x" * 400000))
        wf = Workflow(name="wf891")
        s.add(wf)
        s.commit()
        s.add(
            WorkflowRun(
                workflow_id=wf.id,
                document_id=did,
                target_locale="es-ES",
                status=RunStatus.RUNNING,
            )
        )
        s.commit()
    ok3, _r, msg = project_budgets.project_check(pid)
    _ok(not ok3, f"891 a running workflow run's unbooked work must count: {msg}")
    print("  891 project budget counts queued jobs and running workflow runs OK")


# --- 991 ---------------------------------------------------------------------------------
def test_991_translate_text_source_locale_gated():
    _ran("test_991_translate_text_source_locale_gated")
    from app.kernel import translate as _tr

    calls = []
    real = _tr.translate_text_once

    def _spy(*a, **k):
        calls.append(1)
        return real(*a, **k)

    _auth_on()
    try:
        h = {"X-Loc-Token": _key(Role.ADMIN, "api")}
        base = {"text": "Hello", "target_locale": "es-ES"}
        with patch.object(_tr, "translate_text_once", _spy):
            r = client.post(
                "/api/translate/text", json={**base, "source_locale": "x" * 100000}, headers=h
            )
            _ok(r.status_code == 400, f"991 huge source_locale: {r.status_code} {r.text[:200]}")
            _ok(len(r.text) < 1000, "991 the refusal does not echo the whole value")
            r = client.post(
                "/api/translate/text", json={**base, "source_locale": ["en"]}, headers=h
            )
            _ok(r.status_code == 422, f"991 non-string source_locale: {r.status_code}")
            _ok(not calls, "991 no engine call for a refused source_locale")
            r = client.post(
                "/api/translate/text", json={**base, "source_locale": "en-US"}, headers=h
            )
            _ok(r.status_code == 200, f"991 a catalog source_locale works: {r.text[:200]}")
    finally:
        _auth_off()
    print("  991 /api/translate/text source_locale type + catalog gate OK")


# --- 992 ---------------------------------------------------------------------------------
def test_992_translate_text_department_budget():
    _ran("test_992_translate_text_department_budget")
    from app.models import User
    from app.services import budgets

    u = security.create_user("dept992@x.com", "D992", Role.ADMIN, "dept992-password-123")
    with Session(engine) as s:
        row = s.get(User, u.id)
        row.department = "legal992"
        s.add(row)
        s.commit()
        budgets.upsert_budget(s, "legal992", 1_000_000)
    _row, raw = apikeys.create_key(u.id, "k992", scopes="api")
    h = {"X-Loc-Token": raw}
    body = {"text": "Hello there", "target_locale": "es-ES"}
    _auth_on()
    try:
        with Session(engine) as s:
            before = budgets.spend_this_month(s, "legal992")
        r = client.post("/api/translate/text", json=body, headers=h)
        _ok(r.status_code == 200, f"992 call under the cap: {r.status_code} {r.text[:200]}")
        with Session(engine) as s:
            after = budgets.spend_this_month(s, "legal992")
        _ok(after > before, f"992 the call is charged to the department: {before} -> {after}")
        with Session(engine) as s:
            budgets.upsert_budget(s, "legal992", 1)
        r = client.post("/api/translate/text", json=body, headers=h)
        _ok(r.status_code == 429, f"992 exhausted department: {r.status_code} {r.text[:200]}")
    finally:
        _auth_off()
    print("  992 /api/translate/text honours and charges the department token budget OK")


# --- 999 ---------------------------------------------------------------------------------
def test_999_editor_ai_honours_project_budget():
    _ran("test_999_editor_ai_honours_project_budget")
    from app.models import Segment
    from app.services import tag_llm_repair
    from app.web import documents as web_docs

    pid = _project("p999")
    with Session(engine) as s:
        doc = Document(project_id=pid, filename="d999.txt", fmt="txt")
        s.add(doc)
        s.commit()
        seg = Segment(
            document_id=doc.id, target_locale="es-ES", source_text="Hello world", target_text=""
        )
        s.add(seg)
        s.commit()
        sid = seg.id
    _exhaust(pid)
    calls = []
    _auth_off()
    settings.set_many({"tag_llm_repair_enabled": "1"})
    settings.invalidate_cache()
    with (
        patch.object(web_docs, "run_completion", lambda *a, **k: calls.append(1) or {"text": "[]"}),
        patch.object(
            tag_llm_repair,
            "repair_stored_segments",
            lambda *a, **k: calls.append(1) or {"segments": []},
        ),
    ):
        r = client.post(f"/segments/{sid}/alternates")
        _ok(r.status_code == 429, f"999 alternates on an exhausted budget: {r.status_code}")
        r = client.post(f"/segments/{sid}/tag-repair")
        _ok(
            r.status_code == 429,
            f"999 tag repair on an exhausted budget: {r.status_code} {r.text[:200]}",
        )
    _ok(not calls, f"999 no engine work on an exhausted budget: {calls}")
    print("  999 editor AI alternates + tag repair honour the project budget OK")


def test_999_editor_ai_spend_books_to_the_project_meter():
    """#999 leftover: alternates and tag repair spend lands on the project's meter."""
    _ran("test_999_editor_ai_spend_books_to_the_project_meter")
    from app.models import Segment
    from app.services import tag_llm_repair
    from app.web import documents as web_docs

    pid = _project("p999b")
    with Session(engine) as s:
        project_budgets.upsert_project_budget(s, pid, 100.0)
        doc = Document(project_id=pid, filename="d999b.txt", fmt="txt")
        s.add(doc)
        s.commit()
        seg = Segment(
            document_id=doc.id, target_locale="es-ES", source_text="Hello world", target_text=""
        )
        s.add(seg)
        s.commit()
        sid = seg.id
    project_budgets.forget_budget_state(pid)
    _auth_off()
    settings.set_many({"tag_llm_repair_enabled": "1"})
    settings.invalidate_cache()
    before = _enforced(pid)
    res = {"text": "[]", "usage": {"input_tokens": 30, "output_tokens": 20}, "cost_usd": 0.25}
    rep = {"segments": [], "cost_usd": 0.5, "tokens_in": 40, "tokens_out": 10}
    with (
        patch.object(web_docs, "run_completion", lambda *a, **k: res),
        patch.object(tag_llm_repair, "repair_stored_segments", lambda *a, **k: rep),
    ):
        r = client.post(f"/segments/{sid}/alternates")
        _ok(r.status_code == 200, f"999b alternates: {r.status_code} {r.text[:200]}")
        r = client.post(f"/segments/{sid}/tag-repair")
        _ok(r.status_code == 400, f"999b tag repair (nothing damaged): {r.status_code}")
    got = round(_enforced(pid) - before, 6)
    _ok(got == 0.75, f"999b the project meter books both editor AI calls: {got}")
    with Session(engine) as s:
        rows = [
            j
            for j in s.exec(select(Job).where(Job.kind == "translate_document")).all()
            if (j.payload or {}).get("editor_ai")
        ]
    _ok(
        sorted(j.status for j in rows) == [JobStatus.COMPLETED, JobStatus.COMPLETED],
        f"999b both reservations settle: {[(j.status, j.result) for j in rows]}",
    )
    print("  999 editor AI alternates + tag repair spend books to the project meter OK")


# --- 981 (MCP half) ----------------------------------------------------------------------
def test_981_mcp_quote_approval_pins_the_planned_quote():
    _ran("test_981_mcp_quote_approval_pins_the_planned_quote")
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
        return {"ok": True, "approved": True}

    async def fake_leg(client_, did):
        return {"status": "quoted", "quoted_cost_usd": 100.0, "target_locale": "es-ES"}

    def call(a):
        return asyncio.run(mcp_server.call_tool_unvalidated("vendor_approve_quote", dict(a)))

    env = dict(os.environ)
    env.pop("LOC_STUDIO_MCP_HUMAN_CONFIRM", None)
    with (
        patch.dict(os.environ, env, clear=True),
        patch.object(mcp_server, "_client", lambda: Probe()),
        patch.object(mcp_server, "_post_json", fake_post),
        patch.object(mcp_server, "_dispatch_leg_by_id", fake_leg),
    ):
        plan = json.loads(call({"did": 5}))
        _ok(plan.get("plan") is True and not sent, f"981 plan sends nothing: {plan}")
        call({"did": 5, "confirm": True, "plan_id": plan["plan_id"]})
    _ok(len(sent) == 1, f"981 the confirmed call posts once: {sent}")
    _ok(
        sent[0][1].get("expected_quoted_cost_usd") == 100.0,
        f"981 the confirmed call carries the quote the plan showed: {sent}",
    )
    print("  981 MCP vendor_approve_quote confirms only the quote its plan showed OK")


# --- 1017 --------------------------------------------------------------------------------
def test_1017_mcp_caps_only_lower():
    _ran("test_1017_mcp_caps_only_lower")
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
        if path == "/api/budgets":
            return {"ok": True, "budgets": [{"department": "Legal", "monthly_token_limit": 1000}]}
        if path == "/api/admin/config":
            return {"ok": True, "settings": {"spend_cap_usd": "25"}}
        return {"ok": True}

    def call(tool, a):
        return asyncio.run(mcp_server.call_tool_unvalidated(tool, dict(a)))

    def refused(tool, a):
        try:
            call(tool, a)
        except Exception as exc:
            return "person" in str(exc)
        return False

    with (
        patch.object(mcp_server, "_client", lambda: Probe()),
        patch.object(mcp_server, "_post_json", fake_post),
        patch.object(mcp_server, "_get_json", fake_get),
    ):
        b = {"action": "set_budget", "department": "legal"}
        _ok(refused("manage_admin_ops", {**b, "monthly_limit": 0}), "1017 clear budget refused")
        _ok(refused("manage_admin_ops", {**b, "monthly_limit": 5000}), "1017 raise refused")
        _ok(not sent, f"1017 nothing posted: {sent}")
        call("manage_admin_ops", {**b, "monthly_limit": 500})
        call("manage_admin_ops", {**b, "department": "new-dept", "monthly_limit": 9000})
        _ok(len(sent) == 2, f"1017 lowering and a new cap go through: {sent}")
        sent.clear()
        c = {"action": "set_config"}
        for bad in ({"spend_cap_usd": "0"}, {"spend_cap_usd": "100"}, {"spend_period": "day"}):
            _ok(refused("manage_install", {**c, "settings": bad}), f"1017 {bad} refused")
        _ok(not sent, f"1017 nothing posted: {sent}")
        call("manage_install", {**c, "settings": {"spend_cap_usd": "10"}})
        _ok(len(sent) == 1, f"1017 lowering the install cap goes through: {sent}")
    print("  1017 MCP department budgets + install spend caps can only be lowered OK")


# --- 1019 --------------------------------------------------------------------------------
def test_1019_mcp_plan_bound_to_server_state():
    _ran("test_1019_mcp_plan_bound_to_server_state")
    sys.path.insert(0, os.path.join(_ROOT, "integrations", "mcp-server"))
    import server as mcp_server

    launched = []
    conn = {"id": 1, "name": "CMS A"}

    class Probe:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    async def fake_get(client_, path, *a, **k):
        return {
            "bound": True,
            "connection_id": conn["id"],
            "connection_name": conn["name"],
            "connection_kind": "wordpress",
            "run_cap_usd": 5,
        }

    async def fake_launch(client_, path, body, **k):
        launched.append(path)
        return {"ok": True, "job_id": 1}

    def call(a):
        return asyncio.run(mcp_server.call_tool_unvalidated("project_run", dict(a)))

    env = dict(os.environ)
    env.pop("LOC_STUDIO_MCP_HUMAN_CONFIRM", None)
    with (
        patch.dict(os.environ, env, clear=True),
        patch.object(mcp_server, "_client", lambda: Probe()),
        patch.object(mcp_server, "_get_json", fake_get),
        patch.object(mcp_server, "_launch", fake_launch),
    ):
        plan = json.loads(call({"project_id": 3}))
        # The agent unbinds and binds ANOTHER connection between the plan and the confirm.
        conn.update({"id": 2, "name": "CMS B"})
        try:
            call({"project_id": 3, "confirm": True, "plan_id": plan["plan_id"]})
            _fail("1019 a confirm after the connection changed must be refused")
        except Exception as exc:
            _ok("changed since the plan" in str(exc), f"1019 refusal: {exc}")
        _ok(not launched, f"1019 nothing launched: {launched}")
        plan = json.loads(call({"project_id": 3}))
        call({"project_id": 3, "confirm": True, "plan_id": plan["plan_id"]})
        _ok(len(launched) == 1, f"1019 an unchanged state runs once: {launched}")
    print("  1019 MCP project_run confirm is bound to the connection its plan showed OK")


def main():
    test_823_connector_runs_honour_project_budget()
    test_823_connector_skip_fires_threshold_alerts()
    test_824_sdltm_shared_overflow_chain_refused()
    test_837_kept_answers_bound_to_key_scopes()
    test_837_kept_answers_follow_project_visibility()
    test_838_mcp_jev_try_plan_binding()
    test_841_root_keyfiles_ignored()
    test_917_vendor_resume_not_captured_as_human_edit()
    test_891_project_budget_counts_inflight_work()
    test_991_translate_text_source_locale_gated()
    test_992_translate_text_department_budget()
    test_999_editor_ai_honours_project_budget()
    test_981_mcp_quote_approval_pins_the_planned_quote()
    test_1017_mcp_caps_only_lower()
    test_1019_mcp_plan_bound_to_server_state()
    test_999_editor_ai_spend_books_to_the_project_meter()
    defined = {
        n
        for n, v in globals().items()
        if n.startswith("test_") and isinstance(v, types.FunctionType)
    }
    missing = sorted(defined - set(_RAN))
    _ok(not missing, f"tests defined but not run: {missing}")
    print("SEC LOCOS2 SPEND OK")


if __name__ == "__main__":
    main()
