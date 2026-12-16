"""A style guide or context profile made with no org keeps applying after a restart.

The bug (found 11-28 in a live workflow run): a guide made through MCP, the API or the
CLI on a single-tenant install gets org_id NULL. Every startup, db._ensure_default_org
moves org-less projects (and customers, workflows ...) into the Default org, but not
style guides or context profiles. The resolvers then matched `org_id == project.org_id`
strictly, so after the first restart the guide and the profile silently stopped reaching
the prompt. They now use access.org_id_clause's rule: off-gate, the default org also
matches a NULL-org row.

  1. off-gate, before the backfill: the org-less guide and profile apply (org None).
  2. off-gate, after the backfill (project now in the Default org): both still apply,
     and has_resolvable_guide / visible / list_guides agree.
  3. off-gate, a second org: the org-less guide and profile do NOT apply to it (a NULL
     row normalizes to the default org, never to any other).
  4. a guide stamped org 2 still applies to org 2 and not to the default org.
  5. multi-org gate ON: an org-less row is quarantined, so nothing applies to org 1.

Hermetic, no network. ASCII-only prints.
"""

import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)

from tests._bootstrap import init_env

init_env("loctms_orgless_assets_")

from sqlmodel import Session

from app import db
from app.db import engine, init_db
from app.models import ContextProfile, Customer, Organization, Project
from app.services import context_pkg, settings
from app.services import style_guides as sg

SRC, TGT = "en-US", "es-419"


def _fail(msg):
    print("FAIL:", msg)
    sys.exit(1)


def _gate(on: bool):
    v = "1" if on else "0"
    settings.set_many({"security_auth_required": v, "multi_org_enabled": v})
    settings.invalidate_cache()


def _guide(s, org_id, customer_id):
    return sg.resolve_style_guide(
        s,
        org_id=org_id,
        customer_id=customer_id,
        content_type_id=None,
        source_locale=SRC,
        target_locale=TGT,
    )


def _tone(s, org_id, customer_id):
    pkg, _prov = context_pkg.resolve(s, customer_id=customer_id, org_id=org_id)
    return (pkg or {}).get("tone")


def main() -> None:
    init_db()
    with Session(engine) as s:
        cust = Customer(name="Orgless Co")
        s.add(cust)
        s.commit()
        s.refresh(cust)
        proj = Project(name="orgless p", source_locale=SRC, customer_id=cust.id)
        s.add(proj)
        s.commit()
        s.refresh(proj)
        g = sg.create(
            s,
            "Orgless guide",
            customer_id=cust.id,
            body="Rule 1.",
            source_locale=SRC,
            target_locale=TGT,
        )
        sg.approve(s, g.id)
        s.add(
            ContextProfile(customer_id=cust.id, name="orgless card", context={"tone": "friendly"})
        )
        org2 = Organization(name="Second org")
        s.add(org2)
        s.commit()
        s.refresh(org2)
        gid, cid, pid, o2 = g.id, cust.id, proj.id, org2.id
        assert g.org_id is None and proj.org_id is None, (g.org_id, proj.org_id)

    with Session(engine) as s:
        got = _guide(s, None, cid)
        assert got is not None and got.id == gid, got
        assert _tone(s, None, cid) == "friendly"
    print("  1. off-gate, before the backfill: guide and profile apply OK")

    db._ensure_default_org()
    with Session(engine) as s:
        p = s.get(Project, pid)
        default = p.org_id
        assert default is not None, "the backfill stamps the project"
        assert s.get(sg.StyleGuide, gid).org_id is None, "the guide row stays org-less"
        got = _guide(s, default, cid)
        assert got is not None and got.id == gid, got
        assert _tone(s, default, cid) == "friendly"
        assert sg.has_resolvable_guide(s, org_id=default, customer_id=cid)
        assert sg.visible(s, gid, org_id=default) is not None
        assert gid in [x.id for x in sg.list_guides(s, org_id=default)]
    print("  2. off-gate, after the backfill: guide and profile still apply OK")

    with Session(engine) as s:
        assert _guide(s, o2, cid) is None
        assert _tone(s, o2, cid) is None
        assert not sg.has_resolvable_guide(s, org_id=o2, customer_id=cid)
        assert sg.visible(s, gid, org_id=o2) is None
        assert gid not in [x.id for x in sg.list_guides(s, org_id=o2)]
    print("  3. off-gate, a second org: the org-less rows do not apply OK")

    with Session(engine) as s:
        g2 = sg.create(
            s,
            "Org 2 guide",
            org_id=o2,
            customer_id=cid,
            body="Rule 2.",
            source_locale=SRC,
            target_locale=TGT,
        )
        sg.approve(s, g2.id)
        g2id = g2.id
    with Session(engine) as s:
        got = _guide(s, o2, cid)
        assert got is not None and got.id == g2id, got
        got = _guide(s, default, cid)
        assert got is not None and got.id == gid, got
    print("  4. a stamped org-2 guide applies to org 2 only OK")

    _gate(True)
    try:
        with Session(engine) as s:
            assert _guide(s, default, cid) is None
            assert _tone(s, default, cid) is None
            assert not sg.has_resolvable_guide(s, org_id=default, customer_id=cid)
            assert sg.visible(s, gid, org_id=default) is None
            got = _guide(s, o2, cid)
            assert got is not None and got.id == g2id, got
    finally:
        _gate(False)
    print("  5. multi-org gate on: org-less rows are quarantined OK")
    print("ORGLESS ASSETS RESOLVE OK")


if __name__ == "__main__":
    try:
        main()
    except AssertionError as exc:
        _fail(f"assertion: {exc}")
