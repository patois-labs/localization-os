"""Tenancy fixes from the 2026-12 security review, run 3 (offline, throwaway dir).

  [1031] (high) a private-lane marker pair (lane_of / lane_project_id) is never written
         through the connection config writers, admins included; a bind only adopts a lane
         of its own org that imports into no project or the binding one; preflight refuses a
         run connection of another project or org before it copies any credential.
  [1055] an org admin's GDPR erase of an account named by another org's address rewrites
         only its own org's rows: org B's customer contact, job JSON, invitation and
         attribution stay, and the banner counts only org A rows.
  [1058] a translate run whose document is deleted during an engine call stops; it never
         writes into (or feeds back from) another project's segments that reuse the ids.
  Lows: [1079 1168] Job.org_id stamped at the api_task insert, unstamped jobs pinned on a
  user move; [1104] department spend by the job's org; [1096] org delete takes its jobs and
  a reused org id reads no older audit rows; [1103] synthetic or disabled actors stamp no
  org; [1109] project delete takes its Ledger rows; [1110] content type delete takes its
  notify routes; [1112] customer delete retires its lenses; [1119] a snapshot of a reused
  project id reads as orphaned; [1134] hand-over history scoped by time and visibility;
  [1137] a foreign engine reads like a missing one; [1141] no install-wide spend figures for
  tenants; [1177] /metrics is a host read under multi-org.

Final line: "SEC LOCOS3 TENANCY OK".
"""

import functools
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos3_ten_")

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.db import engine, init_db
from app.main import app
from app.models import Connection, Customer, Organization, Project, ProjectAutomation, Role, User
from app.services import access, apikeys, security, settings
from app.services import project_automation as pa
from app.services.connectors import store as cstore

PW = "SecLocos3-Tenancy-Pass-2026-x"  # pregate: allow-secret throwaway fixture login
_TOKEN_B = "org-b-fixture-token"  # pregate: allow-secret fake fixture credential
ADMIN_A = "sec3ten-admin-a@example.com"
MGR_B = "sec3ten-mgr-b@example.com"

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
        org_a = Organization(name="Org A ten3")
        org_b = Organization(name="Org B ten3")
        s.add(org_a)
        s.add(org_b)
        s.commit()
        s.refresh(org_a)
        s.refresh(org_b)
        FIX["org_a"], FIX["org_b"] = org_a.id, org_b.id
    security.create_user(ADMIN_A, ADMIN_A, Role.ADMIN, PW, org_id=FIX["org_a"])
    security.create_user(MGR_B, MGR_B, Role.MANAGER, PW, org_id=FIX["org_b"])
    with Session(engine) as s:
        for key in ("a", "b"):
            org_id = FIX[f"org_{key}"]
            cust = Customer(name=f"Ten3 client {key}", org_id=org_id)
            s.add(cust)
            s.commit()
            s.refresh(cust)
            proj = Project(
                name=f"Ten3 proj {key}",
                customer_id=cust.id,
                org_id=org_id,
                source_locale="en-US",
                target_locales="fr-FR",
            )
            s.add(proj)
            s.commit()
            s.refresh(proj)
            FIX[f"cust_{key}"], FIX[f"proj_{key}"] = cust.id, proj.id
        uid = {u.email: u.id for u in s.exec(select(User)).all()}
    FIX["uid"] = uid
    _r, raw = apikeys.create_key(uid[ADMIN_A], "ten3-a", scopes="api docs admin")
    FIX["hdr_a"] = {"X-Loc-Token": raw}
    settings.set_many({"security_auth_required": "1"})
    settings.invalidate_cache()


@_ran
def test_1031_planted_lane_never_adopted():
    _set_gate(True)
    c = TestClient(app)
    # org B's organization-wide feeder holding org B's credential
    feeder = cstore.create(
        "airtable",
        "Org B feeder",
        {"base_id": "appB", "table": "T"},
        {"api_token": _TOKEN_B},
        actor=MGR_B,
        org_id=FIX["org_b"],
    )
    fb, pb, pa_ = feeder.id, FIX["proj_b"], FIX["proj_a"]
    # 1. an org A admin cannot plant the markers through /api create or update
    r = c.post(
        "/api/connectors",
        headers=FIX["hdr_a"],
        json={
            "kind": "airtable",
            "name": "R-plant",
            "config": {"base_id": "appA", "lane_of": fb, "lane_project_id": pb},
        },
    )
    assert r.status_code in (200, 201), (r.status_code, r.text[:300])
    with Session(engine) as s:
        rc = s.exec(select(Connection).where(Connection.name == "R-plant")).first()
        assert rc is not None and "lane_of" not in (rc.config or {}), rc.config
        rid = rc.id
    r = c.post(
        f"/api/connectors/{rid}/update",
        headers=FIX["hdr_a"],
        json={"config": {"lane_of": fb, "lane_project_id": pb, "lane_cred_sig": "x"}},
    )
    assert r.status_code == 200, (r.status_code, r.text[:300])
    cfg = cstore.get(rid).config or {}
    assert not {"lane_of", "lane_project_id", "lane_cred_sig"} & set(cfg), cfg
    # 2. a row planted before this fix (written straight to the DB) in org A, importing into
    #    org A's project, is not adopted by org B's bind
    with Session(engine) as s:
        rc = s.get(Connection, rid)
        rc.config = {**(rc.config or {}), "lane_of": fb, "lane_project_id": pb}
        rc.project_id = pa_
        rc.org_id = FIX["org_a"]
        s.add(rc)
        s.commit()
    v = pa.bind(pb, fb, actor=MGR_B, is_admin=False, org_id=FIX["org_b"])
    assert v["run_connection_id"] not in (rid, fb), v
    lane = cstore.get(v["run_connection_id"])
    assert lane.config["lane_of"] == fb and lane.config["lane_project_id"] == pb, lane.config
    assert lane.org_id == FIX["org_b"] and lane.project_id == pb
    assert cstore.dec_secret(lane.secret_enc) == {"api_token": _TOKEN_B}
    planted = cstore.get(rid)
    assert cstore.dec_secret(planted.secret_enc) != {"api_token": _TOKEN_B}
    assert planted.org_id == FIX["org_a"], "the planted row never takes org B's org"
    # 3. a binding that already points at such a row is refused before any credential copy
    with Session(engine) as s:
        row = s.exec(select(ProjectAutomation).where(ProjectAutomation.project_id == pb)).first()
        row.run_connection_id = rid
        s.add(row)
        s.commit()
        s.refresh(row)
        why = pa.preflight(s, row)
    assert "another project or organization" in why, why
    planted = cstore.get(rid)
    assert cstore.dec_secret(planted.secret_enc) != {"api_token": _TOKEN_B}, "no credential copy"
    assert planted.org_id == FIX["org_a"]
    try:
        pa.run_now(pb, actor=MGR_B)
    except pa.AutomationError as exc:
        assert exc.status == 409 if hasattr(exc, "status") else True
    else:
        raise AssertionError("run_now started on a foreign run connection")
    # the genuine lane still passes preflight
    with Session(engine) as s:
        row = s.exec(select(ProjectAutomation).where(ProjectAutomation.project_id == pb)).first()
        row.run_connection_id = lane.id
        s.add(row)
        s.commit()
        s.refresh(row)
        assert pa.preflight(s, row) == "", pa.preflight(s, row)
    _set_gate(False)
    print("  [1031] lane markers dropped for admins, foreign lane not adopted, preflight refuses")


@_ran
def test_1055_scoped_erase_stays_in_org():
    from datetime import datetime, timedelta

    from app.models import Invite, Job
    from app.services import gdpr_common

    _set_gate(True)
    addr = "contact-1055@orgb.test"
    with Session(engine) as s:
        cust_b = s.get(Customer, FIX["cust_b"])
        cust_b.settings = {**(cust_b.settings or {}), "primary_contact": addr}
        s.add(cust_b)
        proj_b = s.get(Project, FIX["proj_b"])
        proj_b.created_by = addr
        s.add(proj_b)
        job_b = Job(kind="note", payload={"actor": addr}, created_by=addr, org_id=FIX["org_b"])
        job_a = Job(kind="note", payload={"actor": addr}, created_by=addr, org_id=FIX["org_a"])
        inv_b = Invite(
            email=addr,
            token="t-1055",
            org_id=FIX["org_b"],
            expires_at=datetime.utcnow() + timedelta(days=3),
        )
        for row in (job_b, job_a, inv_b):
            s.add(row)
        s.commit()
        ids = (job_b.id, job_a.id, inv_b.id)
    # org A admin creates an account with that address in org A, then erases it
    security.create_user(addr, addr, Role.LINGUIST, PW, org_id=FIX["org_a"])
    with Session(engine) as s:
        uid = s.exec(select(User).where(User.email == addr)).first().id
    ok, msg = gdpr_common.erase_user(uid, ADMIN_A, caller_org_id=FIX["org_a"])
    assert ok, msg
    assert "customer_settings" not in msg and "invites" not in msg and "projects" not in msg, msg
    with Session(engine) as s:
        assert s.get(Customer, FIX["cust_b"]).settings["primary_contact"] == addr
        assert s.get(Project, FIX["proj_b"]).created_by == addr
        jb, ja, inv = s.get(Job, ids[0]), s.get(Job, ids[1]), s.get(Invite, ids[2])
        assert jb.payload["actor"] == addr and jb.created_by == addr, jb.payload
        assert inv.email == addr and inv.revoked_at is None, "org B's invitation untouched"
        # the caller's own org IS swept
        assert ja.payload["actor"] != addr and ja.created_by != addr, ja.payload
        assert s.get(User, uid).email != addr
    _set_gate(False)
    print("  [1055] a scoped erase leaves org B's contact, job, invite and attribution alone")


_GONE = {"armed": False, "victim": None}


def _delete_and_reuse(doc_id: int, n: int):
    """Delete the running document, then let another org's upload take the freed ids."""
    from app.models import Document, Segment

    with Session(engine) as s:
        for seg in s.exec(select(Segment).where(Segment.document_id == doc_id)).all():
            s.delete(seg)
        s.commit()
        s.delete(s.get(Document, doc_id))
        s.commit()
    with Session(engine) as s:
        vdoc = Document(project_id=FIX["proj_b"], filename="victim.txt", fmt="txt")
        s.add(vdoc)
        s.commit()
        s.refresh(vdoc)
        segs = [
            Segment(
                document_id=vdoc.id,
                target_locale="es-ES",
                order_index=i,
                source_text=f"ORG-B secret line {i}.",
                target_text=f"ORG-B own translation {i}.",
                status="approved",
            )
            for i in range(n)
        ]
        for seg in segs:
            s.add(seg)
        s.commit()
        _GONE["victim"] = (vdoc.id, [seg.id for seg in segs])


def _run_1058(feedback: bool):
    from app.models import Document, Segment, TransMode
    from app.services import translate
    from app.services.providers import register_provider
    from app.services.providers_common import Provider
    from app.services.translate_hub2 import DocumentGoneError

    seen = []

    class Slow(Provider):
        name = "sec3gone"

        def complete(self, prompt, system=None, task=None, payload=None, **kw):
            seen.append(prompt or "")
            if _GONE["armed"]:
                _GONE["armed"] = False
                _delete_and_reuse(_GONE["doc"], 4)
            return "ATTACKER-CONTROLLED OUTPUT"

    register_provider("sec3gone", Slow())
    with Session(engine) as s:
        proj = Project(
            name=f"Gone {feedback}",
            org_id=FIX["org_a"],
            source_locale="en-US",
            default_provider="sec3gone",
        )
        s.add(proj)
        s.commit()
        s.refresh(proj)
        doc = Document(project_id=proj.id, filename="a.txt", fmt="txt", mode=TransMode.SEGMENTED)
        s.add(doc)
        s.commit()
        s.refresh(doc)
        for i in range(4):
            s.add(
                Segment(
                    document_id=doc.id,
                    target_locale="es-ES",
                    order_index=i,
                    source_text=f"Org A line {i}.",
                    target_text="",
                    status="new",
                )
            )
        s.commit()
        _GONE.update(armed=True, doc=doc.id, victim=None)
        try:
            list(translate.pretranslate_stream(s, doc.id, "es-ES", adaptive_feedback=feedback))
        except DocumentGoneError:
            pass
        else:
            raise AssertionError("the run went on after its document was deleted")
    vdoc_id, vids = _GONE["victim"]
    with Session(engine) as s:
        for sid in vids:
            seg = s.get(Segment, sid)
            assert seg.document_id == vdoc_id
            assert seg.target_text.startswith("ORG-B own translation"), seg.target_text
            assert seg.status == "approved", seg.status
    assert not any("ORG-B secret" in p for p in seen), "victim text reached the engine"
    return vids


@_ran
def test_1058_deleted_document_run_stops():
    reused = []
    for feedback in (False, True):
        reused += _run_1058(feedback)
    print(f"  [1058] run stops on document delete; reused ids {reused} untouched (both paths)")


def _login(email):
    from tests._csrf import csrf_for

    c = TestClient(app, raise_server_exceptions=False)
    csrf_for(c)
    r = c.post(
        "/auth/login",
        data={"email": email, "password": PW, "next": "/"},
        follow_redirects=False,
    )
    assert r.status_code == 303, (email, r.status_code)
    csrf_for(c)
    return c


@_ran
def test_1079_1168_jobs_pinned_on_move():
    from app.models import Job
    from app.services import jobs
    from app.web import background_calls

    _set_gate(True)
    mover = "sec3ten-mover@example.com"
    security.create_user(mover, mover, Role.MANAGER, PW, org_id=FIX["org_a"])
    with Session(engine) as s:
        uid = s.exec(select(User).where(User.email == mover)).first().id
        legacy = Job(kind="connector_sync", payload={"connection_id": 999}, created_by=mover)
        s.add(legacy)
        s.commit()
        s.refresh(legacy)
        legacy_id = legacy.id
    # 1168: the api_task insert site stamps the org at insert
    api_jid = background_calls._insert(mover, "translate/text", "fp", None, False)
    with Session(engine) as s:
        assert s.get(Job, api_jid).org_id == FIX["org_a"]
        # 1079: a legacy NULL-org row follows the creator until the move pins it
        access.move_user_to_org(s, uid, FIX["org_b"])
    with Session(engine) as s:
        lj = s.get(Job, legacy_id)
        assert lj.org_id == FIX["org_a"], lj.org_id
        assert jobs.job_org_id(lj) == FIX["org_a"]
        assert jobs.job_org_id(s.get(Job, api_jid)) == FIX["org_a"]
    _set_gate(False)
    print(
        "  [1079 1168] api_task jobs stamped at insert; a move pins unstamped jobs to the old org"
    )


@_ran
def test_1104_department_budget_uses_job_org():
    from app.models import Job
    from app.services import budgets

    job = Job(kind="translate_document", created_by="moved@x.test", org_id=FIX["org_a"])
    user_org = {"moved@x.test": FIX["org_b"]}
    assert budgets._job_in_org(job, FIX["org_a"], user_org)
    assert not budgets._job_in_org(job, FIX["org_b"], user_org)
    legacy = Job(kind="translate_document", created_by="moved@x.test")
    assert budgets._job_in_org(legacy, FIX["org_b"], user_org), "legacy rows keep the fallback"
    print("  [1104] a stamped job counts on its own org's department budget, not the creator's")


@_ran
def test_1096_deleted_org_id_reuse():
    from app.models import Job
    from app.services import audit, jobs

    _set_gate(True)
    with Session(engine) as s:
        old = access.create_org(s, "Org gone ten3")
        oid = old.id
    audit.log(actor="system", action="sec3.old_org_row", target="x", org_id=oid)
    with Session(engine) as s:
        j = Job(kind="backfill_embeddings", created_by="system", org_id=oid)
        s.add(j)
        s.commit()
        jid = j.id
        access.delete_org(s, oid)
    with Session(engine) as s:
        assert s.get(Job, jid) is None, "the deleted org's stamped job is gone"
        import time as _t

        _t.sleep(0.01)
        new = access.create_org(s, "Org new ten3")
        # SQLite no longer reuses ids (AUTOINCREMENT since run 5): move the new org onto the
        # freed id so the reused-id read path stays covered.
        assert new.id != oid, (new.id, oid)
        s.connection().exec_driver_sql("UPDATE organization SET id = ? WHERE id = ?", (oid, new.id))
        s.commit()
    audit.log(actor="system", action="sec3.new_org_row", target="x", org_id=oid)
    acts = [r.action for r in audit.recent(org_id=oid)]
    assert "sec3.old_org_row" not in acts and "sec3.new_org_row" in acts, acts
    assert jobs.job_org_id(Job(kind="k", org_id=None, created_by="system")) is None
    _set_gate(False)
    print("  [1096] org delete takes its jobs; a reused org id reads none of the old audit rows")


@_ran
def test_1103_synthetic_actor_not_stamped():
    from app.services import audit

    _set_gate(True)
    with Session(engine) as s:
        s.add(
            User(
                email="ingest", name="ingest", role=Role.LINGUIST, active=True, org_id=FIX["org_b"]
            )
        )
        s.add(
            User(
                email="gone-1103@x.test",
                name="g",
                role=Role.LINGUIST,
                active=False,
                org_id=FIX["org_b"],
            )
        )
        s.commit()
    audit.log(actor="ingest", action="sec3.ingest_row", target="doc")
    audit.log(actor="gone-1103@x.test", action="sec3.inactive_row", target="doc")
    acts = [r.action for r in audit.recent(org_id=FIX["org_b"])]
    assert "sec3.ingest_row" not in acts and "sec3.inactive_row" not in acts, acts
    assert audit._actor_org_id(ADMIN_A) == FIX["org_a"], "a real active account still stamps"
    _set_gate(False)
    print("  [1103] synthetic and disabled actors stamp no org on audit rows")


@_ran
def test_1109_project_delete_takes_ledger():
    import uuid

    from app.models import TapAction, TapRun
    from app.services import content_projects

    with Session(engine) as s:
        p = Project(name="ten3 ledger", org_id=FIX["org_a"], customer_id=FIX["cust_a"])
        s.add(p)
        s.commit()
        s.refresh(p)
        aid = str(uuid.uuid4())
        s.add(TapAction(id=aid, project_id=p.id, customer_id=FIX["cust_a"], org_id=FIX["org_a"]))
        s.commit()
        s.add(TapRun(id=str(uuid.uuid4()), action_id=aid))
        s.commit()
        content_projects.delete_project(s, p.id, actor=ADMIN_A)
    with Session(engine) as s:
        assert s.get(TapAction, aid) is None
        assert not s.exec(select(TapRun).where(TapRun.action_id == aid)).all()
    print("  [1109] project delete removes its LLM Ledger envelopes and runs")


@_ran
def test_1110_content_type_delete_purges_routes():
    from app.models import NotifyRoute
    from app.services import content_types

    with Session(engine) as s:
        ct = content_types.create(s, "ten3 type", org_id=FIX["org_a"])
        s.add(NotifyRoute(org_id=FIX["org_a"], scope="content_type", scope_ref=str(ct.id)))
        s.commit()
        content_types.delete(s, ct.id)
        left = s.exec(
            select(NotifyRoute).where(
                NotifyRoute.scope == "content_type", NotifyRoute.scope_ref == str(ct.id)
            )
        ).all()
    assert not left, left
    print("  [1110] content type delete removes its notify routes")


@_ran
def test_1112_customer_delete_retires_lenses():
    from app.models import QualityLens
    from app.services import customers, quality_lens

    with Session(engine) as s:
        c = Customer(name="ten3 lens cust", org_id=FIX["org_a"])
        s.add(c)
        s.commit()
        s.refresh(c)
        cid = c.id
        lens = QualityLens(
            slug="ten3-own", title="ten3 own lens", org_id=FIX["org_a"], customer_id=cid
        )
        s.add(lens)
        s.commit()
        lid = lens.id
        customers.delete_customer(s, cid, actor=ADMIN_A)
    with Session(engine) as s:
        row = s.get(QualityLens, lid)
        assert row.customer_id == -cid and row.archived_at is not None, row
        seen = quality_lens.list_lenses(
            s, org_id=FIX["org_a"], customer_id=cid, include_archived=True
        )
        assert lid not in [x.id for x in seen]
    print("  [1112] customer delete archives its lenses into a tombstone ring")


@_ran
def test_1134_handover_history_scoped():
    from datetime import datetime, timedelta

    from app.models import AuditLog
    from app.services import audit

    with Session(engine) as s:
        q = Project(name="ten3 Q", org_id=FIX["org_b"])
        x = Project(name="ten3 X secret", org_id=FIX["org_b"])
        s.add(q)
        s.add(x)
        s.commit()
        s.refresh(q)
        s.refresh(x)
        qid, xid = q.id, x.id
    audit.log(
        actor="mgr@x.test",
        action="automation.claim_handed_over",
        target=f"project:{qid}",
        detail=f"to_project:{xid} pairs:2",
    )
    with Session(engine) as s:
        q = s.get(Project, qid)
        rows = pa._handover_history(s, q, 10, visible=lambda pid: pid != xid)
        assert rows and rows[0]["other_project_id"] is None, rows
        assert "ten3 X secret" not in rows[0]["message"], rows[0]["message"]
        rows = pa._handover_history(s, q, 10)
        assert "ten3 X secret" in rows[0]["message"]
        # an older row (written before Q existed: a deleted project's, id reused) is not shown
        q.created_at = datetime.utcnow() + timedelta(minutes=5)
        s.add(q)
        s.commit()
        s.refresh(q)
        assert pa._handover_history(s, q, 10) == []
        assert s.exec(select(AuditLog).where(AuditLog.target == f"project:{qid}")).first()
    print("  [1134] hand-over history: no rows older than the project, hidden peers unnamed")


@_ran
def test_1137_foreign_engine_reads_as_missing():
    from app.services import engines
    from app.web import api_cli_workflows_2 as wf2

    _set_gate(True)
    prof = engines.create_profile(
        "ten3-orgb-live",
        "local",
        base_url="http://127.0.0.1:9/v1",
        model="m",
        org_id=FIX["org_b"],
    )
    foreign, missing = f"engine:{prof.id}", "engine:987654"
    blk_f, blk_m = (
        wf2._mock_spend_block(foreign, FIX["org_a"]),
        wf2._mock_spend_block(missing, FIX["org_a"]),
    )
    assert blk_f is not None and blk_m is not None
    assert (blk_f.status_code, blk_f.body) == (blk_m.status_code, blk_m.body)
    assert wf2._mock_spend_block(foreign, FIX["org_b"]) is None, "own org: live"
    c = _login(ADMIN_A)
    rf = c.post("/setup-ai/test", data={"provider": foreign})
    rm = c.post("/setup-ai/test", data={"provider": missing})
    assert rf.status_code == rm.status_code, (rf.status_code, rm.status_code)
    if rf.status_code == 200:
        jf, jm = rf.json(), rm.json()
        jf.pop("provider"), jm.pop("provider")
        assert jf == jm and jf.get("live") is False, (jf, jm)
    _set_gate(False)
    print("  [1137] another org's live engine answers like a missing one on both doors")


@_ran
def test_1141_spend_meter_host_only():
    _set_gate(True)
    c = _login(ADMIN_A)
    for path, marker in (
        ("/jobs", "AI spend this month"),
        ("/routing", "spend-meter-figure"),
        ("/setup-ai", "spend-meter-figure"),
    ):
        r = c.get(path)
        assert r.status_code == 200, (path, r.status_code)
        assert marker not in r.text, path
    _set_gate(False)
    c = _login(ADMIN_A)
    r = c.get("/jobs")
    assert "AI spend this month" in r.text, "single tenant keeps the meter"
    print("  [1141] multi-org: no install-wide spend figures on /jobs, /routing, /setup-ai")


def main():
    _fixture()
    try:
        test_1031_planted_lane_never_adopted()
        test_1055_scoped_erase_stays_in_org()
        test_1058_deleted_document_run_stops()
        test_1079_1168_jobs_pinned_on_move()
        test_1104_department_budget_uses_job_org()
        test_1096_deleted_org_id_reuse()
        test_1103_synthetic_actor_not_stamped()
        test_1109_project_delete_takes_ledger()
        test_1110_content_type_delete_purges_routes()
        test_1112_customer_delete_retires_lenses()
        test_1134_handover_history_scoped()
        test_1137_foreign_engine_reads_as_missing()
        test_1141_spend_meter_host_only()
    finally:
        settings.set_many({"security_auth_required": "0", "multi_org_enabled": "0"})
        settings.invalidate_cache()
    defined = {n for n, v in globals().items() if n.startswith("test_") and callable(v)}
    assert defined == set(_RAN), sorted(defined ^ set(_RAN))
    print("SEC LOCOS3 TENANCY OK")


if __name__ == "__main__":
    main()
