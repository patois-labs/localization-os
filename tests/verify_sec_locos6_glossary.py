"""Offline regression checks for security run 6, glossary group."""

import asyncio
import base64
import io
import os
import sys
import threading
import traceback
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

_DATA = init_env("loctms_sec_locos6_glossary_")

from sqlalchemy import event
from sqlmodel import Session, select

from app.db import engine, init_db
from app.models import (
    Document,
    Glossary,
    GlossaryConcept,
    GlossaryEntry,
    GlossaryPair,
    GlossarySense,
    GlossaryTerm,
    LQAResult,
    Project,
    Segment,
)
from app.services import glossary_concepts_part5 as p5
from app.services.glossary_concepts_common import ConceptError


def _put(s, row):
    s.add(row)
    s.commit()
    s.refresh(row)
    return row


def _glossary(s):
    g = _put(s, Glossary(name="run6"))
    _put(s, GlossaryPair(glossary_id=g.id, source_locale="en", target_locale="fr"))
    return g.id


def _doc(concepts):
    return {"schema": "glossary-concept/v1", "concepts": concepts}


def _translator_client(s, pid):
    from fastapi.testclient import TestClient

    from app.main import app
    from app.models import ProjectMember, Role
    from app.services import apikeys, security, settings
    from tests._csrf import csrf_for

    settings.set_many({"security_auth_required": "1"})
    settings.invalidate_cache()
    password = "run6-fixture-only-123"  # pregate: allow-secret offline fixture
    user = security.create_user(f"run6-{pid}@example.test", "Fixture", Role.TRANSLATOR, password)
    _put(s, ProjectMember(project_id=pid, user_id=user.id))
    client = TestClient(app)
    csrf_for(client)
    response = client.post(
        "/auth/login",
        data={"email": user.email, "password": password, "next": "/"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    csrf_for(client)
    _, token = apikeys.create_key(user.id, "run6", scopes="api docs")
    return client, {"X-Loc-Token": token}


def _refuse_clean(s, gid, doc):
    writes = []

    def observe(conn, cursor, statement, parameters, context, many):
        if statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")):
            writes.append(statement)
            # Fail immediately on the old implementation, before executing the write.
            # In particular never let the 10,000-sibling fixture expand into millions of rows.
            raise AssertionError("import wrote before checking its budget")

    event.listen(engine, "before_cursor_execute", observe)
    try:
        try:
            p5.from_v1(s, gid, doc)
        except ConceptError:
            pass
        else:
            raise AssertionError("import must be refused")
        assert not writes, writes[:1]
    finally:
        event.remove(engine, "before_cursor_execute", observe)


def test_1534_binding_terms_and_document_rows_capped_before_writes():
    from app import config

    bindings = [
        {
            "source_locale": "en",
            "target_locale": "fr",
            "source_term": f"s{i}",
            "target_term": f"t{i}",
        }
        for i in range(1001)
    ]
    with Session(engine) as s:
        gid = _glossary(s)
        _refuse_clean(s, gid, _doc([{"terms": [], "bindings": bindings}]))
        _refuse_clean(s, gid, _doc([{"terms": [], "bindings": bindings[:501]}]))
        with patch.object(config, "MAX_DOCUMENT_ROWS", 20):
            _refuse_clean(s, gid, _doc([{"bindings": bindings[:8]}, {"bindings": bindings[8:16]}]))


def test_1534_budget_counts_distinct_terms_not_bindings():
    """A to_v1 export emits one binding per (source term, target locale): 30 synonyms x 30
    target languages is 900 bindings over 60 distinct terms, and must still re-import. An
    ungrouped document is not charged a per-pair estimate on top of its terms."""
    from app import config

    sources = [{"locale": "en", "term": f"s{i}"} for i in range(30)]
    targets = [{"locale": f"fr-{j}", "term": f"t{j}"} for j in range(30)]
    bindings = [
        {"source_locale": "en", "source_term": f"s{i}", "target_locale": f"fr-{j}",
         "target_term": f"t{j}"}
        for i in range(30)
        for j in range(30)
    ]  # fmt: skip
    with Session(engine) as s:
        gid = _glossary(s)
        p5._check_import_budget(s, gid, [{"terms": sources + targets, "bindings": bindings}])
        three = [
            {"terms": [{"locale": loc, "term": f"{loc}{i}"} for loc in ("en", "fr", "de")]}
            for i in range(30)
        ]
        with patch.object(config, "MAX_DOCUMENT_ROWS", 100):
            p5._check_import_budget(s, gid, three)


def test_1534_binding_lookups_are_constant_and_idempotent():
    from app.services.glossary_concepts_part2 import _apply_doc_bindings

    with Session(engine) as s:
        gid = _glossary(s)
        c = _put(s, GlossaryConcept(glossary_id=gid))
        bindings = [
            {
                "source_locale": "en",
                "target_locale": "fr",
                "source_term": f"s{i}",
                "target_term": f"t{i}",
            }
            for i in range(60)
        ]
        counters = dict.fromkeys(
            (
                "terms_created_from_bindings",
                "bindings_written",
                "bindings_pinned",
                "sibling_targets_skipped",
            ),
            0,
        )
        queries = []

        def observe(conn, cursor, statement, parameters, context, many):
            if statement.lstrip().upper().startswith("SELECT"):
                queries.append(statement)

        event.listen(engine, "before_cursor_execute", observe)
        try:
            _apply_doc_bindings(s, gid, c, bindings, counters)
            _apply_doc_bindings(s, gid, c, bindings, counters)
        finally:
            event.remove(engine, "before_cursor_execute", observe)
        assert len(queries) < 12, len(queries)
        assert len(s.exec(select(GlossaryTerm).where(GlossaryTerm.concept_id == c.id)).all()) == 120
        assert (
            len(s.exec(select(GlossaryEntry).where(GlossaryEntry.concept_id == c.id)).all()) == 60
        )


def test_1535_sibling_picks_are_shared_across_entries_and_batches():
    from app.services import glossary
    from app.services import glossary_concepts_common as common
    from app.services import glossary_concepts_part4 as p4

    with Session(engine) as s:
        gid = _glossary(s)
        base = _put(s, GlossaryConcept(glossary_id=gid, homonym_group="g"))
        target = _put(s, GlossaryTerm(concept_id=base.id, locale="fr", term="base"))
        for i in range(25):
            src = _put(s, GlossaryTerm(concept_id=base.id, locale="en", term=f"s{i}"))
            _put(
                s,
                GlossaryEntry(
                    glossary_id=gid,
                    concept_id=base.id,
                    term_id=src.id,
                    target_term_id=target.id,
                    source_term=src.term,
                    source_locale="en",
                    target_locale="fr",
                    target_term="base",
                ),
            )
        for i in range(8):
            sib = _put(s, GlossaryConcept(glossary_id=gid, homonym_group="g"))
            for j in range(30):
                s.add(GlossaryTerm(concept_id=sib.id, locale="en", term=f"s{j}"))
            s.add(GlossaryTerm(concept_id=sib.id, locale="fr", term=f"t{i}"))
            s.commit()
        calls = []
        real = common._pick_target_term

        def pick(terms, *args, **kwargs):
            calls.append(len(terms))
            return real(terms, *args, **kwargs)

        # Patch both names: the old projector imported the scanning helper directly.
        with (
            patch.object(common, "_pick_target_term", pick),
            patch.object(p4, "_pick_target_term", pick, create=True),
            patch.object(glossary, "GLOSSARY_IMPORT_FLUSH_BATCH", 5),
        ):
            p4.project(s, gid, derive_senses=True)
        assert len(calls) <= 16, len(calls)
        assert (
            len(
                s.exec(
                    select(GlossarySense)
                    .join(GlossaryEntry)
                    .where(GlossaryEntry.glossary_id == gid)
                ).all()
            )
            == 200
        )


def test_1535_distinct_pairs_cannot_bypass_selection_budget():
    from app import config

    bindings = [
        {
            "source_locale": "en",
            "target_locale": f"fr-{i}",
            "source_term": f"s{i}",
            "target_term": f"t{i}",
        }
        for i in range(3)
    ]
    concepts = [
        {"homonym_group": "g", "bindings": bindings},
        {"homonym_group": "g", "terms": [{"locale": "fr", "term": f"t{i}"} for i in range(20)]},
    ]
    with Session(engine) as s:
        gid = _glossary(s)
        with patch.object(config, "MAX_DOCUMENT_ROWS", 200):
            _refuse_clean(s, gid, _doc(concepts))


def test_1536_sense_fanout_refused_before_writes_and_editor_guarded():
    from app import config
    from app.services import glossary_concepts_part4 as p4

    with Session(engine) as s:
        gid = _glossary(s)
        base = {
            "homonym_group": "g",
            "terms": [{"locale": "en", "term": f"s{i}"} for i in range(999)]
            + [{"locale": "fr", "term": "base"}],
        }
        sibs = [
            {"homonym_group": "g", "terms": [{"locale": "fr", "term": f"t{i}"}]}
            for i in range(10000)
        ]
        _refuse_clean(s, gid, _doc([base, *sibs]))
        with patch.object(config, "MAX_DOCUMENT_ROWS", 2000):
            _refuse_clean(s, gid, _doc([base, *sibs[:4]]))
        for _ in range(p4.MAX_SENSES_PER_ENTRY + 2):
            s.add(GlossaryConcept(glossary_id=gid, homonym_group="editor"))
        s.commit()
        base_c = s.exec(
            select(GlossaryConcept).where(GlossaryConcept.homonym_group == "editor")
        ).first()
        src = _put(s, GlossaryTerm(concept_id=base_c.id, locale="en", term="editor"))
        _put(
            s,
            GlossaryEntry(
                glossary_id=gid,
                concept_id=base_c.id,
                term_id=src.id,
                source_term="editor",
                source_locale="en",
                target_locale="fr",
                target_term="",
            ),
        )
        try:
            p4.project(s, gid, derive_senses=True)
        except ConceptError:
            pass
        else:
            raise AssertionError("editor bypassed sense cap")


def test_1544_attlist_refused_before_parser_for_bytes_and_stream():
    from app.services import glossary_tbx as tbx
    from app.services import tm
    from app.services import tm_import_stream as stream

    # A DOCTYPE naming only an external DTD (TBX v2 martif, TMX tmx14.dtd) declares
    # nothing that expands; real exports carry it and must still pass the guards.
    external = b'<?xml version="1.0"?><!DOCTYPE martif SYSTEM "TBXcoreStructV02.dtd"><martif/>'
    tbx._guard(external)
    ext_path = Path(_DATA) / "external.tmx"
    ext_path.write_bytes(external)
    assert not stream.scan_tmx_file(ext_path)[0]
    xml = '<!DOCTYPE tmx [<!ATTLIST ph a CDATA "AAAA">]><tmx><body><tu><ph/></tu></body></tmx>'
    for encoding in ("utf-8", "utf-16", "utf-32"):
        raw = xml.encode(encoding)
        with (
            Session(engine) as s,
            patch.object(tm.ET, "iterparse", side_effect=AssertionError("parsed DTD")),
        ):
            try:
                tm.import_tmx(s, None, raw, "en", "fr")
            except ValueError as exc:
                assert "Nothing was stored" in str(exc)
            else:
                raise AssertionError("TMX accepted DTD")
        try:
            tbx._guard(raw)
        except tbx.TbxError as exc:
            assert "Nothing was stored" in str(exc)
        else:
            raise AssertionError("TBX accepted DTD")
        path = Path(_DATA) / "attlist.tmx"
        path.write_bytes(raw)
        with patch.object(stream, "_SCAN_BLOCK", 7):
            assert stream.scan_tmx_file(path)[0], encoding
        with Session(engine) as s:
            try:
                tm.import_tmx_file(s, None, path, "en", "fr")
            except ValueError as exc:
                assert "Nothing was stored" in str(exc)
            else:
                raise AssertionError("stream accepted DTD")


def test_1545_create_and_clone_parse_only_in_worker():
    from starlette.datastructures import UploadFile

    from app.services import srx
    from app.web import admin
    from app.web import api_cli_misc_1 as api

    raw = (
        b'<?xml version="1.0" encoding="ISO-8859-1"?>'
        b'<srx version="2.0"><header cascade="yes"/><!--\xe9--><body>'
        b'<languagerules><languagerule languagerulename="x">'
        b'<rule break="yes"><beforebreak>z</beforebreak><afterbreak> </afterbreak></rule>'
        b'</languagerule></languagerules><maprules><languagemap languagepattern=".*" '
        b'languagerulename="x"/></maprules></body></srx>'
    )
    loop_thread = threading.get_ident()
    calls = []
    real = srx.parse

    def parse(data):
        calls.append(threading.get_ident())
        assert calls[-1] != loop_thread, "SRX parsed on the event loop"
        return real(data)

    async def run():
        request = SimpleNamespace()
        with (
            patch.object(
                admin, "_admin_block", return_value=(SimpleNamespace(email="fixture"), None)
            ),
            patch.object(admin, "_my_customer_id", return_value=None),
            patch.object(admin, "_my_org_id", return_value=None),
            patch.object(admin, "_ip", return_value=""),
            patch.object(admin.audit, "log"),
        ):
            result = await admin.segprofile_create(
                request,
                name="latin1",
                customer_id="",
                description="",
                is_system_default="",
                srx_upload=UploadFile(io.BytesIO(raw), filename="x.srx"),
            )
            assert result.status_code == 303
            assert "err=" not in result.headers["location"], result.headers
        with Session(engine) as s:
            from app.models import SegmentationProfile

            pid = s.exec(
                select(SegmentationProfile.id).where(SegmentationProfile.name == "latin1")
            ).one()
        for fn, body, args in (
            (
                api.api_segprofiles_create,
                {"name": "api-latin", "srx_b64": base64.b64encode(raw).decode()},
                (request,),
            ),
            (api.api_segprofiles_clone, {"new_name": "api-clone"}, (pid, request)),
        ):
            srx._LAST_VALIDATED.clear()
            before = len(calls)
            with (
                patch.object(api, "_gate", return_value=({"actor": "fixture"}, None, None)),
                patch.object(api, "_role_block", return_value=None),
                patch.object(api, "_json", return_value=body),
                patch.object(api.deps, "_ip", return_value=""),
                patch.object(api.audit, "log"),
            ):
                result = await fn(*args)
                assert result.status_code == 200, result.body
            assert len(calls) == before + 1, (fn.__name__, calls)

    with patch.object(srx, "parse", parse):
        asyncio.run(run())
    assert len(calls) == 3, calls


def test_1576_strict_tbx_errors_do_not_quote_file_text():
    from app.services import glossary_tbx as tbx
    from app.services import tbx_conformance

    if not tbx_conformance.schemas_available():
        # The official TBX-Basic files are not shipped (scripts/fetch_tbx_schemas.py).
        print("  1576 SKIP: TBX-Basic schemas not fetched")
        return

    payload = "Your session expired. Sign in at https://attacker.example/relogin"
    template = (
        '<tbx xmlns="urn:iso:std:iso:30042:ed-2" type="TBX-Basic" style="dca" xml:lang="en">'
        "<tbxHeader><fileDesc><sourceDesc><p>test</p></sourceDesc></fileDesc></tbxHeader>"
        '<text><body><conceptEntry id="{id}"><langSec xml:lang="{lang}">'
        "<termSec><term>hello</term></termSec></langSec></conceptEntry></body></text></tbx>"
    )
    tbx.validate_strict(template.format(id="c1", lang="en").encode())
    for cid, lang in ((payload, "en"), ("c1", payload)):
        try:
            tbx.validate_strict(template.format(id=cid, lang=lang).encode())
        except tbx.TbxError as exc:
            assert "strict TBX validation failed" in str(exc)
            assert "attacker" not in str(exc) and "session expired" not in str(exc)
        else:
            raise AssertionError("invalid TBX accepted")
    try:
        tbx.validate_strict(b"<tbx><attacker.example></tbx>")
    except tbx.TbxError as exc:
        assert "attacker" not in str(exc)


def test_1585_wrong_locale_and_empty_score_preserve_findings():
    from app.services import lqa
    from app.web import documents_tm_only_delivery_empty_g as web

    with Session(engine) as s:
        p = _put(s, Project(name="lqa6", source_locale="en", default_provider="mock"))
        d = _put(s, Document(project_id=p.id, filename="x.txt", fmt="txt"))
        seg = _put(
            s,
            Segment(
                document_id=d.id,
                target_locale="fr-FR",
                order_index=0,
                source_text="Hello",
                target_text="Bonjour",
            ),
        )
        finding = _put(
            s,
            LQAResult(
                document_id=d.id,
                segment_id=seg.id,
                target_locale="fr-FR",
                finding_source="llm",
                severity="critical",
                dimension="accuracy",
            ),
        )
        fid = finding.id
        client, _headers = _translator_client(s, p.id)
        response = client.post(
            f"/documents/{d.id}/lqa/run", data={"locale": "FR-fr"}, follow_redirects=False
        )
        assert response.status_code == 400, response.text
        s.expire_all()
        assert s.get(LQAResult, fid) is not None
        with (
            patch.object(web, "_visible_doc", return_value=d),
            patch.object(web, "_visibility_block", return_value=None),
            patch.object(web, "_error_page", side_effect=lambda req, code, msg: code),
            patch.object(web, "_lqa_admit", side_effect=AssertionError("admitted wrong locale")),
        ):
            assert web.lqa_run(d.id, SimpleNamespace(), "FR-fr", s) == 400
        lqa.score_document(s, d.id, "FR-fr", persist=True, llm=False)
        assert s.get(LQAResult, fid) is not None
        seg.target_text = ""
        s.add(seg)
        s.commit()
        lqa.score_document(s, d.id, "fr-FR", persist=True, llm=False)
        assert s.get(LQAResult, fid) is not None


def main():
    init_db()
    defined = {name for name, fn in globals().items() if name.startswith("test_") and callable(fn)}
    ran, failures = set(), []
    for name in sorted(defined):
        try:
            globals()[name]()
            print("PASS", name, flush=True)
        except Exception:
            failures.append(name)
            traceback.print_exc()
        finally:
            ran.add(name)
    assert ran == defined, defined - ran
    assert not failures, failures
    print("SEC LOCOS6 GLOSSARY OK")


if __name__ == "__main__":
    main()
