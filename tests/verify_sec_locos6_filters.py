"""Run-6 filter security regressions. Offline, bounded fixtures.

Documented in: docs/architecture/translation-pipeline.md
"""

import io
import os
import sys
import tempfile
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos6_filters_")

from app import config
from app.filters.base import InputLimitError


def refused(fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except InputLimitError:
        return
    raise AssertionError("expected InputLimitError")


def package(parts):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED) as zf:
        for name, raw in parts.items():
            zf.writestr(name, raw)
    return out.getvalue()


def attrs(n=50):
    return b"<r " + b" ".join(f'a{i}="1"'.encode() for i in range(n)) + b"/>"


def test_1517_strings():
    from app.filters.apple_strings_filter import AppleStringsFilter
    from app.filters.bilingua_adapter import _DECODE_GATES

    f = AppleStringsFilter()
    with patch.object(config, "MAX_DOCUMENT_SEGMENTS", 2):
        with patch.object(f, "_scan", side_effect=AssertionError("scanner reached")):
            refused(f.parse, b"a=b;" * 5)
        refused(f._scan, "a=b;" * 3)
        refused(_DECODE_GATES["strings"], b"a=b;" * 5)
        assert len(f.parse(b"a=b;").units) == 1


def test_1520_fluent():
    from app.filters.fluent_filter import FluentFilter

    f = FluentFilter()
    refused(f.parse, ("m" * 2000 + " = Hello\n").encode())
    refused(f.parse, ("m =\n    ." + "a" * 2000 + " = Hello\n").encode())
    refused(f.parse, ("m = { $n ->\n [" + "k" * 2000 + "] Hi\n *[other] Bye\n}\n").encode())
    with patch.object(config, "MAX_DOCUMENT_SEGMENTS", 1):
        refused(f.parse, b"m = Hello\nn = World\n")


def test_1521_idml_icml():
    from app.filters import bilingua_adapter as ba
    from app.filters import icml_filter, idml_filter

    with patch.object(config, "MAX_DOCUMENT_SEGMENTS", 1):
        refused(idml_filter._Budget().spend, attrs())
        refused(ba._DECODE_GATES["idml"], package({"designmap.xml": attrs()}))
        refused(icml_filter._parse, attrs())
        refused(ba._gate_icml, attrs())


def test_1525_xliff_ttx():
    from app.filters import ttx_filter, xliff_filter

    with patch.object(config, "MAX_DOCUMENT_SEGMENTS", 1):
        with patch("lxml.etree.fromstring", side_effect=AssertionError("tree reached")):
            refused(xliff_filter._parse_xml, attrs(), capped=True)
        refused(ttx_filter._budget, attrs().decode())


def test_1526_core_case():
    from app.filters.xlsx_filter import _without_core_dates

    with patch("lxml.etree.fromstring", side_effect=AssertionError("tree reached")) as tree:
        assert _without_core_dates(package({"docprops/core.xml": b"<r/>"})) is None
        assert tree.call_count == 0


def test_1528_xpath():
    from app.filters.xml_its import XmlFilterError, _check_xpath

    for expr in ("//c|//d", "*|*", "*//*", "/r/*/descendant::c"):
        try:
            _check_xpath(expr, "test")
        except XmlFilterError:
            pass
        else:
            raise AssertionError(expr)
    for expr in ("//c[@id='a|b']", "/r//c", "/r/descendant::c", "//c"):
        _check_xpath(expr, "test")


def test_1527_xlsx_export_parts():
    from openpyxl import Workbook

    from app.filters import xlsx_guard, xlsx_package

    out = io.BytesIO()
    Workbook().save(out)
    with zipfile.ZipFile(io.BytesIO(out.getvalue())) as zf:
        parts = {n: zf.read(n) for n in zf.namelist()}
    rels = parts["_rels/.rels"]
    for root_rels in (False, True):
        changed = dict(parts)
        if root_rels:
            extra = (
                b'<Relationship Id="x" Type="external" Target="x" '
                b'TargetMode="External"><junk>'
                + b"<a/>" * 200
                + b"</junk></Relationship></Relationships>"
            )
            changed["_rels/.rels"] = rels.replace(b"core-properties", b"other").replace(
                b"</Relationships>", extra
            )
        else:
            changed["_rels/.rels"] = rels.replace(b"docProps/core.xml", b"xl/junk.xml")
            changed["xl/junk.xml"] = b"<r>" + b"<a/>" * 200 + b"</r>"
        raw = package(changed)
        with (
            patch.object(config, "MAX_DOCUMENT_SEGMENTS", 1),
            patch.object(config, "XLSX_MAX_CELLS", 1),
        ):
            refused(xlsx_guard.check, raw)
            # The reader itself is guarded too, even outside the package crawl.
            p = xlsx_package.Package(raw)
            try:
                refused(p.xml, "_rels/.rels" if root_rels else "xl/junk.xml")
            finally:
                p.zf.close()


def test_1529_yaml():
    from app.filters.yaml_filter import _walk

    refused(_walk, "[" * 190 + "1,1" + "]" * 190)
    with patch.object(config, "MAX_DOCUMENT_SEGMENTS", 1):
        refused(_walk, "[" + "1," * 21 + "1]")
    # Scalars share their parent's path: 60 levels deep costs what 2 levels cost.
    import tracemalloc

    peaks = []
    for depth in (2, 60):
        tracemalloc.start()
        walk = _walk("[" * depth + "1," * 20000 + "1" + "]" * depth)
        peaks.append(tracemalloc.get_traced_memory()[1])
        tracemalloc.stop()
        assert len(walk.scalars[-1].path) == depth
    assert peaks[1] < 1.3 * peaks[0], peaks


def srx_bytes(pattern="a", maps=1, languagepattern=".*", rules=1):
    return (
        '<srx version="2.0"><body><languagerules><languagerule languagerulename="x">'
        + ('<rule break="yes"><beforebreak>' + pattern + "</beforebreak><afterbreak/></rule>")
        * rules
        + "</languagerule></languagerules><maprules>"
        + (f'<languagemap languagepattern="{languagepattern}" languagerulename="x"/>') * maps
        + "</maprules></body></srx>"
    ).encode()


def test_1543_srx_compile():
    from app.services import srx

    for raw in (
        srx_bytes("a{999999}"),
        srx_bytes("a{999999,}"),
        srx_bytes("a{1,999999}"),
        srx_bytes("a{,999999}"),
        srx_bytes("(?x)a{ 999999 }"),
        srx_bytes("(?x)# [\na{999999}"),
        srx_bytes("(?# [)a{999999}"),
        srx_bytes(languagepattern="a{999999}"),
        srx_bytes("(a{1000}){1000}"),
        srx_bytes("a{1000}", rules=101),  # 101 x 999 x 2 compiles > 200000 units
    ):
        with patch.object(srx.regex, "compile", side_effect=AssertionError("compiler reached")):
            ok, message = srx.validate(raw)
            assert not ok and ("repeat" in message or "compilation" in message), message
    assert srx.validate(srx_bytes(r"\{999999\}"))[0]
    assert srx.validate(srx_bytes("[a{999999}]"))[0]
    assert srx.validate(srx_bytes("a{2,4}"))[0]
    assert srx.validate(srx_bytes("a{1000}", rules=100))[0]
    # Ordinary abbreviation rules stay valid however many there are (the plain size is
    # bounded by the 1 MiB upload cap, not by this budget).
    plain = r"\b(?:[A-Z][a-z]{1,3}|Mr|Dr)\.\s{1,3}" * 5
    assert srx.validate(srx_bytes(plain, rules=2000))[0]
    srx._BLOB_DOC_CACHE.clear()
    srx._STAMP_DOC_CACHE.clear()
    for i in range(12):
        raw = srx_bytes(f"a{i}")
        srx.document_for_bytes(raw)
        with patch.object(srx, "_resolve_hash", return_value=srx.parse(raw)):
            srx._document_for_hash(f"test-{i}")
    assert len(srx._BLOB_DOC_CACHE) <= 8
    assert len(srx._STAMP_DOC_CACHE) <= 8
    srx._STAMP_DOC_CACHE.clear()


def test_1556_docx_duplicate_rpr():
    from docx import Document

    from app.filters import docx_filter as df

    p = Document().add_paragraph("Hello")
    xml = '<w:rPr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:b/></w:rPr>'
    target = ("\u27e61\u27e7a\u27e6/1\u27e7") * 100
    with patch.object(df, "_parse_rpr", wraps=df._parse_rpr) as parse:
        df._set_paragraph_text(p, target, {"1": xml})
        assert parse.call_count == 1
    assert p.text == "a" * 100


def test_1559_manifest():
    from app.filters.sdl_package import _parse_sdlproj

    with (
        patch.object(config, "MAX_DOCUMENT_SEGMENTS", 1),
        patch("lxml.etree.fromstring", side_effect=AssertionError("tree reached")),
    ):
        refused(_parse_sdlproj, attrs())


def test_1560_toml():
    from app.filters import toml_filter as tf

    raw = b'[t]\ndescription=""\nDescription=""\nother="Hello"\n'
    with patch.object(tf, "_is_message", wraps=tf._is_message) as classify:
        tf._Doc(raw)
        assert classify.call_count == 1


def test_1561_encoding():
    from app.filters.html_filter import HtmlFilter
    from app.filters.xml_guard import check_declared_encoding

    refused(check_declared_encoding, '<?xml version="1.0" encoding="csUnicode11UTF7"?><r/>')
    original = (
        b'<?xml version="1.0" encoding="csUnicode11UTF7"?>'
        b'<html xmlns="http://www.w3.org/1999/xhtml"><body><p>Hello world</p></body></html>'
    )
    refused(HtmlFilter().build, original, {"0": "Hi +ADw-script+AD4-alert(1)+ADw-/script+AD4-"})


def test_1564_package_totals():
    from app.filters import bilingua_adapter as ba
    from app.filters import epub_filter, odf_filter, vsdx_filter

    for names, openers in (
        (("content.xml", "styles.xml"), (odf_filter._open_package, ba._gate_odf)),
        (("META-INF/container.xml", "book.opf"), (epub_filter._Package, ba._gate_epub)),
        (("visio/pages/pages.xml", "visio/comments.xml"), (vsdx_filter._walk, ba._gate_vsdx)),
    ):
        raw = package({n: attrs(25) for n in names})
        with patch.object(config, "MAX_DOCUMENT_SEGMENTS", 1):
            for opener in openers:
                with patch("lxml.etree.fromstring", side_effect=AssertionError("tree reached")):
                    refused(opener, raw)


def test_1599_srx_miss_per_export():
    from app.services import segment, srx

    doc = SimpleNamespace(skeleton={"seg_engine": "srx:missing", "units": [{"text": "Hi."}] * 20})
    with patch.object(srx, "_resolve_hash", return_value=None) as resolve:
        with patch.object(srx._logger, "warning") as warn:
            segment.segments_per_unit(doc)
            assert resolve.call_count == 1
            assert warn.call_count == 1
        segment.unit_layouts(doc)
        assert resolve.call_count == 2  # a fresh export retries a restored profile


def test_1599_srx_org_scope():
    from sqlmodel import Session

    from app.db import engine, init_db
    from app.models import Organization, Project, SegmentationProfile
    from app.services import access, segment, srx
    from app.services import segmentation_profiles as sp

    init_db()
    with Session(engine) as session:
        own, foreign = Organization(name="own1599"), Organization(name="foreign1599")
        session.add(own)
        session.add(foreign)
        session.commit()
        session.refresh(own)
        session.refresh(foreign)
        for name, org_id in (("own", own.id), ("foreign", foreign.id), ("global", None)):
            session.add(
                SegmentationProfile(name=name, org_id=org_id, srx_blob=srx_bytes(name).decode())
            )
        project = Project(name="scope", org_id=own.id, source_locale="en-US")
        session.add(project)
        session.commit()
        session.refresh(project)
        project_id = project.id

    counts = []

    def resolve(want_hash):
        with patch.object(srx, "_hash_matches", return_value=False) as hashes:
            found = sp._blob_resolver(want_hash)
            counts.append(hashes.call_count)
            return found

    doc = SimpleNamespace(
        project_id=project_id,
        skeleton={"seg_engine": "srx:org-missing", "units": [{"text": "Hello."}] * 20},
    )
    with patch.object(srx, "_PROFILE_BLOB_RESOLVER", side_effect=resolve) as resolver:
        with patch.object(access, "multi_org_active", return_value=True):
            segment.segments_per_unit(doc)
            assert resolver.call_count == 1
            assert counts == [2], counts  # its own org and the install-wide profile only
            assert sp._blob_resolver("x") is None  # no document scope: nothing searched
        # Single-org installs keep profiles without an org: every blob is still found.
        segment.segments_per_unit(doc)
        assert counts == [2, 3], counts
    own_blob = srx_bytes("own")
    with (
        patch.object(access, "multi_org_active", return_value=False),
        srx.replay_fallbacks((), project_id),
    ):
        assert sp._blob_resolver(srx._ruleset_hash(own_blob)) == own_blob


def test_1600_srx_maps():
    from app.services import srx

    assert not srx.validate(srx_bytes(maps=201))[0]
    doc = srx.parse(srx_bytes(maps=2))
    # Deterministic clock: first match consumes the entire paragraph allowance.
    with (
        patch.object(srx.time, "monotonic", side_effect=[0, 0, 2]),
        patch.object(srx.LanguageMap, "matches", return_value=False) as matches,
    ):
        try:
            doc.segment_spans("Hello", "en", budget_s=1)
        except srx.SrxError as exc:
            assert "budget" in str(exc)
        else:
            raise AssertionError("locale resolution exceeded deadline")
        assert matches.call_count == 1


def test_1633_windows_alias_return():
    from sqlmodel import Session

    from app.db import engine, init_db
    from app.models import Project, TargetLocale
    from app.services import delivery
    from app.services.ingest import ingest_document

    init_db()
    if os.name == "nt":
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "\u00dcbersicht.txt"
            real.write_bytes(b"same file")
            assert (Path(tmp) / "\u00fcbersicht.txt").read_bytes() == b"same file"
    fx = Path("tests/fixtures/formats")
    proj = (fx / "sdlpackage/demo.sdlproj").read_bytes()
    member = (fx / "catxliff/sample.sdlxliff").read_bytes()
    for real, alias in (
        ("de-DE/\u00dcbersicht.sdlxliff", "de-DE/\u00fcbersicht.sdlxliff"),
        ("de-DE/sub/x.sdlxliff", "de-DE/sub./x.sdlxliff"),
    ):
        with Session(engine) as session:
            p = Project(name="sdl1633", org_id=1, source_locale="en-US", default_provider="mock")
            session.add(p)
            session.commit()
            session.refresh(p)
            session.add(TargetLocale(project_id=p.id, locale="de-DE"))
            session.commit()
            for path in (real, alias):
                ingest_document(
                    session,
                    p,
                    "demo.sdlppx",
                    package({"demo.sdlproj": proj, path: member}),
                    "segmented",
                )
            try:
                delivery.export_sdl_return_package(session, p.id, allow_held=True)
            except ValueError as exc:
                assert "both claim" in str(exc)
            else:
                raise AssertionError("Windows-aliasing members delivered")


def main():
    ran = set()
    tests = {name: fn for name, fn in globals().items() if name.startswith("test_")}
    for name, fn in tests.items():
        fn()
        ran.add(name)
        print("PASS", name)
    assert ran == {name for name in globals() if name.startswith("test_")}
    print("SEC LOCOS6 FILTERS OK")


if __name__ == "__main__":
    main()
