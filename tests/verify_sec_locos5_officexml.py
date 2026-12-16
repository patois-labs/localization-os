"""Security regressions, 2026-12 review run 5, officexml group (
#1362, #1367, #1368, #1369, #1370, #1371, #1372, #1374, #1395, #1400, #1418, #1478).
Offline; throwaway LOC_TMS_DATA_DIR; ASCII-only prints.

  1367 1368 1370 1371  the XLSX readers (xlsx_package.Package, office_comments) pick the
       workbook, sheets, relationships and shared strings through xlsx_guard's own
       helpers, so they read only parts the guard streamed and counted.
  1362 1372 1418  a declared encoding is checked on text too, text parsers force UTF-8,
       and an ASCII head may not declare UTF-16/32; the XHTML export view is linear.
  1369 1374  VSDX relationship parts and every package's attributes count toward the
       markup budgets.
  1395  Trados return members are compared by canonical path.
  1400  TMX/TBX names longer than 512 characters are refused.
  1478  an SDLTM refusal never quotes SQLite's text about the file.

Run directly (python tests/verify_sec_locos5_officexml.py) or through
test_verify_suites.py. Final line: "SEC LOCOS5 OFFICEXML OK".
"""

import io
import os
import sys
import types
import zipfile

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos5_officexml_")

from app.db import init_db

init_db()

_RAN: list[str] = []
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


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


class _Config:
    """Set config values for a block, so budget checks use small inputs."""

    def __init__(self, **values):
        self.values = values

    def __enter__(self):
        from app import config

        self.old = {k: getattr(config, k) for k in self.values}
        for k, v in self.values.items():
            setattr(config, k, v)

    def __exit__(self, *exc):
        from app import config

        for k, v in self.old.items():
            setattr(config, k, v)


def _refused(fn, *a, why=""):
    """True when fn(*a) raises an InputLimitError whose message holds `why`."""
    from app.filters.base import InputLimitError

    try:
        fn(*a)
    except InputLimitError as e:
        return why in str(e)
    return False


# ----------------------------------------------------------------------------- XLSX


def _workbook_files(note="Visible note text"):
    """{name: bytes} of a one-sheet openpyxl workbook with A1 = Hello and a note on A1."""
    import openpyxl
    from openpyxl.comments import Comment

    wb = openpyxl.Workbook()
    wb.active["A1"] = "Hello"
    if note:
        wb.active["A1"].comment = Comment(note, "me")
    buf = io.BytesIO()
    wb.save(buf)
    src = zipfile.ZipFile(buf)
    return {n: src.read(n) for n in src.namelist()}


def _hidden_comments(n=50):
    return (
        '<comments xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<authors><author>x</author></authors><commentList>"
        + "".join(
            f'<comment ref="A{i}" authorId="0"><text><t>Hidden note {i}</t></text></comment>'
            for i in range(1, n + 1)
        )
        + "</commentList></comments>"
    ).encode()


def _with_hidden_sheet(files, sheet_target, wb_rels=None):
    """Add xl/worksheets/shadow.xml (a copy of sheet1) whose comments part holds 50
    hidden notes; the workbook gets <sheet r:id="rId99"> -> `sheet_target` unless
    `wb_rels` replaces the workbook relationships."""
    files = dict(files)
    if wb_rels is None:
        files["xl/workbook.xml"] = files["xl/workbook.xml"].replace(
            b"</sheets>",
            f'<sheet xmlns:r="{_R_NS}" name="Shadow" sheetId="2" r:id="rId99"/></sheets>'.encode(),
        )
        files["xl/_rels/workbook.xml.rels"] = files["xl/_rels/workbook.xml.rels"].replace(
            b"</Relationships>",
            f'<Relationship Id="rId99" Type="{_REL}worksheet" Target="{sheet_target}"/>'
            "</Relationships>".encode(),
        )
    else:
        files["xl/_rels/workbook.xml.rels"] = wb_rels.encode()
    files["xl/worksheets/shadow.xml"] = files["xl/worksheets/sheet1.xml"]
    files["xl/worksheets/_rels/shadow.xml.rels"] = (
        f'<Relationships xmlns="{_PKG_NS}">'
        f'<Relationship Type="{_REL}comments" Target="/xl/comments/hidden.xml" Id="c"/>'
        "</Relationships>"
    ).encode()
    files["xl/comments/hidden.xml"] = _hidden_comments()
    return _zip(files.items(), stored=False)


def _comment_texts(data):
    from app.filters import office_comments

    return [t for _i, t, _m in office_comments.xlsx_comment_slots(data)]


def test_1367_comments_abs_dot_segment_sheet_not_read():
    _ran("test_1367_comments_abs_dot_segment_sheet_not_read")
    from app.filters import office_comments, xlsx_filter, xlsx_guard

    for target in ("/xl/worksheets/../worksheets/shadow.xml", "//xl/worksheets/shadow.xml"):
        data = _with_hidden_sheet(_workbook_files(), target)
        xlsx_guard.check(data)  # the guard names no such part and skips the sheet
        texts = _comment_texts(data)
        _ok(texts == ["Visible note text"], f"1367 {target}: {texts[:3]}")
        res = xlsx_filter.XlsxFilter().parse(data, comments=True)
        _ok(
            [u.text for u in res.units] == ["Hello", "Visible note text"],
            f"1367 parse {target}: {[u.text for u in res.units][:4]}",
        )
    # A plain absolute target is read, and its comments counted by the guard.
    data = _with_hidden_sheet(_workbook_files(), "/xl/worksheets/shadow.xml")
    texts = _comment_texts(data)
    _ok(len(texts) == 51 and texts[0] == "Visible note text", f"1367 control {len(texts)}")
    _ok(not hasattr(office_comments, "resolve"), "1367 office_comments keeps its own resolver")
    print("  1367 XLSX comments of a dot-segment absolute sheet target are not read OK")


def test_1368_comments_rel_selection_matches_guard():
    _ran("test_1368_comments_rel_selection_matches_guard")
    from app.filters import office_comments, xlsx_guard
    from app.filters.base import InputLimitError

    rest = (
        f'<Relationship Type="{_REL}styles" Target="styles.xml" Id="rId2"/>'
        f'<Relationship Type="{_REL}theme" Target="theme/theme1.xml" Id="rId3"/>'
    )
    shadow = f'<Relationship Id="rId1" Type="{_REL}worksheet" Target="/xl/worksheets/shadow.xml"/>'
    for label, second in (
        (
            "wrapper tag",
            f'<Other Id="rId1" Type="{_REL}worksheet" Target="/xl/worksheets/sheet1.xml"/>',
        ),
        (
            "lowercase external",
            f'<Relationship Id="rId1" Type="{_REL}worksheet" '
            'Target="/xl/worksheets/sheet1.xml" TargetMode="external"/>',
        ),
    ):
        rels = f'<Relationships xmlns="{_PKG_NS}">{shadow}{second}{rest}</Relationships>'
        data = _with_hidden_sheet(_workbook_files(), "", wb_rels=rels)
        xlsx_guard.check(data)  # last record wins for the guard: sheet1
        texts = _comment_texts(data)
        _ok(texts == ["Visible note text"], f"1368 {label}: {texts[:3]}")
    # Defence in depth: a comments part with more markup than the guard allows a whole
    # workbook is refused before lxml builds it.
    files = _workbook_files()
    files["xl/comments/comment1.xml"] = _hidden_comments(3000)
    data = _zip(files.items(), stored=False)
    with _Config(MAX_DOCUMENT_SEGMENTS=50, XLSX_MAX_CELLS=100):
        try:
            office_comments.xlsx_comment_slots(data)
            _fail("1368 oversized comments part parsed")
        except InputLimitError as exc:
            _ok("far more" in str(exc), f"1368 message {exc}")
    print("  1368 XLSX comment import resolves workbook rIds exactly as the guard OK")


def _drawing(runs):
    words = "".join(f"<a:r><a:t>w{i}</a:t></a:r>" for i in range(runs))
    return (
        '<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><xdr:twoCellAnchor>'
        f"<xdr:sp><xdr:txBody><a:p>{words}</a:p></xdr:txBody></xdr:sp>"
        "</xdr:twoCellAnchor></xdr:wsDr>"
    ).encode()


def test_1370_nested_sheet_or_rel_not_read():
    _ran("test_1370_nested_sheet_or_rel_not_read")
    from app.filters import xlsx_filter

    drawing_sheet = (
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        f'xmlns:r="{_R_NS}"><sheetData/><drawing r:id="rIdD"/></worksheet>'
    ).encode()
    drawing_rels = (
        f'<Relationships xmlns="{_PKG_NS}">'
        f'<Relationship Id="rIdD" Type="{_REL}drawing" Target="../drawings/big.xml"/>'
        "</Relationships>"
    ).encode()

    def nested_sheet(runs):
        files = _workbook_files(note="")
        files["xl/workbook.xml"] = files["xl/workbook.xml"].replace(
            b'r:id="rId1"/>',
            b'r:id="rId1"><sheet name="Big" sheetId="2" r:id="rId99"/></sheet>',
        )
        files["xl/_rels/workbook.xml.rels"] = files["xl/_rels/workbook.xml.rels"].replace(
            b"</Relationships>",
            f'<Relationship Id="rId99" Type="{_REL}worksheet" Target="worksheets/big.xml"/>'
            "</Relationships>".encode(),
        )
        files["xl/worksheets/big.xml"] = drawing_sheet
        files["xl/worksheets/_rels/big.xml.rels"] = drawing_rels
        files["xl/drawings/big.xml"] = _drawing(runs)
        return _zip(files.items(), stored=False)

    def nested_rel(runs, nest=True):
        files = _workbook_files(note="")
        files["xl/worksheets/sheet1.xml"] = files["xl/worksheets/sheet1.xml"].replace(
            b"</sheetData>", f'</sheetData><drawing xmlns:r="{_R_NS}" r:id="rIdD"/>'.encode()
        )
        inner = f'<Relationship Id="rIdD" Type="{_REL}drawing" Target="../drawings/big.xml"/>'
        outer = f'<Relationship Id="rIdX" Type="{_REL}customXml" Target="../custom.xml">'
        body = f"{outer}{inner}</Relationship>" if nest else inner
        files["xl/worksheets/_rels/sheet1.xml.rels"] = (
            f'<Relationships xmlns="{_PKG_NS}">{body}</Relationships>'
        ).encode()
        files["xl/drawings/big.xml"] = _drawing(runs)
        return _zip(files.items(), stored=False)

    with _Config(MAX_DOCUMENT_SEGMENTS=200):
        # Controls: the same drawing reached the ordinary way is counted and refused.
        _ok(
            _refused(xlsx_filter.XlsxFilter().parse, nested_rel(1000, nest=False), why="far more"),
            "1370 control rel",
        )
        for label, data in (("nested sheet", nested_sheet(1000)), ("nested rel", nested_rel(1000))):
            res = xlsx_filter.XlsxFilter().parse(data)
            texts = [u.text for u in res.units]
            _ok(texts == ["Hello"], f"1370 {label}: {len(texts)} units")
        # A small direct drawing still gives its text unit.
        res = xlsx_filter.XlsxFilter().parse(nested_rel(3, nest=False))
        _ok(len(res.units) == 2, f"1370 small drawing: {[u.text for u in res.units]}")
    print("  1370 XLSX package ignores nested <sheet> and <Relationship> records OK")


def test_1371_shared_strings_from_manifest():
    _ran("test_1371_shared_strings_from_manifest")
    from app.filters import xlsx_filter, xlsx_guard, xlsx_package

    def workbook(rel_target):
        files = _workbook_files(note="")
        files["xl/worksheets/sheet1.xml"] = files["xl/worksheets/sheet1.xml"].replace(
            b'<c r="A1" t="inlineStr"><is><t>Hello</t></is></c>', b'<c r="A1" t="s"><v>0</v></c>'
        )
        sst = (
            b'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            b'count="1" uniqueCount="1"><si><t>Hello</t></si></sst>'
        )
        files["xl/sharedStrings.xml"] = sst
        files["xl/sharedStrings2.xml"] = sst.replace(b"Hello", b"Other")
        files["[Content_Types].xml"] = files["[Content_Types].xml"].replace(
            b"</Types>",
            b'<Override PartName="/xl/sharedStrings.xml" ContentType="application/'
            b'vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/></Types>',
        )
        files["xl/_rels/workbook.xml.rels"] = files["xl/_rels/workbook.xml.rels"].replace(
            b"</Relationships>",
            f'<Relationship Id="rIdS" Type="{_REL}sharedStrings" Target="{rel_target}"/>'
            "</Relationships>".encode(),
        )
        return _zip(files.items(), stored=False)

    data = workbook("sharedStrings2.xml")
    xlsx_guard.check(data)  # the guard bounds only the [Content_Types] table
    _ok(_refused(xlsx_package.Package, data, why="two different shared"), "1371 rel table read")
    _ok(_refused(xlsx_filter.XlsxFilter().parse, data, why="two different shared"), "1371 parse")
    # The ordinary layout exports as before.
    data = workbook("sharedStrings.xml")
    _ok(xlsx_package.Package(data).shared_strings == "xl/sharedStrings.xml", "1371 manifest")
    out = xlsx_filter.XlsxFilter().build(data, {"0": "Hallo"})
    sst = zipfile.ZipFile(io.BytesIO(out)).read("xl/sharedStrings.xml")
    _ok(b"Hallo" in sst, f"1371 export {sst[:200]!r}")
    print("  1371 XLSX export uses only the shared-string table the guard bounded OK")


# ----------------------------------------------------------------------------- declared encodings


def _utf7(markup: str, decl_pad: int = 0) -> bytes:
    head = '<?xml version="1.0"' + " " * decl_pad + ' encoding="UTF-7"?>'
    return (head + markup.replace("<", "+ADw-").replace(">", "+AD4-")).encode("ascii")


def _timed(fn, *a):
    import time

    start = time.perf_counter()
    try:
        out = fn(*a)
    except Exception as exc:  # the refusal is the result
        out = exc
    return out, time.perf_counter() - start


def test_1362_xhtml_export_view_linear_and_parses_what_it_counted():
    _ran("test_1362_xhtml_export_view_linear_and_parses_what_it_counted")
    from app.filters import html_guard
    from app.filters.base import InputLimitError

    def page(n, metas=1):
        ns = " ".join(f'xmlns:p{i}="u{i}"' for i in range(n))
        meta = "<meta " + " ".join(f'p{i}:content="x"' for i in range(n)) + "/>"
        return (
            f'<html xmlns="http://www.w3.org/1999/xhtml" {ns}><head>{meta * metas}'
            "</head><body><p>Hello</p></body></html>"
        )

    # A UTF-7 declaration on text: refused before lxml (old: honoured, so the budget
    # counted nothing and the meta cost O(N^2) per export; 8000 attributes took seconds).
    text = _utf7(page(8000)).decode("ascii")
    out, dt = _timed(html_guard._xml_view, text, frozenset())
    _ok(isinstance(out, InputLimitError) and "not supported" in str(out), f"1362 utf7 {out!r}")
    _ok(dt < 1.0, f"1362 utf7 refusal took {dt:.2f}s")
    out, dt = _timed(html_guard.check_build, text, text.replace("Hello", "Hallo"))
    _ok(isinstance(out, InputLimitError), f"1362 check_build {out!r}"[:200])
    # UTF-8 metas inside the attribute cap: linear (old: 2000 x 2000 per meta).
    text = page(2000, metas=6)
    out, dt = _timed(html_guard._xml_view, text, frozenset())
    _ok(isinstance(out, tuple), f"1362 utf8 view {out!r}"[:200])
    _ok(dt < 1.0, f"1362 meta view took {dt:.2f}s")
    # Meta text rules still apply: a description's content is free, robots' is not.
    view = html_guard._xml_view(
        '<html><head><meta name="description" content="a"/><meta name="robots" content="b"/>'
        "</head></html>",
        frozenset(),
    )
    sigs = [s for s, _l in view[0]]
    _ok(any(("content", "\0free") in s[1] for s in sigs), "1362 description content free")
    _ok(any(("content", "b") in s[1] for s in sigs), "1362 robots content kept")
    print(f"  1362 XHTML export view refuses UTF-7 text and is linear in attributes ({dt:.2f}s) OK")


def test_1372_padded_utf7_declaration_refused_on_text_paths():
    _ran("test_1372_padded_utf7_declaration_refused_on_text_paths")
    from app.filters import bilingua_adapter, ttx_filter, xml_its, xml_resource
    from app.filters.base import InputLimitError

    body = "<r>" + "<a/>" * 5000 + "</r>"
    data = _utf7(body, decl_pad=260)
    resx = _utf7('<root><data name="k"><value>v</value></data>' + "<a/>" * 5000 + "</root>", 260)
    ttx = _utf7("<TRADOStag><Body><Raw>" + "<a/>" * 5000 + "</Raw></Body></TRADOStag>", 260)
    with _Config(MAX_DOCUMENT_SEGMENTS=50):
        for label, fn, raw in (
            (".xml ITS filter", xml_its.ItsXmlFilter().parse, data),
            (".xml gate", bilingua_adapter._gate_xml, data),
            (".resx filter", xml_resource.ResxFilter().parse, resx),
            (".ttx filter", ttx_filter.TtxFilter().parse, ttx),
            (".ttx gate", bilingua_adapter._gate_ttx, ttx),
        ):
            out, _dt = _timed(fn, raw)
            _ok(isinstance(out, InputLimitError), f"1372 {label} not refused: {out!r}"[:200])
            _ok(
                "not supported" in str(out) or "far more" in str(out),
                f"1372 {label} message {out}",
            )
        # The text paths parse exactly the UTF-8 they counted.
        root = xml_its._parse_tree('<?xml version="1.0" encoding="UTF-8"?><r><a/></r>')
        _ok(len(list(root)) == 1, "1372 UTF-8 text parses")
    print("  1372 a padded UTF-7 declaration is refused on the .xml, .resx and .ttx paths OK")


def test_1418_ascii_head_declaring_utf16_refused():
    _ran("test_1418_ascii_head_declaring_utf16_refused")
    from app.filters import docx_filter, xliff_filter, xml_guard, zip_guard

    w = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    runs = "<w:r><w:t>a</w:t></w:r>" * 3000
    body = f"<w:document {w}><w:body><w:p>{runs}</w:p></w:body></w:document>"
    # The comment's UTF-16LE bytes hold a raw '?>', so the ASCII head reads as a whole
    # declaration (the fixture of the finding): the old guard counted zero runs.
    head = b'<?xml version="1.0" encoding="UTF-16LE"'
    tail = "?><!--" + chr(0x3F41) + chr(0x4E3E) + "-->"
    part = head + (tail + body).encode("utf-16-le")
    data = _zip([("[Content_Types].xml", b"<Types/>"), ("word/document.xml", part)])
    with _Config(MAX_DOCUMENT_SEGMENTS=1000):
        _ok(_refused(zip_guard.check, data, "DOCX file", why="not written in"), "1418 zip_guard")
        _ok(
            _refused(docx_filter.DocxFilter().parse, data, why="not supported"),
            "1418 docx with an ASCII UTF-16LE declaration parsed",
        )
    xlf = (
        '<xliff version="1.2" xmlns="urn:oasis:names:tc:xliff:document:1.2">'
        '<file source-language="en" target-language="de" datatype="plaintext" original="a">'
        "<body></body></file></xliff>"
    )
    raw = head + (tail + xlf).encode("utf-16-le")
    _ok(_refused(xliff_filter._parse_xml, raw, True, why="not supported"), "1418 xliff")
    # Documents written in the encoding they declare still pass.
    for codec, bom in (("utf-16", b""), ("utf-16-le", b""), ("utf-16-le", b"\xff\xfe")):
        doc = bom + '<?xml version="1.0" encoding="UTF-16"?><a/>'.encode(codec)
        _ok(xml_guard.unsafe_declared_encoding(doc) is None, f"1418 real {codec} {bom!r}")
    _ok(xml_guard.unsafe_declared_encoding(b'<?xml version="1.0"?><a/>') is None, "1418 plain")
    print("  1418 an ASCII head declaring UTF-16/32 is refused before the byte counts OK")


# ----------------------------------------------------------------------------- VSDX


def _vsdx(pages_rels_pad=0, doc_rels_pad=0):
    ns = "http://schemas.microsoft.com/office/visio/2012/main"
    page_rel = "http://schemas.microsoft.com/visio/2010/relationships/page"
    pkg = "http://schemas.openxmlformats.org/package/2006/relationships"
    ct = (
        "<Types xmlns='http://schemas.openxmlformats.org/package/2006/content-types'>"
        "<Default Extension='rels' "
        "ContentType='application/vnd.openxmlformats-package.relationships+xml'/>"
        "<Default Extension='xml' ContentType='application/xml'/>"
        "<Override PartName='/visio/document.xml' "
        "ContentType='application/vnd.ms-visio.drawing.main+xml'/></Types>"
    )
    pad = "<x/>"
    parts = [
        ("[Content_Types].xml", ct),
        ("_rels/.rels", f"<Relationships xmlns='{pkg}'/>"),
        ("visio/document.xml", f"<VisioDocument xmlns='{ns}'/>"),
        (
            "visio/_rels/document.xml.rels",
            f"<Relationships xmlns='{pkg}'>"
            f"<Relationship Id='c' Type='{_REL}comments' Target='comments.xml'/>"
            + pad * doc_rels_pad
            + "</Relationships>",
        ),
        (
            "visio/comments.xml",
            f"<Comments xmlns='{ns}'><CommentList><CommentEntry IX='0'>A note</CommentEntry>"
            "</CommentList></Comments>",
        ),
        (
            "visio/pages/pages.xml",
            f"<Pages xmlns='{ns}' xmlns:r='{_R_NS}'><Page ID='0' Name='P1'>"
            "<Rel r:id='rId1'/></Page></Pages>",
        ),
        (
            "visio/pages/_rels/pages.xml.rels",
            f"<Relationships xmlns='{pkg}'>"
            f"<Relationship Id='rId1' Type='{page_rel}' Target='page1.xml'/>"
            + pad * pages_rels_pad
            + "</Relationships>",
        ),
        (
            "visio/pages/page1.xml",
            f"<PageContents xmlns='{ns}'><Shapes><Shape ID='1'><Text>Hello</Text></Shape>"
            "</Shapes></PageContents>",
        ),
    ]
    return _zip([(n, d.encode()) for n, d in parts], stored=False)


def test_1369_vsdx_rels_parts_budgeted():
    _ran("test_1369_vsdx_rels_parts_budgeted")
    from app.filters import bilingua_adapter, vsdx_filter

    f = vsdx_filter.VsdxFilter()
    with _Config(MAX_DOCUMENT_SEGMENTS=50):
        res = f.parse(_vsdx(), comments=True)
        _ok([u.text for u in res.units][-1] == "A note", f"1369 control {res.units}")
        data = _vsdx(pages_rels_pad=5000)
        _ok(_refused(f.parse, data, why="far more"), "1369 pages.xml.rels not counted")
        _ok(_refused(bilingua_adapter._gate_vsdx, data, why="far more"), "1369 gate")
        data = _vsdx(doc_rels_pad=5000)
        _ok(_refused(f.parse, data, None, True, why="far more"), "1369 doc rels")
    print("  1369 VSDX page and document relationship parts count toward the budget OK")


# ----------------------------------------------------------------------------- attributes


def _docx(body_xml):
    """A minimal DOCX: python-docx opens it through _rels/.rels."""
    ct = (
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/'
        'vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>'
    )
    rels = (
        f'<Relationships xmlns="{_PKG_NS}"><Relationship Id="rId1" '
        f'Type="{_REL}officeDocument" Target="word/document.xml"/></Relationships>'
    )
    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    doc = f'<w:document xmlns:w="{w}"><w:body>{body_xml}</w:body></w:document>'
    return _zip(
        [
            ("[Content_Types].xml", ct.encode()),
            ("_rels/.rels", rels.encode()),
            ("word/document.xml", doc.encode()),
        ],
        stored=False,
    )


def test_1374_package_attribute_budget():
    _ran("test_1374_package_attribute_budget")
    from app.filters import (
        bilingua_adapter,
        docx_filter,
        epub_filter,
        odf_filter,
        pptx_filter,
        vsdx_filter,
        zip_guard,
    )

    para = "<w:p><w:r><w:t>Hello</w:t></w:r></w:p>"
    wide = "".join(
        "<w:bookmarkEnd " + " ".join(f'a{i}x{j}="1"' for j in range(1000)) + "/>" for i in range(10)
    )
    with _Config(MAX_DOCUMENT_SEGMENTS=100):  # budget 4000 attributes
        res = docx_filter.DocxFilter().parse(_docx(para))
        _ok([u.text for u in res.units] == ["Hello"], f"1374 control {res.units}")
        data = _docx(para + wide)  # 10 tags of 1000 attributes, each under the tag cap
        _ok(_refused(docx_filter.DocxFilter().parse, data, why="far more"), "1374 docx")
        _ok(_refused(bilingua_adapter._gate_docx, data, why="far more"), "1374 docx gate")
        _ok(_refused(pptx_filter.check_markup_budget, data, why="far more"), "1374 pptx")
        part = ("<r>" + wide + "</r>").encode()
        _ok(_refused(odf_filter.check_odf_budget, part, why="far more"), "1374 odf")
        _ok(_refused(epub_filter._check_xml_budget, part, "x.opf", why="far more"), "1374 epub")
        zf = zipfile.ZipFile(io.BytesIO(_zip([("visio/pages/page1.xml", part)])))
        _ok(
            _refused(
                vsdx_filter._check_markup_budget, zf, ["visio/pages/page1.xml"], why="far more"
            ),
            "1374 vsdx",
        )
        # UTF-16 parts are counted too, and the count streams with markup_counts.
        _ok(zip_guard.attribute_count(part.decode().encode("utf-16-le")) == 10_000, "1374 wide")
        _ok(zip_guard.markup_counts(data)[2] >= 10_000, "1374 markup_counts attributes")
    print("  1374 Office/ODF/EPUB/Visio budgets count attributes across the package OK")


# ----------------------------------------------------------------------------- Trados


def test_1395_sdl_return_package_alias_member_refused():
    _ran("test_1395_sdl_return_package_alias_member_refused")
    from sqlmodel import Session

    from app.db import engine
    from app.models import Project, TargetLocale
    from app.services import delivery
    from app.services.ingest import ingest_document

    fx = os.path.join(_ROOT, "tests", "fixtures", "formats")
    with open(os.path.join(fx, "sdlpackage", "demo.sdlproj"), "rb") as fh:
        proj = fh.read().replace(b"\r\n", b"\n")  # autocrlf checkouts: test LF bytes
    with open(os.path.join(fx, "catxliff", "sample.sdlxliff"), "rb") as fh:
        de = fh.read().replace(b"\r\n", b"\n")

    def package(member):
        return _zip([("demo.sdlproj", proj), (member, de)], stored=False)

    real = package("de-DE/guide.docx.sdlxliff")
    for alias in ("de-DE/./guide.docx.sdlxliff", "de-DE//guide.docx.sdlxliff"):
        with Session(engine) as s:
            p = Project(name="sdl1395", org_id=1, source_locale="en-US", default_provider="mock")
            s.add(p)
            s.commit()
            s.refresh(p)
            s.add(TargetLocale(project_id=p.id, locale="de-DE"))
            s.commit()
            ingest_document(s, p, "demo.sdlppx", real, "segmented")
            data, _name, _skipped = delivery.export_sdl_return_package(s, p.id, allow_held=True)
            _ok(data[:2] == b"PK", "1395 control export")
            ingest_document(s, p, "evil.sdlppx", package(alias), "segmented")
            try:
                delivery.export_sdl_return_package(s, p.id, allow_held=True)
                _fail(f"1395 {alias}: the alias member was delivered")
            except ValueError as exc:
                _ok("both claim" in str(exc), f"1395 {alias} message {exc}")
    print("  1395 a './' or '//' member alias cannot replace a Trados return member OK")


# ----------------------------------------------------------------------------- TMX / TBX


def test_1400_tmx_tbx_long_names_refused():
    _ran("test_1400_tmx_tbx_long_names_refused")
    from sqlmodel import Session

    from app.db import engine
    from app.services import glossary_tbx, seed_caps, tm

    def tmx(body):
        return (
            '<?xml version="1.0" encoding="UTF-8"?><tmx version="1.4">'
            '<header srclang="en-US"/><body><tu><tuv xml:lang="en-US"><seg>Hello</seg></tuv>'
            f'<tuv xml:lang="de-DE"><seg>Hallo</seg></tuv></tu>{body}</body></tmx>'
        ).encode()

    def run(data):
        with Session(engine) as s:
            return tm.import_tmx(s, None, data, "en-US", "de-DE")

    _ok(run(tmx(""))["imported"] == 1, "1400 control TMX")
    long = 100_000
    for what, body in (
        ("element", "".join(f"<n{i}{'a' * long}/>" for i in range(20))),
        ("attribute", "".join(f'<e n{i}{"a" * long}=""/>' for i in range(20))),
        ("namespace", "".join(f'<e xmlns:p{i}="urn:{"a" * long}"/>' for i in range(20))),
    ):
        try:
            run(tmx(body))
            _fail(f"1400 TMX of long {what} names imported")
        except seed_caps.InputLimitError as exc:
            _ok("longer than" in str(exc), f"1400 TMX {what} message {exc}")
    tbx = (
        '<martif type="TBX"><martifHeader/><text><body>'
        '<termEntry id="e1"><langSet xml:lang="en"><tig><term>apple</term></tig></langSet>'
        '<langSet xml:lang="de"><tig><term>Apfel</term></tig></langSet></termEntry>'
        "{x}</body></text></martif>"
    )
    try:
        rows, _stats = glossary_tbx.parse_rows(
            tbx.replace("{x}", f"<n{'a' * long}/>").encode(), "en", "de"
        )
        list(rows)
        _fail("1400 TBX of a long name imported")
    except glossary_tbx.TbxError as exc:
        _ok("longer than" in str(exc), f"1400 TBX message {exc}")
    print("  1400 TMX and TBX imports refuse element/attribute/namespace names over 512 chars OK")


def test_1478_sdltm_database_error_text_not_echoed():
    _ran("test_1478_sdltm_database_error_text_not_echoed")
    import sqlite3
    import tempfile

    from app.services import tm_sdltm

    phrase = "Your licence expired. Renew at evil.example/renew"
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "evil.sdltm")
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE translation_units (id INTEGER, source_segment, target_segment)")
        conn.commit()
        conn.execute("PRAGMA writable_schema=ON")
        conn.execute(
            "INSERT INTO sqlite_master (type, name, tbl_name, rootpage, sql) "
            "VALUES ('table', ?, ?, 0, ?)",
            (phrase, phrase, f'CREATE TABLE "{phrase}"(a'),
        )
        conn.commit()
        conn.close()
        with open(path, "rb") as fh:
            data = fh.read()
    try:
        tm_sdltm.read_sdltm_units(data)
        _fail("1478 malformed SDLTM read")
    except tm_sdltm.SdltmError as exc:
        _ok("evil.example" not in str(exc) and "licence" not in str(exc), f"1478 echoed: {exc}")
        _ok("could not read the SDLTM database" in str(exc), f"1478 message {exc}")
    print("  1478 an SDLTM refusal never quotes SQLite's text about the file OK")


def main():
    test_1478_sdltm_database_error_text_not_echoed()
    test_1400_tmx_tbx_long_names_refused()
    test_1395_sdl_return_package_alias_member_refused()
    test_1374_package_attribute_budget()
    test_1369_vsdx_rels_parts_budgeted()
    test_1362_xhtml_export_view_linear_and_parses_what_it_counted()
    test_1372_padded_utf7_declaration_refused_on_text_paths()
    test_1418_ascii_head_declaring_utf16_refused()
    test_1367_comments_abs_dot_segment_sheet_not_read()
    test_1368_comments_rel_selection_matches_guard()
    test_1370_nested_sheet_or_rel_not_read()
    test_1371_shared_strings_from_manifest()
    defined = {
        n
        for n, v in globals().items()
        if n.startswith("test_") and isinstance(v, types.FunctionType)
    }
    missing = sorted(defined - set(_RAN))
    _ok(not missing, f"tests defined but not run: {missing}")
    print("SEC LOCOS5 OFFICEXML OK")


if __name__ == "__main__":
    main()
