"""Security regressions, 2026-12 review run 4, officexml group (
#1209, #1210, #1213, #1227, #1237, #1238, #1239, #1266, #1307, #1309).
Offline; throwaway LOC_TMS_DATA_DIR; ASCII-only prints.

  1209 a bare XLIFF or a package member declared UTF-7 (even with a padded declaration)
       is refused before lxml parses it.
  1213 an Office/ODF part declared UTF-7 or EBCDIC is refused by zip_guard.check, and the
       raw-byte markup budgets fail closed on it.
  1266 zip_guard.check and markup_counts stream members instead of holding whole copies.

Run directly (python tests/verify_sec_locos4_officexml.py) or through
test_verify_suites.py. Final line: "SEC LOCOS4 OFFICEXML OK".
"""

import io
import os
import sys
import time
import types
import zipfile

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos4_officexml_")

from app.db import init_db

init_db()

_RAN: list[str] = []


def _fail(msg):
    print("FAIL:", ascii(msg))
    sys.exit(1)


def _ok(cond, msg):
    if not cond:
        _fail(msg)


def _ran(name):
    _RAN.append(name)


def _zip(members, stored=True):
    buf = io.BytesIO()
    method = zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED
    with zipfile.ZipFile(buf, "w", method) as z:
        for name, data in members:
            z.writestr(name, data)
    return buf.getvalue()


class _Segments:
    """Lower MAX_DOCUMENT_SEGMENTS for a block, so budget checks use small inputs."""

    def __init__(self, n):
        self.n = n

    def __enter__(self):
        from app import config

        self.old = config.MAX_DOCUMENT_SEGMENTS
        config.MAX_DOCUMENT_SEGMENTS = self.n

    def __exit__(self, *exc):
        from app import config

        config.MAX_DOCUMENT_SEGMENTS = self.old


def _refused(fn, *a, why=""):
    """True when fn(*a) raises an InputLimitError whose message holds `why`."""
    from app.filters.base import InputLimitError

    try:
        fn(*a)
    except InputLimitError as e:
        return why in str(e)
    return False


def _utf7(markup: str, decl_pad: int = 0) -> bytes:
    head = '<?xml version="1.0"' + " " * decl_pad + ' encoding="UTF-7"?>'
    return (head + markup.replace("<", "+ADw-").replace(">", "+AD4-")).encode("ascii")


def test_1209_1213_declared_encoding_refused_before_parse():
    _ran("test_1209_1213_declared_encoding_refused_before_parse")
    from app.filters import docx_filter, odf_filter, xliff_filter, xml_guard, zip_guard

    why = "not supported"
    xlf = (
        '<xliff version="1.2" xmlns="urn:oasis:names:tc:xliff:document:1.2">'
        '<file source-language="en" target-language="de" datatype="plaintext" original="a">'
        "<body>" + "<x/>" * 5000 + "</body></file></xliff>"
    )
    # Bare .xlf: plain, padded past 200 bytes, and malformed (no blank before encoding).
    for raw in (
        _utf7(xlf),
        _utf7(xlf, decl_pad=300),
        _utf7(xlf).replace(b'"1.0" encoding', b'"1.0"encoding'),
        b"\x4c\x6f\xa7\x94" + b"\x40" * 40,  # EBCDIC '<?xm'
    ):
        _ok(_refused(xliff_filter._parse_xml, raw, True, why=why), f"1209 xlf {raw[:40]!r}")
        _ok(_refused(xml_guard.check_tag_budget, raw, why=why), "1209 check_tag_budget")
        _ok(xml_guard.tag_budget_exceeded(raw), "1209 tag_budget_exceeded fails closed")
    # A declaration padded past the read limit is refused too.
    huge = b'<?xml version="1.0"' + b" " * 5000 + b' encoding="UTF-8"?><a/>'
    _ok(_refused(xml_guard.check_tag_budget, huge, why="longer than"), "1209 long decl")
    # Ordinary encodings still pass.
    for enc in ("UTF-8", "utf-8", "ISO-8859-1", "windows-1252", "Shift_JIS", "US-ASCII"):
        raw = f'<?xml version="1.0" encoding="{enc}"?><a/>'.encode("ascii")
        _ok(xml_guard.unsafe_declared_encoding(raw) is None, f"1209 {enc} refused")
    wide = '<?xml version="1.0" encoding="UTF-16"?><a/>'.encode("utf-16")
    _ok(xml_guard.unsafe_declared_encoding(wide) is None, "1209 UTF-16 refused")
    xlf8 = xlf.replace("<x/>" * 5000, "<trans-unit id='1'><source>Hi</source></trans-unit>")
    root = xliff_filter._parse_xml(b'<?xml version="1.0" encoding="UTF-8"?>' + xlf8.encode(), True)
    _ok(root is not None, "1209 UTF-8 xliff parses")

    # Package members (DOCX, ODT, XLIFF package): zip_guard.check refuses the UTF-7 part
    # whatever its name and however its declaration is padded, small parts included.
    w = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    runs = "<w:r><w:t>a</w:t></w:r>" * 3000
    body = f"<w:document {w}><w:body><w:p>{runs}</w:p></w:body></w:document>"
    for name, raw in (
        ("word/document.xml", _utf7(body)),
        ("x/d.xml", _utf7(body, decl_pad=300)),
        ("content.xml", _utf7("<r>" + "<a/>" * 50 + "</r>")),
        ("a.xlf", _utf7(xlf, decl_pad=300)),
    ):
        data = _zip([("[Content_Types].xml", b"<Types/>"), (name, raw)])
        _ok(_refused(zip_guard.check, data, "DOCX file", why=why), f"1213 zip {name} passed")
    with _Segments(1000):
        data = _zip([("[Content_Types].xml", b"<Types/>"), ("word/document.xml", _utf7(body))])
        _ok(_refused(docx_filter.DocxFilter().parse, data, why=why), "1213 docx parse")
        odt = _utf7("<r>" + "<a/>" * 50 + "</r>")
        _ok(_refused(odf_filter._parse_xml, odt, why=why), "1213 odf _parse_xml")
        _ok(_refused(odf_filter.check_odf_budget, odt, why=why), "1213 odf budget")
        _ok(not _refused(odf_filter.check_odf_budget, b"<r/>"), "1213 plain odf refused")
    print("  1209/1213 UTF-7 and EBCDIC declared XML refused before lxml (xlf, zip parts) OK")


def test_1266_zip_guard_streams_members():
    _ran("test_1266_zip_guard_streams_members")
    import tracemalloc

    from app.filters import zip_guard

    # A 16 MB UTF-16 member with one non-BMP character (the old scan held ~4.5x).
    text = "<w:document><w:body>" + ("<w:p><w:r><w:t>abcdefgh</w:t></w:r></w:p>" * 190_000)
    text += "\U0001f600</w:body></w:document>"
    member = text.encode("utf-16")
    data = _zip([("word/document.xml", member)])
    size = len(member)
    tracemalloc.start()
    try:
        zip_guard.check(data, "DOCX file")
        _cur, peak_check = tracemalloc.get_traced_memory()
        tracemalloc.reset_peak()
        runs, elements, _attributes = zip_guard.markup_counts(data)
        _cur, peak_counts = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    _ok(runs == 190_000 and elements == text.count("<"), f"1266 counts {runs} {elements}")
    _ok(peak_check < 0.5 * size, f"1266 check peak {peak_check} for a {size} member")
    _ok(peak_counts < 0.5 * size, f"1266 markup_counts peak {peak_counts} for {size}")
    # The streamed attribute budget still finds a wide tag split across chunks.
    tag = "<a " + " ".join(f'p{i}=""' for i in range(3000)) + "/>"
    for raw in (
        (" " * 70_000 + "<r>" + tag + "</r>").encode(),
        ("<r>" + tag + "</r>").encode("utf-16"),
    ):
        data = _zip([("x.xml", raw)])
        _ok(_refused(zip_guard.check, data, "file", why="attributes"), "1266 wide tag passed")
    ok = ("<r>" + "<a " + " ".join(f'p{i}=""' for i in range(100)) + "/>" * 1 + "</r>") * 400
    zip_guard.check(_zip([("x.xml", ok.encode("utf-16"))]), "file")
    print(
        f"  1266 zip_guard check/markup_counts stream members "
        f"(peaks {peak_check}, {peak_counts} for {size}) OK"
    )


def _xlsx_with_drawing(target, runs, officedoc="xl/workbook.xml", extra=()):
    """A workbook plus a sheet (rId99 -> `target`) whose drawing holds one paragraph of
    `runs` DrawingML runs."""
    import random

    import openpyxl

    wb = openpyxl.Workbook()
    wb.active["A1"] = "Hello"
    buf = io.BytesIO()
    wb.save(buf)
    src = zipfile.ZipFile(buf)
    files = {n: src.read(n) for n in src.namelist()}
    r_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
    files["xl/workbook.xml"] = files["xl/workbook.xml"].replace(
        b"</sheets>",
        f'<sheet xmlns:r="{r_ns}" name="Big" sheetId="2" r:id="rId99"/></sheets>'.encode(),
    )
    files["xl/_rels/workbook.xml.rels"] = files["xl/_rels/workbook.xml.rels"].replace(
        b"</Relationships>",
        f'<Relationship Id="rId99" Type="{rel}worksheet" Target="{target}"/>'
        "</Relationships>".encode(),
    )
    files["_rels/.rels"] = files["_rels/.rels"].replace(
        b'Target="xl/workbook.xml"', f'Target="{officedoc}"'.encode()
    )
    sheet = (
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        f'xmlns:r="{r_ns}"><sheetData/><drawing r:id="rId1"/></worksheet>'
    )
    files["xl/worksheets/big.xml"] = sheet.encode()
    files["xl/worksheets/_rels/big.xml.rels"] = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'<Relationship Id="rId1" Type="{rel}drawing" Target="../drawings/big.xml"/>'
        "</Relationships>"
    ).encode()
    rnd = random.Random(7)
    words = "".join(f"<a:r><a:t>{rnd.randrange(10**9)}</a:t></a:r>" for _ in range(runs))
    files["xl/drawings/big.xml"] = (
        '<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><xdr:twoCellAnchor>'
        f"<xdr:sp><xdr:txBody><a:p>{words}</a:p></xdr:txBody></xdr:sp>"
        "</xdr:twoCellAnchor></xdr:wsDr>"
    ).encode()
    files.update(dict(extra))
    return _zip(files.items(), stored=False)


def test_1210_xlsx_package_reads_only_guarded_parts():
    _ran("test_1210_xlsx_package_reads_only_guarded_parts")
    from app.filters import xlsx_filter, xlsx_package

    with _Segments(200):
        # Control: a relative target is counted by the guard and refused.
        data = _xlsx_with_drawing("worksheets/big.xml", 1000)
        _ok(_refused(xlsx_filter.XlsxFilter().parse, data, why="far more"), "1210 control")
        # Absolute targets with dot segments or a doubled slash: the guard skips the
        # sheet (it names no part), so the package must not read it either.
        for target in ("/xl/worksheets/../worksheets/big.xml", "//xl/worksheets/big.xml"):
            data = _xlsx_with_drawing(target, 1000)
            res = xlsx_filter.XlsxFilter().parse(data)
            _ok([u.text for u in res.units] == ["Hello"], f"1210 {target}: {len(res.units)}")
        # A plain absolute target (what openpyxl writes) is still read and counted.
        data = _xlsx_with_drawing("/xl/worksheets/big.xml", 1000)
        _ok(_refused(xlsx_filter.XlsxFilter().parse, data, why="far more"), "1210 absolute")
        data = _xlsx_with_drawing("/xl/worksheets/big.xml", 3)
        res = xlsx_filter.XlsxFilter().parse(data)
        _ok(len(res.units) == 2, f"1210 drawing text unit: {[u.text for u in res.units]}")
        # _rels/.rels naming a workbook [Content_Types] does not name is refused.
        wb2 = zipfile.ZipFile(io.BytesIO(data)).read("xl/workbook.xml")
        rels2 = zipfile.ZipFile(io.BytesIO(data)).read("xl/_rels/workbook.xml.rels")
        data = _xlsx_with_drawing(
            "/xl/worksheets/big.xml",
            3,
            officedoc="xl/wb2.xml",
            extra=[("xl/wb2.xml", wb2), ("xl/_rels/wb2.xml.rels", rels2)],
        )
        _ok(_refused(xlsx_package.Package, data, why="two different workbook"), "1210 two wb")
    print("  1210 XLSX package resolves targets and the workbook as the guard does OK")


_TBX_ENTRY = (
    '<termEntry id="e{i}"><langSet xml:lang="en"><tig><term>apple{i}</term></tig></langSet>'
    '<langSet xml:lang="de"><tig><term>Apfel{i}</term></tig></langSet></termEntry>'
)


def _tbx(header="", entries=1, entry_extra=""):
    body = "".join(_TBX_ENTRY.format(i=i) for i in range(entries))
    if entry_extra:
        body = body.replace("</termEntry>", entry_extra + "</termEntry>", 1)
    return (
        '<?xml version="1.0" encoding="UTF-8"?><martif type="TBX" xml:lang="en">'
        f"<martifHeader><fileDesc><sourceDesc>{header}</sourceDesc></fileDesc></martifHeader>"
        f"<text><body>{body}</body></text></martif>"
    ).encode()


def _drain_tbx(data):
    from app.services import glossary_tbx

    rows, stats = glossary_tbx.parse_rows(data, "en", "de")
    return list(rows), stats


def test_1227_tbx_import_element_budget():
    _ran("test_1227_tbx_import_element_budget")
    import tracemalloc

    from app.services import glossary_tbx

    # Header junk: dropped as it ends, so memory stays small (it was held to the end).
    data = _tbx(header="<p/>" * 300_000, entries=3)
    tracemalloc.start()
    try:
        rows, stats = _drain_tbx(data)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    _ok(len(rows) == 3 and stats["concepts"] == 3, f"1227 header-junk rows {len(rows)}")
    _ok(peak < 4_000_000, f"1227 header junk peak {peak} for {len(data)} bytes")
    # One huge entry is refused at the per-entry element cap.
    data = _tbx(entries=2, entry_extra="<note/>" * (glossary_tbx.TBX_ENTRY_MAX_ELEMENTS + 5))
    try:
        _drain_tbx(data)
        _fail("1227 one huge entry was imported")
    except glossary_tbx.TbxError as exc:
        _ok("one entry" in str(exc), f"1227 message {exc}")
    # The whole file is capped per allowed row, and a wide start tag is refused up front.
    from unittest.mock import patch

    from app import config

    with patch.object(config, "MAX_DOCUMENT_ROWS", 100):
        try:
            _drain_tbx(_tbx(header="<p/>" * 5000))
            _fail("1227 element budget did not trip")
        except glossary_tbx.TbxError as exc:
            _ok("far more markup" in str(exc), f"1227 budget message {exc}")
    wide = "<p " + " ".join(f'a{i}=""' for i in range(3000)) + "/>"
    try:
        glossary_tbx.parse_rows(_tbx(header=wide), "en", "de")
        _fail("1227 wide start tag was parsed")
    except glossary_tbx.TbxError as exc:
        _ok("attributes" in str(exc), f"1227 wide tag message {exc}")
    rows, _stats = _drain_tbx(_tbx(entries=5))
    _ok(len(rows) == 5, "1227 ordinary TBX rows")
    print(f"  1227 TBX import drops header elements, caps entries and markup (peak {peak}) OK")


def test_1237_strict_tbx_markup_budget():
    _ran("test_1237_strict_tbx_markup_budget")
    from app.services import _tbx_rng_worker, glossary_tbx

    data = _tbx(header="<hi/>" * 50_000)
    with _Segments(1000):
        try:
            glossary_tbx.validate_strict(data)
            _fail("1237 strict TBX over the markup budget was parsed")
        except glossary_tbx.TbxError as exc:
            _ok("too much markup for strict" in str(exc), f"1237 message {exc}")
    with open(_tbx_rng_worker.__file__, encoding="utf-8") as fh:
        src = fh.read()
    _ok("huge_tree=True" not in src and "RLIMIT_AS" in src, "1237 RNG child limits")
    print("  1237 strict TBX validation gets a markup budget; the RNG child a memory cap OK")


def _tmx(header_attrs="", body="", tuv_attrs=""):
    unit = (
        f'<tu><tuv xml:lang="en-US"{tuv_attrs}><seg>Hello</seg></tuv>'
        '<tuv xml:lang="de-DE"><seg>Hallo</seg></tuv></tu>'
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?><tmx version="1.4">'
        f'<header srclang="en-US"{header_attrs}/><body>{unit}{body}</body></tmx>'
    ).encode()


def _import_tmx(data):
    from sqlmodel import Session

    from app.db import engine
    from app.services import tm

    with Session(engine) as s:
        return tm.import_tmx(s, None, data, "en-US", "de-DE")


def test_1238_tmx_attributes_per_start_tag():
    _ran("test_1238_tmx_attributes_per_start_tag")
    import tracemalloc

    from app.services import seed_caps

    rep = _import_tmx(_tmx())
    _ok(rep["imported"] == 1, f"1238 normal TMX {rep}")
    many = "".join(f' a{i}=""' for i in range(300_000))
    for where, data in (("header", _tmx(header_attrs=many)), ("tuv", _tmx(tuv_attrs=many))):
        tracemalloc.start()
        try:
            _import_tmx(data)
            _fail(f"1238 {where} with 300k attributes imported")
        except seed_caps.InputLimitError as exc:
            _ok("attributes" in str(exc), f"1238 {where} message {exc}")
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        _ok(peak < 3_000_000, f"1238 {where} peak {peak} for {len(data)} bytes")
    print(f"  1238 TMX start tags are held to the attribute budget (peak {peak}) OK")


def test_1239_distinct_names_capped():
    _ran("test_1239_distinct_names_capped")
    from app.services import glossary_tbx, seed_caps

    for what, body in (
        ("elements", "".join(f"<e{i}/>" for i in range(5000))),
        ("attributes", "".join(f'<e a{i}=""/>' for i in range(5000))),
        ("namespaces", "".join(f'<e xmlns:p{i}="urn:{i}"/>' for i in range(5000))),
    ):
        try:
            _import_tmx(_tmx(body=body))
            _fail(f"1239 TMX of new {what} imported")
        except seed_caps.InputLimitError as exc:
            _ok("different element" in str(exc), f"1239 TMX {what} message {exc}")
        try:
            _drain_tbx(_tbx(header=body))
            _fail(f"1239 TBX of new {what} imported")
        except glossary_tbx.TbxError as exc:
            _ok("different element" in str(exc), f"1239 TBX {what} message {exc}")
    print("  1239 TMX and TBX imports cap distinct element/attribute/namespace names OK")


def _srx_doc(n_rules, after="(?:a|aa)*[^ax]"):
    rule = f'<rule break="yes"><beforebreak>a</beforebreak><afterbreak>{after}</afterbreak></rule>'
    return (
        '<srx version="2.0" xmlns="http://www.lisa.org/srx20"><header cascade="no"/><body>'
        f'<languagerules><languagerule languagerulename="d">{rule * n_rules}</languagerule>'
        '</languagerules><maprules><languagemap languagepattern=".*" languagerulename="d"/>'
        "</maprules></body></srx>"
    )


def test_1307_srx_budget_per_rule_rule_cap_document_budget():
    _ran("test_1307_srx_budget_per_rule_rule_cap_document_budget")
    from unittest.mock import patch

    from app.services import srx

    # 150 rules of about 20 ms each at one position: about 3 s before the budget was
    # looked at again; now the budget is checked before every rule.
    doc = srx.parse(_srx_doc(150))
    t0 = time.perf_counter()
    try:
        doc.segment_spans("a" * 24, "en", budget_s=0.3)
        _fail("1307 slow ruleset finished inside the budget")
    except srx.SrxError as exc:
        _ok("budget" in str(exc), f"1307 message {exc}")
    dt = time.perf_counter() - t0
    _ok(dt < 0.3 + srx._SRX_MATCH_TIMEOUT_S + 0.4, f"1307 paragraph took {dt:.2f}s")
    # A ruleset over the rule cap is refused at parse/upload validation.
    ok, msg = srx.validate(_srx_doc(srx._SRX_MAX_RULES + 1, after="x"))
    _ok(not ok and "rule limit" in msg, f"1307 rule cap: {msg}")
    _ok(srx.validate(_srx_doc(20, after="x"))[0], "1307 small ruleset refused")
    # One ingest's custom-rule time is budgeted as a whole: once it is spent the rest of
    # the paragraphs use the default rules and are recorded as fallbacks.
    doc = srx.parse(_srx_doc(1))
    with patch.object(srx, "_SRX_DOCUMENT_BUDGET_S", 0.3), srx.record_fallbacks() as fb:
        t0 = time.perf_counter()
        for i in range(100):
            srx.spans_with_default_fallback(doc, f"{i}" + "a" * 24, "en")
        dt = time.perf_counter() - t0
    _ok(len(fb) >= 50, f"1307 only {len(fb)} paragraphs fell back")
    _ok(dt < 1.5, f"1307 100 slow paragraphs took {dt:.2f}s")
    print(f"  1307 SRX budget checked per rule, rule cap, per-document budget ({dt:.2f}s) OK")


def test_1309_tabular_rows_cell_budget():
    _ran("test_1309_tabular_rows_cell_budget")
    import tracemalloc
    from unittest.mock import patch

    from app.services import tabular_import

    # 6,000 rows of 1,000 empty cells (6 MB): the whole table (about 50 MB of pointers)
    # was built before any budget ran. With the cap at 100,000 cells it is refused after
    # about 100 KB of the file.
    data = ("," * 999 + "\n").encode() * 6000
    _ok(tabular_import.MAX_CELLS >= 2 * tabular_import.MAX_ROWS, "1309 cap below 2 per row")
    with patch.object(tabular_import, "MAX_CELLS", 100_000):
        tracemalloc.start()
        try:
            tabular_import.tm_tmx(data, "tm.csv", "en-US", "de-DE")
            _fail("1309 a CSV of 6M empty cells was converted")
        except Exception as exc:
            _ok("cells" in str(exc), f"1309 message {exc}")
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
    _ok(peak < 3 * len(data), f"1309 peak {peak} for {len(data)} bytes")
    tmx = tabular_import.tm_tmx(b"source,target\nHello,Hallo\n", "tm.csv", "en-US", "de-DE")
    _ok(b"<seg>Hallo</seg>" in tmx, "1309 ordinary CSV TM converts")
    print(f"  1309 spreadsheet TM/glossary rows are held to a cell budget (peak {peak}) OK")


def main():
    test_1209_1213_declared_encoding_refused_before_parse()
    test_1266_zip_guard_streams_members()
    test_1210_xlsx_package_reads_only_guarded_parts()
    test_1227_tbx_import_element_budget()
    test_1237_strict_tbx_markup_budget()
    test_1238_tmx_attributes_per_start_tag()
    test_1239_distinct_names_capped()
    test_1307_srx_budget_per_rule_rule_cap_document_budget()
    test_1309_tabular_rows_cell_budget()
    defined = {
        n
        for n, v in globals().items()
        if n.startswith("test_") and isinstance(v, types.FunctionType)
    }
    missing = sorted(defined - set(_RAN))
    _ok(not missing, f"tests defined but not run: {missing}")
    print("SEC LOCOS4 OFFICEXML OK")


if __name__ == "__main__":
    main()
