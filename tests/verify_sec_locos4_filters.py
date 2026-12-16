"""Security regressions, 2026-12 review run 4, filters group (#1196,
#1197, #1200-#1202, #1206-#1208, #1211, #1212, #1226, #1257-#1259, #1262).
Offline; throwaway LOC_TMS_DATA_DIR; ASCII-only prints.

Each CPU or memory finding is checked with a test whose input took seconds (or gigabytes) on
the old code and is fast and small now, plus a behaviour check that ordinary files still work.

Run directly (python tests/verify_sec_locos4_filters.py) or through test_verify_suites.py.
Final line: "SEC LOCOS4 FILTERS OK".
"""

import os
import plistlib
import sys
import time
import types

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos4_filters_")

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


def _timed(fn, *a, **kw):
    t0 = time.perf_counter()
    try:
        out = fn(*a, **kw)
    except Exception as e:  # a refusal is fine: only the time matters for these checks
        out = e
    return out, time.perf_counter() - t0


def _refused(fn, *a, why=""):
    """True when fn(*a) is refused with an InputLimitError whose message holds `why`."""
    from app.filters.base import InputLimitError

    try:
        fn(*a)
    except InputLimitError as e:
        return why in str(e)
    return False


# Budget for one hostile call. The old code took several seconds on every input below.
FAST_S = 0.5


def test_1196_bplist_shared_references_charged():
    _ran("test_1196_bplist_shared_references_charged")
    from app.filters.apple_filter import PlistFilter

    flt = PlistFilter()
    d = {"Title": "Hello world prose sentence. " * 3500}  # about 98 KB of text
    hostile = plistlib.dumps({"items": [d] * 1000}, fmt=plistlib.FMT_BINARY)
    _ok(len(hostile) < 200_000, f"1196 payload size {len(hostile)}")
    _ok(_refused(flt.parse, hostile, why="repeats the same values"), "1196 parse not refused")
    _ok(_refused(flt.records, hostile, why="repeats"), "1196 records not refused")
    big_key = plistlib.dumps(
        {"items": [{"k" * 1_000_000: "Hello world"}] * 100}, fmt=plistlib.FMT_BINARY
    )
    _ok(_refused(flt.records, big_key, why="repeats"), "1196 shared 1 MB key not refused")
    # Ordinary binary plists, including the short strings plistlib shares, still read.
    obj = {"items": [{"Title": "Hello there friend", "Kind": "Yes"} for _ in range(300)]}
    res = flt.parse(plistlib.dumps(obj, fmt=plistlib.FMT_BINARY))
    xml_res = flt.parse(plistlib.dumps(obj))
    _ok(
        [u.text for u in res.units] == [u.text for u in xml_res.units] and len(res.units) == 600,
        f"1196 normal binary plist units: {len(res.units)}",
    )
    print("  1196 binary plist shared references are charged per reference OK")


def test_1197_plist_not_prose_linear():
    _ran("test_1197_plist_not_prose_linear")
    from app.filters import apple_filter
    from app.filters.apple_filter import PlistFilter

    value = "a" + "_" * 15_000 + "!"  # old regex: about 4 s
    _out, dt = _timed(apple_filter._NOT_PROSE.match, value)
    _ok(dt < FAST_S, f"1197 _NOT_PROSE took {dt:.2f}s")
    xml = (
        '<?xml version="1.0"?><plist version="1.0"><dict><key>k</key><string>'
        + value
        + "</string></dict></plist>"
    ).encode()
    _out, dt = _timed(PlistFilter().records, xml)
    _ok(dt < FAST_S, f"1197 records took {dt:.2f}s")
    for ident, prose in (
        ("my_snake_case", False),
        ("__a", False),
        ("_a", True),
        ("a_", True),
        ("Hello world", True),
        ("com.example.app", False),
        ("camelCase", False),
    ):
        _ok(
            (not apple_filter._NOT_PROSE.match(ident)) == prose,
            f"1197 classification changed for {ident}",
        )
    print("  1197 plist _NOT_PROSE snake_case match is linear OK")


def test_1200_email_mime_fields_bounded_and_parsed_once():
    _ran("test_1200_email_mime_fields_bounded_and_parsed_once")
    from app.filters import email_filter
    from app.filters.email_filter import EmailFilter, EmailLimitError

    # The old code took about 5 s on a 64 KB Content-Type (and repeated it on export).
    for name, val in (
        ("Content-Type", "text/plain" + ";a=b" * 16000),
        ("Content-Disposition", "inline" + ";a=b" * 16000),
        ("content-TRANSFER-encoding", "7bit" + " x" * 32000),
    ):
        data = f"From: a@b\r\nSubject: hi\r\n{name}: {val}\r\n\r\nHello world.\r\n".encode()
        out, dt = _timed(email_filter._walk, data)
        _ok(isinstance(out, EmailLimitError), f"1200 {name} not refused: {out!r}")
        _ok(dt < FAST_S, f"1200 {name} took {dt:.2f}s")
    # Many parts each under the field cap: refused on the message-wide total.
    ct = "text/plain; a=b " + "(x)" * 1300
    parts = "".join(f"--B\r\nContent-Type: {ct}\r\n\r\nHello.\r\n" for _ in range(40))
    data = (
        "From: a@b\r\nContent-Type: multipart/mixed; boundary=B\r\n\r\n" + parts + "--B--\r\n"
    ).encode()
    out, dt = _timed(email_filter._walk, data)
    _ok(isinstance(out, EmailLimitError), f"1200 total not refused: {out!r}")
    _ok(dt < 4, f"1200 total took {dt:.2f}s")
    # An ordinary message: same slots, flowed/charset/boundary still read.
    ok = (
        b"From: a@b\r\nSubject: Hello there\r\nContent-Type: multipart/alternative; boundary=XY\r\n"
        b"\r\n--XY\r\nContent-Type: text/plain; charset=utf-8; format=flowed\r\n"
        b"Content-Transfer-Encoding: 8bit\r\n\r\nHello world.\r\n"
        b"--XY\r\nContent-Type: text/html; charset=utf-8\r\n"
        b"Content-Disposition: inline\r\n\r\n<p>Hello world.</p>\r\n--XY--\r\n"
    )
    _top, slots, _eol = email_filter._walk(ok)
    _ok([s.kind for s in slots] == ["subject", "plain", "html"], f"1200 slots {slots}")
    _ok(slots[1].flowed and slots[1].codec == "utf-8", "1200 flowed/charset lost")
    res = EmailFilter().parse(ok)
    out = EmailFilter().build(ok, {str(i): u.text for i, u in enumerate(res.units)})
    _ok(out == ok, "1200 identity build changed the message")
    print("  1200 email MIME fields are bounded and parsed once OK")


def test_1257_email_subject_decode_bounded():
    _ran("test_1257_email_subject_decode_bounded")
    from app.filters import email_filter

    # Old code: about 1.4 s for 64 KB of unclosed encoded words (quadratic).
    data = ("From: a@b\r\nSubject: " + "=?a?q?x" * 9400 + "\r\n\r\nHello world.\r\n").encode()
    out, dt = _timed(email_filter._walk, data)
    _ok(dt < 0.3, f"1257 took {dt:.2f}s")
    _ok([s.kind for s in out[1]] == ["plain"], f"1257 long encoded subject offered: {out!r}"[:200])
    ok = b"From: a@b\r\nSubject: =?utf-8?q?Hola_mundo?=\r\n\r\nHello world.\r\n"
    _top, slots, _eol = email_filter._walk(ok)
    _ok(slots[0].kind == "subject" and slots[0].text == "Hola mundo", "1257 normal subject")
    print("  1257 email Subject decode is bounded OK")


def test_1201_fluent_line_start_not_shadowed():
    _ran("test_1201_fluent_line_start_not_shadowed")
    import inspect

    from app.filters import fluent_filter
    from app.filters.fluent_filter import FluentFilter

    src = inspect.getsource(fluent_filter)
    _ok(src.count("def _line_start(") == 1, "1201 _line_start defined more than once")
    # LF-only text with a large prefix: the old module-level version scanned back to 0 for
    # the CR on every call (about 2 s here).
    text = "# " + "x" * 10_000_000 + "\n" + "m = hi\n" * 3000
    base = 10_000_003
    t0 = time.perf_counter()
    for i in range(3000):
        _ok(fluent_filter._line_start(text, base + 7 * i + 3) == base + 7 * i, "1201 line start")
    dt = time.perf_counter() - t0
    _ok(dt < FAST_S, f"1201 _line_start took {dt:.2f}s")
    # CR-only and CRLF line starts still found.
    _ok(fluent_filter._line_start("a\rbc", 3) == 2, "1201 CR line start")
    _ok(fluent_filter._line_start("a\r\nbc", 4) == 3, "1201 CRLF line start")
    res = FluentFilter().parse(
        b"hello = Hello world\ncount = { $n ->\n    [one] One\n   *[other] Many\n}\n"
    )
    _ok(len(res.units) >= 2, f"1201 fluent units {len(res.units)}")
    print("  1201 Fluent _line_start is the linear one OK")


def test_1202_html_guard_nested_foreign_bodies_linear():
    _ran("test_1202_html_guard_nested_foreign_bodies_linear")
    import tracemalloc

    from app.filters import html_guard

    page = "<p>Hello world</p><svg>" + "<script>" * 6000
    tracemalloc.start()
    try:
        view = html_guard.browser_view(page)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    kept = sum(len(b[2]) for b in view.bodies)
    # Old code kept a slice per nesting level: 144M characters here.
    _ok(kept <= len(page), f"1202 kept {kept} body characters for a {len(page)} page")
    _ok(peak < 30_000_000, f"1202 peak {peak / 1e6:.1f} MB")
    # A changed nested foreign script body is still refused; a translated <p> is not.
    before = "<svg><script>a<script>b</script>q</script></svg><p>Hello</p>"
    html_guard.check_build(before, before.replace("Hello", "Hola"))
    try:
        html_guard.check_build(before, before.replace(">b<", ">c<"))
        _fail("1202 changed nested svg script body not refused")
    except html_guard.UnsafeMarkupRefused:
        pass
    print("  1202 html_guard keeps only outermost foreign script bodies OK")


def test_1206_mif_pair_fonts_bounded_stack():
    _ran("test_1206_mif_pair_fonts_bounded_stack")
    from app.filters import mif_filter
    from app.filters.mif_filter import MifFilter

    def para(fonts):
        return (
            "<MIFFile 2015>\n<Para <PgfTag `Body'> <ParaLine <String `Hello world'> "
            + fonts
            + " <String ` again'> >>\n"
        ).encode()

    # 2000 distinct never-restored Fonts: old code 0.6 to 4 s (each scanned the whole stack).
    hostile = para(" ".join(f"<Font <FSize {i} pt>>" for i in range(1, 2001)))
    out, dt = _timed(MifFilter().parse, hostile)
    _ok(not isinstance(out, Exception), f"1206 parse failed: {out!r}")
    _ok(dt < FAST_S, f"1206 parse took {dt:.2f}s")
    # A Font with a huge property list is a point token, not copied into the font state.
    big = "<Font " + "".join(f"<FX{i} 1>" for i in range(200)) + ">\n"
    node = mif_filter._parse_tree(big).children[0]
    _ok(node.name == "Font" and mif_filter._font_props(big, node) is None, "1206 oversized Font")
    small = "<Font <FSize 12 pt> <FWeight `Bold'>>\n"
    props = mif_filter._font_props(small, mif_filter._parse_tree(small).children[0])
    _ok(props == {"FSize": "12 pt", "FWeight": "`Bold'"}, f"1206 Font props {props}")
    # Ordinary bold ... regular pair still becomes a paired tag.
    ok = para("<Font <FWeight `Bold'>> <String `bold'> <Font <FWeight `Regular'>>")
    res = MifFilter().parse(ok)
    _ok(any("g1" in u.text or "⟦" in u.text for u in res.units), f"1206 pair lost: {res.units}")
    print("  1206 MIF _pair_fonts checks a bounded stack OK")


def test_1207_mo_overlap_budget_before_copy():
    _ran("test_1207_mo_overlap_budget_before_copy")
    import struct
    import tracemalloc

    from app.filters import mo_filter

    n, length = 200, 800_000
    tables = 28
    str_off = tables + 16 * n
    head = struct.pack("<7I", 0x950412DE, 0, n, tables, tables + 8 * n, 0, 0)
    table = struct.pack("<II", length, str_off) * n
    data = head + table * 2 + b"a" * length + b"\0"
    tracemalloc.start()
    try:
        ok = _refused(mo_filter.read_entries, data, why="overlapping")
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    _ok(ok, "1207 overlapping MO not refused")
    # Old code copied 2 x 200 x 800 KB (320 MB) before the overlap check.
    _ok(peak < 20_000_000, f"1207 peak {peak / 1e6:.1f} MB")
    print("  1207 MO string budget is charged before each copy OK")


def _ratio(slow, fast):
    """slow() time over fast() time, each the better of two runs."""

    def best(fn):
        return min(_timed(fn)[1] for _ in range(2))

    return best(slow) / max(best(fast), 0.01)


def test_1262_mif_yaml_toml_per_item_scans_bounded():
    _ran("test_1262_mif_yaml_toml_per_item_scans_bounded")
    from app.filters.mif_filter import MifFilter
    from app.filters.toml_filter import _Scan
    from app.filters.yaml_filter import YamlFilter

    # Each hostile file costs about the same as its control now; the old code scanned or
    # copied to the end of the file (or line) once per item, several times the control.
    def mif(eol, n=2000, pad=1_000_000):
        paras = "".join(
            f"<Para <PgfTag `Body'> <ParaLine <String `Hello {k}'> >>{eol}" for k in range(n)
        )
        return ("<MIFFile 2015> #" + "x" * pad + eol + "<TextFlow " + paras + " >" + eol).encode()

    flt = MifFilter()
    cr, lf = mif("\r"), mif("\n")
    tr = {str(u.p_index): f"Hola {u.p_index}" for u in flt.parse(cr).units}
    _ok(len(tr) == 2000, f"1262 MIF CR-only units {len(tr)}")
    r = _ratio(lambda: flt.build(cr, tr), lambda: flt.build(lf, tr))
    _ok(r < 3, f"1262 MIF CR-only build {r:.1f}x the LF control")
    out = flt.build(lf, tr).decode()
    _ok("Hola 7'" in out, "1262 MIF translation not written")

    body = (
        "en:\n"
        + "".join(f"  k{k}:\n    one: hi\n    other: hello {k}\n" for k in range(4000))
        + "# "
        + "x" * 4_000_000
        + "\n"
    ).encode()
    yf = YamlFilter()
    ytr = {str(u.p_index): "witaj" for u in yf.parse(body).units}
    r = _ratio(
        lambda: yf.build_localized(body, ytr, "pl"), lambda: yf.build_localized(body, ytr, "de")
    )
    _ok(r < 2.5, f"1262 YAML build_localized(pl) {r:.1f}x the de control")
    _ok(b"few: witaj" in yf.build_localized(body, ytr, "pl")[:2000], "1262 YAML plural fill lost")

    a = "a = [" + ",".join(["'x'"] * 10_000) + "] # " + "c" * 4_000_000 + "\n"
    b = "a = [" + ",".join(["'x'"] * 10_000) + "]\n# " + "c" * 4_000_000 + "\n"
    r = _ratio(lambda: _Scan(a), lambda: _Scan(b))
    _ok(r < 2.5, f"1262 TOML same-line comment {r:.1f}x the next-line control")
    _ok(_refused_any(_Scan, "a = 'x\ny'\n"), "1262 TOML newline in a literal string accepted")
    print("  1262 MIF, YAML and TOML per-item scans are bounded OK")


def test_1258_html_notranslate_run_linear():
    _ran("test_1258_html_notranslate_run_linear")
    from app.filters import html_filter
    from app.filters.html_filter import HtmlFilter

    def page(attr):
        return (
            f"<html><body><p{attr}>" + "<i>x</i>" * 80_000 + "</p><p>Hello world</p></body></html>"
        )

    hostile = html_filter._tokenize(page(' translate="no"'))
    control = html_filter._tokenize(page(""))
    _out, slow = _timed(html_filter._iter_units, hostile)
    _out, fast = _timed(html_filter._iter_units, control)
    # Old code: about 5x the control here (each tag copied the whole run so far).
    _ok(slow < 2 * fast + 0.2, f"1258 translate=no run {slow:.2f}s vs control {fast:.2f}s")
    # The run is still one point token written back byte for byte.
    src = b'<p>Keep <span translate="no"><b>A</b> and <i>B</i></span> this.</p>'
    flt = HtmlFilter()
    res = flt.parse(src)
    _ok(len(res.units) == 1, f"1258 units {[u.text for u in res.units]}")
    out = flt.build(src, {"0": res.units[0].text.replace("Keep", "Guarda")})
    _ok(out == src.replace(b"Keep", b"Guarda"), f"1258 build {out!r}")
    print("  1258 HTML translate=no runs are joined once OK")


def test_1259_js_icu_split_merge_linear():
    _ran("test_1259_js_icu_split_merge_linear")
    from app.filters import js_module_filter

    hostile = "{n, plural, " + "a{}" * 300_000 + " other {hello}}"
    control = "{n, plural, " + "a{x}" * 300_000 + " other {hello}}"
    out, slow = _timed(js_module_filter._icu_split, hostile)
    _out, fast = _timed(js_module_filter._icu_split, control)
    # Old code: about 7x the control (each empty variant's token copied the merged one).
    _ok(slow < 1.5 * fast + 0.2, f"1259 empty variants {slow:.2f}s vs control {fast:.2f}s")
    _ok([k for k, _t in out] == [True, False, True] and out[1][1] == "hello", "1259 split")
    _ok(out[0][1] == hostile[: hostile.index("hello")], "1259 merged structure token")
    small = js_module_filter._icu_split("Hi {name}, {n, plural, one {# file} other {# files}}")
    _ok(
        small
        == [
            [False, "Hi "],
            [True, "{name}"],
            [False, ", "],
            [True, "{n, plural, one {"],
            ["#", "#"],
            [False, " file"],
            [True, "} other {"],
            ["#", "#"],
            [False, " files"],
            [True, "}}"],
        ],
        f"1259 small split {small}",
    )
    print("  1259 JS ICU split merges structure tokens in linear time OK")


def test_1208_xlsx_comments_only_from_guarded_sheets():
    _ran("test_1208_xlsx_comments_only_from_guarded_sheets")
    import io
    import zipfile

    from openpyxl import Workbook
    from openpyxl.comments import Comment

    from app.filters import office_comments, xlsx_guard

    wb = Workbook()
    ws = wb.active
    ws["A1"] = "Hello"
    ws["A1"].comment = Comment("Visible note text", "me")
    buf = io.BytesIO()
    wb.save(buf)
    src = zipfile.ZipFile(io.BytesIO(buf.getvalue()))
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
    hidden_comments = (
        '<comments xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<authors><author>x</author></authors><commentList>"
        + "".join(
            f'<comment ref="A{i}" authorId="0"><text><t>Hidden note {i}</t></text></comment>'
            for i in range(1, 51)
        )
        + "</commentList></comments>"
    )
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name in src.namelist():
            data = src.read(name)
            if name == "xl/workbook.xml":
                data = data.replace(
                    b"<definedNames/>",
                    b'<extLst><ext uri="x"><q:sheet xmlns:q="urn:q" name="H" q:id="rId99"/>'
                    b"</ext></extLst><definedNames/>",
                )
            elif name == "xl/_rels/workbook.xml.rels":
                data = data.replace(
                    b"</Relationships>",
                    f'<Relationship Type="{rel}worksheet" Target="/xl/worksheets/hidden.xml" '
                    'Id="rId99"/></Relationships>'.encode(),
                )
            z.writestr(name, data)
        z.writestr("xl/worksheets/hidden.xml", src.read("xl/worksheets/sheet1.xml"))
        z.writestr(
            "xl/worksheets/_rels/hidden.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'<Relationship Type="{rel}comments" Target="/xl/comments/hidden.xml" Id="c"/>'
            "</Relationships>",
        )
        z.writestr("xl/comments/hidden.xml", hidden_comments)
    data = out.getvalue()
    xlsx_guard.check(data)  # the guard never sees the extLst sheet
    texts = [t for _i, t, _m in office_comments.xlsx_comment_slots(data)]
    _ok(texts == ["Visible note text"], f"1208 comments read: {texts[:3]}")
    # Run 5 (#1367, #1368): the workbook and sheets come from xlsx_guard's own helpers.
    _ok(not hasattr(office_comments, "_xlsx_workbook_part"), "1208 own workbook resolver")
    print("  1208 XLSX comments come only from sheets the guard checked OK")


_ITS_NS = 'xmlns:its="http://www.w3.org/2005/11/its" version="2.0"'


def _its_doc(rules_xml, depth, leaves, wrap="div"):
    body = f"<{wrap}>" * depth + f"<p>{'word ' * 40}</p>" * leaves + f"</{wrap}>" * depth
    return f"<root><its:rules {_ITS_NS}>{rules_xml}</its:rules>{body}</root>".encode()


def test_1211_its_string_work_counts_operator_and_unicode_names():
    _ran("test_1211_its_string_work_counts_operator_and_unicode_names")
    from app.filters import xml_its
    from app.filters.xml_its import ItsXmlFilter

    for expr in (
        "//*[contains(div,'x')]",
        "//*[contains(mod,'x')]",
        "//*[contains(and,'x')]",
        "//*[contains(日本,'x')]",
    ):
        _ok(xml_its._string_work(expr) >= 1, f"1211 {expr!a} scored 0")
    # Operators and cheap references still cost nothing.
    for expr in ("//p[@a='x' or @b]", "//p[@id and text()]", "//p[@a='x' and @b='y']", "//p[1]"):
        _ok(xml_its._string_work(expr) == 0, f"1211 {expr} scored")
    terms = " or ".join(f"contains(div,'q{i}')" for i in range(20))
    rule = f'<its:translateRule selector="//*[{terms}]" translate="no"/>'
    hostile = _its_doc(rule * 2, 110, 500)  # old code: evaluated, seconds of XPath work
    out, dt = _timed(ItsXmlFilter().parse, hostile)
    _ok("read the text of whole elements" in str(out), f"1211 not refused: {out!r}"[:200])
    _ok(dt < FAST_S, f"1211 refusal took {dt:.2f}s")
    print("  1211 ITS string-value budget counts div/and/or/mod and non-ASCII names OK")


def test_1212_its_top_level_values_and_pointers_budgeted():
    _ran("test_1212_its_top_level_values_and_pointers_budgeted")
    from app.filters.xml_its import ItsXmlFilter, XmlFilterError

    big = 600
    for rule in (
        '<its:translateRule selector="concat(' + ",".join(["/"] * 160) + ')" translate="no"/>',
        '<its:locNoteRule selector="/*" locNotePointer="concat(' + ",".join(["."] * 160) + ')"/>',
        '<its:translateRule selector="/. = /." translate="no"/>',
    ):
        out, dt = _timed(ItsXmlFilter().parse, _its_doc(rule, 1, big))
        _ok(isinstance(out, XmlFilterError) and "must be a path" in str(out), f"1212 {out!r}"[:200])
        _ok(dt < FAST_S, f"1212 refusal took {dt:.2f}s")
    # A pointer's predicates are charged like a selector's.
    terms = " or ".join(f"contains(.,'q{i}')" for i in range(20))
    rule = f'<its:locNoteRule selector="//*" locNotePointer="*[{terms}]"/>'
    out, dt = _timed(ItsXmlFilter().parse, _its_doc(rule * 2, 110, 500))
    _ok("read the text of whole elements" in str(out), f"1212 pointer not budgeted: {out!r}"[:200])
    _ok(dt < FAST_S, f"1212 pointer refusal took {dt:.2f}s")
    # Ordinary path selectors and a relative pointer still work.
    ok_rules = (
        '<its:translateRule selector="//p[1]" translate="no"/>'  # #1528: no unions
        '<its:translateRule selector="//code" translate="no"/>'
        '<its:locNoteRule selector="//p" locNotePointer="../@note"/>'
    )
    res = ItsXmlFilter().parse(_its_doc(ok_rules, 2, 3))
    _ok(len(res.units) == 2, f"1212 ordinary rules: {len(res.units)} units")
    print("  1212 ITS top-level values refused and pointers budgeted OK")


def test_1226_concept_import_content_match_one_query():
    _ran("test_1226_concept_import_content_match_one_query")
    from sqlalchemy import event
    from sqlmodel import Session, func, select

    from app.db import engine
    from app.models import Glossary, GlossaryConcept, GlossaryPair
    from app.services.glossary_concepts import from_v1

    def doc(k, offset=0):
        return {
            "schema": "glossary-concept/v1",
            "concepts": [
                {
                    "terms": [
                        {"locale": "en-US", "term": f"Invoice{i}", "status": "preferred"},
                        {"locale": "es-ES", "term": f"factura{i}", "status": "preferred"},
                    ]
                }
                for i in range(offset, offset + k)
            ],
        }

    with Session(engine) as s:
        g = Glossary(name="sec4 1226")
        s.add(g)
        s.commit()
        s.refresh(g)
        gid = g.id
        s.add(GlossaryPair(glossary_id=gid, source_locale="en-US", target_locale="es-ES"))
        s.commit()
        from_v1(s, gid, doc(150))
        s.commit()
        seen: list[str] = []

        def count(conn, cursor, statement, *a):
            if "glossaryterm" in statement and "JOIN" in statement:
                seen.append(statement)

        event.listen(engine, "before_cursor_execute", count)
        try:
            # Old code: one unindexed lower(term) query per document term (300 here).
            from_v1(s, gid, doc(150, offset=50))
            s.commit()
        finally:
            event.remove(engine, "before_cursor_execute", count)
        _ok(len(seen) <= 1, f"1226 content-match queries: {len(seen)}")
        # The id-less re-import still matched by content: only 50 concepts are new.
        n = s.exec(
            select(func.count())
            .select_from(GlossaryConcept)
            .where(GlossaryConcept.glossary_id == gid)
        ).one()
        _ok(n == 200, f"1226 concepts after re-import: {n}")
    print("  1226 concept import content match uses one query per import OK")


def _refused_any(fn, *a):
    try:
        fn(*a)
    except Exception:
        return True
    return False


def main():
    test_1196_bplist_shared_references_charged()
    test_1197_plist_not_prose_linear()
    test_1200_email_mime_fields_bounded_and_parsed_once()
    test_1257_email_subject_decode_bounded()
    test_1201_fluent_line_start_not_shadowed()
    test_1202_html_guard_nested_foreign_bodies_linear()
    test_1206_mif_pair_fonts_bounded_stack()
    test_1207_mo_overlap_budget_before_copy()
    test_1262_mif_yaml_toml_per_item_scans_bounded()
    test_1258_html_notranslate_run_linear()
    test_1259_js_icu_split_merge_linear()
    test_1208_xlsx_comments_only_from_guarded_sheets()
    test_1211_its_string_work_counts_operator_and_unicode_names()
    test_1212_its_top_level_values_and_pointers_budgeted()
    test_1226_concept_import_content_match_one_query()
    defined = {
        n
        for n, v in globals().items()
        if n.startswith("test_") and isinstance(v, types.FunctionType)
    }
    missing = sorted(defined - set(_RAN))
    _ok(not missing, f"tests defined but not run: {missing}")
    print("SEC LOCOS4 FILTERS OK")


if __name__ == "__main__":
    main()
