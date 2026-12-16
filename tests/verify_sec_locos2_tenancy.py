"""Tenancy fixes from the 2026-12 security review, run 2 (offline, throwaway dir).

Under an ACTIVE multi-org gate an org-owned engine profile (its stored key and endpoint)
serves only its own org. Each case below let a caller in org A name org B's engine:<id>.
Every door now answers a foreign engine exactly like a missing one, and nothing reaches
org B's engine (a loopback stand-in counts every request).

  [1] #882 a saved project provider and a routing rule provider are ringed by the row's
      org (project create on /api and in the service; routing.create_rule).
  [2] #914 the context A/B door (/api/context/ab) and the A/B harness itself (context_ab,
      style_ab share the probe) refuse another org's engine like a dead one.
  [4] gate OFF: the same doors accept the engine as before.
  [5] (low) a project's segmentation override and a shared workflow's glossary pin are
      ringed by the project, whatever the caller passed.
  [6] (low) SQLite reuses ids: deleting a document or connection purges the jobs that name
      it; a project or customer delete purges its notification routes and mutes; an org
      delete revokes its invitations and removes its Ledger envelopes, and an invitation
      older than its org is never honoured.
  [7] (low) a job keeps the org stamped at submit (job.org_id) when its creator moves; the
      data export's Ledger leg is ringed by org; an org-less custom lens is hidden from other
      orgs.

Documented in: docs/architecture/tenancy-confinement.md
"""

import http.server
import logging
import os
import sys
import threading
from typing import ClassVar

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos2_ten_")

for _n in ("httpx", "httpcore"):
    logging.getLogger(_n).setLevel(logging.WARNING)

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.db import engine, init_db
from app.main import app
from app.models import Customer, Document, Organization, Project, Role, Segment, User
from app.services import access, apikeys, engines, routing, security, settings

PW = "SecLocos2-Tenancy-Pass-2026-x"  # pregate: allow-secret throwaway fixture login
ADMIN_A = "sec2ten-admin-a@example.com"
ADMIN_B = "sec2ten-admin-b@example.com"

FIX: dict = {}
RAN: list = []


class _Hits(http.server.BaseHTTPRequestHandler):
    log: ClassVar[list] = []

    def _answer(self):
        _Hits.log.append((self.command, self.path))
        body = b'{"choices":[{"message":{"content":"ORG-B-ENGINE-ANSWER"}}]}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _answer
    do_POST = _answer

    def log_message(self, *_a):
        return


def _fixture():
    init_db()
    with Session(engine) as s:
        org_a = Organization(name="Org A ten")
        org_b = Organization(name="Org B ten")
        s.add(org_a)
        s.add(org_b)
        s.commit()
        s.refresh(org_a)
        s.refresh(org_b)
        FIX["org_a"], FIX["org_b"] = org_a.id, org_b.id
    for email, org in ((ADMIN_A, FIX["org_a"]), (ADMIN_B, FIX["org_b"])):
        security.create_user(email, email, Role.ADMIN, PW, org_id=org)
    with Session(engine) as s:
        for key in ("a", "b"):
            org_id = FIX[f"org_{key}"]
            cust = Customer(name=f"Ten client {key}", org_id=org_id)
            s.add(cust)
            s.commit()
            s.refresh(cust)
            proj = Project(
                name=f"Ten proj {key}", customer_id=cust.id, org_id=org_id, source_locale="en-US"
            )
            s.add(proj)
            s.commit()
            s.refresh(proj)
            doc = Document(project_id=proj.id, filename=f"ten_{key}.md", fmt="md")
            s.add(doc)
            s.commit()
            s.refresh(doc)
            s.add(
                Segment(
                    document_id=doc.id,
                    target_locale="fr-FR",
                    source_text=f"ORG-{key.upper()}-CONFIDENTIAL sentence.",
                )
            )
            s.commit()
            FIX[f"cust_{key}"], FIX[f"proj_{key}"], FIX[f"doc_{key}"] = cust.id, proj.id, doc.id
        uid = {u.email: u.id for u in s.exec(select(User)).all()}
    _r, raw = apikeys.create_key(uid[ADMIN_A], "ten-a", scopes="api docs admin")
    FIX["hdr_a"] = {"X-Loc-Token": raw}
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Hits)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    FIX["srv"] = srv
    loop = f"http://127.0.0.1:{srv.server_address[1]}/v1"
    # Host-created (no request door): org B's engine, org A's engine, a shared one.
    FIX["eng_b"] = engines.create_profile(
        "ten-orgb-engine", "local", base_url=loop, model="m", org_id=FIX["org_b"]
    ).id
    FIX["eng_a"] = engines.create_profile(
        "ten-orga-engine", "local", base_url=loop, model="m", org_id=FIX["org_a"]
    ).id
    settings.set_many({"security_auth_required": "1", "remote_admin_enabled": "1"})


def _set_gate(on: bool):
    # THROWAWAY data dir only (init_env): multi-org is never enabled on a real install.
    assert "loctms_sec_locos2_ten_" in os.environ["LOC_TMS_DATA_DIR"]
    settings.set_many({"multi_org_enabled": "1" if on else "0"})
    assert access.multi_org_active() is on


FOREIGN = lambda: f"engine:{FIX['eng_b']}"  # noqa: E731
MISSING = "engine:999999"


def _same(answers: dict, code: int):
    """A foreign and a missing engine get byte-identical answers (ids masked)."""
    f, m = answers[FOREIGN()], answers[MISSING]
    assert f == m, answers
    assert f[0] == code, answers


def _mask(text: str, ref: str) -> str:
    return text.replace(ref, "REF").replace(ref.split(":")[1], "ID")


# --------------------------------------------------------------------------- #
def test_1_project_and_rule_provider_882():
    _set_gate(True)
    api = TestClient(app)
    hits = len(_Hits.log)
    answers = {}
    for ref in (FOREIGN(), MISSING):
        r = api.post(
            "/api/projects",
            headers=FIX["hdr_a"],
            json={
                "name": f"ten-p-{ref}",
                "targets": ["fr-FR"],
                "provider": ref,
                "customer_id": FIX["cust_a"],
            },
        )
        answers[ref] = (r.status_code, _mask(r.json().get("error", ""), ref))
    _same(answers, 400)
    assert "not an available engine" in answers[MISSING][1], answers
    with Session(engine) as s:
        rows = s.exec(select(Project).where(Project.default_provider == FOREIGN())).all()
        assert not rows, "a project was saved with another org's engine"
    # The service door directly (the CLI and template paths reach the same seam).
    from app.services import content_projects
    from app.services.pair_providers import PairProviderError

    with Session(engine) as s:
        a = s.get(User, security.get_by_email(ADMIN_A).id)
        try:
            content_projects.project_create(
                s, "ten-svc", target_locales="fr-FR", default_provider=FOREIGN(), creator=a
            )
        except PairProviderError as exc:
            assert "not an available engine" in str(exc), exc
        else:
            raise AssertionError("project_create stored another org's engine")
        # Org A's own engine still saves.
        p = content_projects.project_create(
            s,
            "ten-svc-own",
            target_locales="fr-FR",
            default_provider=f"engine:{FIX['eng_a']}",
            creator=a,
        )
        assert p is not None and p.org_id == FIX["org_a"]
    # Routing rule: the rule's org rings the provider.
    rules = {}
    with Session(engine) as s:
        for ref in (FOREIGN(), MISSING):
            try:
                routing.create_rule(s, provider=ref, match_ext="md", org_id=FIX["org_a"])
            except routing.RoutingRuleError as exc:
                rules[ref] = (400, _mask(str(exc), ref))
            else:
                rules[ref] = (200, "")
        _same(rules, 400)
        own = routing.create_rule(
            s, provider=f"engine:{FIX['eng_a']}", match_ext="md", org_id=FIX["org_a"]
        )
        assert own.provider == f"engine:{FIX['eng_a']}"
    assert len(_Hits.log) == hits, _Hits.log[hits:]
    print("  [1] #882 project and routing rule providers are ringed by the row's org")
    RAN.append("test_1_project_and_rule_provider_882")


def test_2_ab_doors_914():
    from app.services import context_ab

    _set_gate(True)
    api = TestClient(app)
    hits = len(_Hits.log)
    answers = {}
    for ref in (FOREIGN(), MISSING):
        r = api.post(
            "/api/context/ab",
            headers=FIX["hdr_a"],
            json={"document": FIX["doc_a"], "locale": "fr-FR", "provider": ref},
        )
        answers[ref] = (r.status_code, _mask(r.text, ref))
    _same(answers, 409)
    # The harness itself (the web doors and the CLI call it directly).
    with Session(engine) as s:
        doc = s.get(Document, FIX["doc_a"])
        msgs = {}
        for ref in (FOREIGN(), MISSING):
            try:
                context_ab.run_ab(s, doc, locale="fr-FR", provider=ref, max_segments=1)
            except context_ab.ABError as exc:
                msgs[ref] = (400, _mask(str(exc), ref))
            else:
                msgs[ref] = (200, "")
        _same(msgs, 400)
        assert "not live" in msgs[MISSING][1], msgs
    assert len(_Hits.log) == hits, ("an A/B reached org B's engine", _Hits.log[hits:])
    print("  [2] #914 the A/B door and harness answer a foreign engine like a dead one")
    RAN.append("test_2_ab_doors_914")


def test_4_gate_off_unchanged():
    _set_gate(False)
    with Session(engine) as s:
        routing.create_rule(s, provider=FOREIGN(), match_ext="md", org_id=None)
    engines.refuse_unavailable_ref(FOREIGN(), FIX["org_a"])
    engines.refuse_unavailable_ref(MISSING, FIX["org_a"])
    api = TestClient(app)
    r = api.post(
        "/api/projects",
        headers=FIX["hdr_a"],
        json={
            "name": "ten-gate-off",
            "targets": ["fr-FR"],
            "provider": FOREIGN(),
            "customer_id": FIX["cust_a"],
        },
    )
    assert r.status_code == 200, r.text[:300]
    print("  [4] gate off: the same doors behave as before")
    RAN.append("test_4_gate_off_unchanged")


def test_5_segmentation_and_glossary_rings():
    """Low: a project's segmentation override and a shared workflow's glossary pin are ringed
    by the project (org and customer) even when the caller passed no org."""
    from types import SimpleNamespace

    from app.models import Glossary, GlossaryPair, GlossaryStatus
    from app.services import orchestrator_part2, segmentation_profiles

    _set_gate(True)
    seg_b = segmentation_profiles.create_profile("ten-orgb-rules", org_id=FIX["org_b"]).id
    with Session(engine) as s:
        answers = {}
        for pid in (seg_b, 987654):
            try:
                segmentation_profiles.assign_to_project(s, FIX["proj_a"], str(pid))
            except segmentation_profiles.SegProfileError as exc:
                answers[pid] = str(exc).replace(str(pid), "ID")
        assert answers.get(seg_b) and answers[seg_b] == answers[987654], answers
        assert s.get(Project, FIX["proj_a"]).segmentation_profile_id is None
        # A glossary of another customer of the SAME org, pinned by a shared workflow step.
        other = Customer(name="Ten client a2", org_id=FIX["org_a"])
        s.add(other)
        s.commit()
        s.refresh(other)
        gids = {}
        for key, cust in (("foreign", other.id), ("own", FIX["cust_a"])):
            g = Glossary(
                name=f"ten-gl-{key}",
                status=GlossaryStatus.APPROVED,
                org_id=FIX["org_a"],
                customer_id=cust,
            )
            s.add(g)
            s.commit()
            s.refresh(g)
            s.add(GlossaryPair(glossary_id=g.id, source_locale="en-US", target_locale="fr-FR"))
            s.commit()
            gids[key] = g.id
        proj = s.get(Project, FIX["proj_a"])
        notes: list = []
        step = SimpleNamespace(glossary_id=gids["foreign"])
        got = orchestrator_part2._resolved_glossary_id(
            s, [step], "en-US", "fr-FR", None, notes, project=proj
        )
        assert got is None, "another customer's glossary was pinned into this project's run"
        assert notes and "ten-gl-foreign" not in notes[0], notes
        own = SimpleNamespace(glossary_id=gids["own"])
        got = orchestrator_part2._resolved_glossary_id(
            s, [step, own], "en-US", "fr-FR", None, None, project=proj
        )
        assert got == gids["own"], got
    print("  [5] segmentation override and workflow glossary pins are ringed by the project")
    RAN.append("test_5_segmentation_and_glossary_rings")


def test_6_deletes_take_their_dependents():
    """Low: SQLite reuses ids, so a deleted document, connection, project, customer or org
    takes the rows that name it by a bare id with it (jobs, notification routes, invitations,
    Ledger envelopes)."""
    from datetime import datetime, timedelta

    from app.models import (
        Connection,
        Invite,
        Job,
        JobQueue,
        NotifyRoute,
        TapAction,
        TapRun,
    )
    from app.services import content_project_rename_delete_sp, content_projects, customers
    from app.services.connectors import store_common_leaf
    from app.services.security_client_ip_one_authority_ import get_invite

    _set_gate(True)
    with Session(engine) as s:
        doc = Document(project_id=FIX["proj_a"], filename="ten_del.md", fmt="md")
        s.add(doc)
        conn = Connection(kind="airtable", name="ten-conn", org_id=FIX["org_a"])
        s.add(conn)
        s.commit()
        s.refresh(doc)
        s.refresh(conn)
        doc_id, cid = doc.id, conn.id
        j1 = Job(kind="translate_document", payload={"document_id": doc_id, "locale": "fr-FR"})
        j2 = Job(kind="translate_document", payload={"document_id": str(doc_id)})
        j3 = Job(kind="connector_translate", payload={"connection_id": cid})
        keep = Job(kind="translate_document", payload={"document_id": FIX["doc_a"]})
        for j in (j1, j2, j3, keep):
            s.add(j)
        s.commit()
        jids = [j1.id, j2.id, j3.id]
        keep_id = keep.id
        s.add(JobQueue(job_id=j1.id, kind="translate_document"))
        s.commit()
    with Session(engine) as s:
        assert content_project_rename_delete_sp.delete_document(s, doc_id) is not None
    store_common_leaf.delete(cid)
    with Session(engine) as s:
        left = s.exec(select(Job.id).where(Job.id.in_(jids))).all()
        assert not left, ("jobs of a deleted document/connection survived", left)
        assert not s.exec(select(JobQueue).where(JobQueue.job_id == jids[0])).all()
        assert s.get(Job, keep_id) is not None, "another document's job was purged"
    # Notification routes and mutes of a deleted project and customer.
    with Session(engine) as s:
        cust = Customer(name="ten-del-cust", org_id=FIX["org_a"])
        s.add(cust)
        s.commit()
        s.refresh(cust)
        proj = Project(name="ten-del-proj", org_id=FIX["org_a"], source_locale="en-US")
        s.add(proj)
        s.commit()
        s.refresh(proj)
        pid, ccid = proj.id, cust.id
        s.add(NotifyRoute(channel_id=None, scope="project", scope_ref=str(pid)))
        s.add(NotifyRoute(channel_id=None, scope="customer", scope_ref=str(ccid)))
        s.commit()
    with Session(engine) as s:
        assert content_projects.delete_project(s, pid) is not None
        customers.delete_customer(s, ccid)
    with Session(engine) as s:
        for scope, ref in (("project", pid), ("customer", ccid)):
            rows = s.exec(
                select(NotifyRoute).where(
                    NotifyRoute.scope == scope, NotifyRoute.scope_ref == str(ref)
                )
            ).all()
            assert not rows, (scope, "routes outlived their scope")
    # An org delete revokes its invitations and takes its Ledger envelopes.
    with Session(engine) as s:
        org_x = Organization(name="Ten org X")
        s.add(org_x)
        s.commit()
        s.refresh(org_x)
        ox = org_x.id
        inv = Invite(
            email="ten-x@example.com",
            role=Role.ADMIN,
            token="ten-x-token",  # pregate: allow-secret throwaway fixture token
            org_id=ox,
            expires_at=datetime.utcnow() + timedelta(days=7),
        )
        s.add(inv)
        s.add(TapAction(id="ten-x-action", org_id=ox))
        s.commit()
        s.add(TapRun(id="ten-x-run", action_id="ten-x-action"))
        s.commit()
    assert get_invite("ten-x-token") is not None
    with Session(engine) as s:
        access.delete_org(s, ox)
    with Session(engine) as s:
        assert s.exec(select(Invite).where(Invite.token == "ten-x-token")).first().revoked_at
        assert s.get(TapAction, "ten-x-action") is None
        assert not s.exec(select(TapRun).where(TapRun.action_id == "ten-x-action")).all()
    assert get_invite("ten-x-token") is None
    # An invitation that outlived its org is never honoured by a newer org with the same id.
    with Session(engine) as s:
        inv = Invite(
            email="ten-y@example.com",
            role=Role.ADMIN,
            token="ten-y-token",  # pregate: allow-secret throwaway fixture token
            org_id=FIX["org_a"],
            created_at=datetime.utcnow() - timedelta(days=400),
            expires_at=datetime.utcnow() + timedelta(days=7),
        )
        s.add(inv)
        s.commit()
    assert get_invite("ten-y-token") is None, "an invitation older than its org was honoured"
    print("  [6] deletes take their jobs, routes, invitations and Ledger envelopes with them")
    RAN.append("test_6_deletes_take_their_dependents")


def test_7_job_org_export_and_lenses():
    """Low: a moved user's job keeps its submit-time org; the data export's Ledger leg is
    ringed by org; an org-less custom lens is not visible to other orgs under multi-org."""
    from app.models import Job, QualityLens, TapAction
    from app.services import data_export_part1, jobs, quality_lens

    _set_gate(True)
    with Session(engine) as s:
        u = security.create_user("ten-mover@example.com", "m", Role.ADMIN, PW, org_id=FIX["org_a"])
        # The submit seam stamps the creator's org on the row.
        jid = jobs._insert_queued_job(
            s, "tm_import", {"project_id": FIX["proj_a"]}, "ten-mover@example.com"
        )
        job = s.get(Job, jid)
        assert job.org_id == FIX["org_a"] and jobs.job_org_id(job) == FIX["org_a"]
        access.move_user_to_org(s, u.id, FIX["org_b"])
        s.refresh(job)
        assert jobs.job_org_id(job) == FIX["org_a"], "the job followed its creator's new org"
        # A legacy row (no stamp) still resolves as before: the creator's current org.
        legacy = Job(kind="tm_import", created_by="ten-mover@example.com", payload={})
        assert jobs.job_org_id(legacy) == FIX["org_b"]
    # Export: a Ledger row naming org A's project id but stamped with org B (left over by a
    # deleted org B project whose id SQLite reused) never joins org A's export.
    with Session(engine) as s:
        s.add(TapAction(id="ten-foreign-ledger", org_id=FIX["org_b"], project_id=FIX["proj_a"]))
        s.add(TapAction(id="ten-own-ledger", org_id=FIX["org_a"], project_id=FIX["proj_a"]))
        s.commit()
        scope = data_export_part1._resolve_scope(
            s,
            user=None,
            ident=None,
            org_id=FIX["org_a"],
            scope_kind="project",
            scope_ref=FIX["proj_a"],
            require_admin=False,
        )
        ids = set(
            s.exec(select(TapAction.id).where(data_export_part1._tap_action_clause(scope))).all()
        )
        assert "ten-own-ledger" in ids and "ten-foreign-ledger" not in ids, ids
    # Lenses: a NULL-org custom lens (authored before the gate) is hidden from org B.
    with Session(engine) as s:
        lens = QualityLens(slug="ten-legacy", title="ten-legacy-lens", org_id=None)
        s.add(lens)
        s.commit()
        s.refresh(lens)
        listed = {r.id for r in quality_lens.list_lenses(s, org_id=FIX["org_b"])}
        assert lens.id not in listed, "a legacy org-less custom lens is listed to org B"
        assert quality_lens.get_lens_by_id(s, lens.id, org_id=FIX["org_b"]) is None
        assert any(r.builtin for r in quality_lens.list_lenses(s, org_id=FIX["org_b"]))
    _set_gate(False)
    with Session(engine) as s:
        assert quality_lens.get_lens_by_id(s, lens.id, org_id=None) is not None
    print("  [7] job org is stamped at submit, export Ledger leg and lenses are org-ringed")
    RAN.append("test_7_job_org_export_and_lenses")


def main():
    _fixture()
    try:
        test_1_project_and_rule_provider_882()
        test_2_ab_doors_914()
        test_5_segmentation_and_glossary_rings()
        test_6_deletes_take_their_dependents()
        test_7_job_org_export_and_lenses()
    finally:
        settings.set_many({"multi_org_enabled": "0"})
    test_4_gate_off_unchanged()
    FIX["srv"].shutdown()
    declared = sorted(n for n in globals() if n.startswith("test_") and callable(globals()[n]))
    assert sorted(RAN) == declared, ("not every test ran", set(declared) - set(RAN))
    print("verify_sec_locos2_tenancy OK")


if __name__ == "__main__":
    main()
