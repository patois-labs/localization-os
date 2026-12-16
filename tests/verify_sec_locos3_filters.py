"""Security regressions, 2026-12 review run 3, filters group (#1032,
#1035-#1037, #1041-#1045, #1056, #1060, #1067, #1069, #1070, #1083-#1088, #1143).
Offline; throwaway LOC_TMS_DATA_DIR; ASCII-only prints.

Each CPU finding is checked with a timing test whose input took seconds on the old code and
runs in milliseconds now, plus a behaviour check that ordinary files still parse the same.

Run directly (python tests/verify_sec_locos3_filters.py) or through test_verify_suites.py.
Final line: "SEC LOCOS3 FILTERS OK".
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

init_env("loctms_sec_locos3_filters_")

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


def _zip(members, stored=True):
    buf = io.BytesIO()
    method = zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED
    with zipfile.ZipFile(buf, "w", method) as z:
        for name, data in members:
            z.writestr(name, data)
    return buf.getvalue()


# Budget for one hostile call. The old code took several seconds on every input below.
FAST_S = 0.5


def test_1032_plist_android_key_parent_path_capped():
    _ran("test_1032_plist_android_key_parent_path_capped")
    import tracemalloc

    from app.filters.apple_filter import PlistFilter
    from app.filters.base import InputLimitError
    from app.services import key_files_bridge
    from app.services.key_files_po_parse_render import KeyFileError

    big, n = "K" * 200_000, 1000
    plist = (
        "<?xml version='1.0' encoding='UTF-8'?><plist version='1.0'><dict><key>"
        + big
        + "</key><array>"
        + "<string>hello there</string>" * n
        + "</array></dict></plist>"
    ).encode()
    tracemalloc.start()
    try:
        PlistFilter().records(plist)
        _fail("1032 a 200 K plist parent key was copied into every key")
    except InputLimitError as e:
        _ok("nests too deeply" in str(e), f"1032 plist message: {e}")
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    _ok(peak < 60_000_000, f"1032 plist peak {peak / 1e6:.0f} MB")
    try:
        key_files_bridge.parse_resource_keys(plist, "plist")
        _fail("1032 the keys import read the plist")
    except KeyFileError as e:
        _ok("nests too deeply" in str(e), f"1032 plist keys import message: {e}")

    android = (
        '<resources><string-array name="'
        + "a" * 200_000
        + '">'
        + "<item>value</item>" * n
        + "</string-array></resources>"
    ).encode()
    tracemalloc.start()
    try:
        key_files_bridge.parse_resource_keys(android, "xml")
        _fail("1032 a 200 K string-array name was copied into every item key")
    except KeyFileError as e:
        _ok("nests too deeply" in str(e), f"1032 android message: {e}")
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    _ok(peak < 60_000_000, f"1032 android peak {peak / 1e6:.0f} MB")

    # Ordinary files keep their keys.
    ok_plist = (
        b"<?xml version='1.0' encoding='UTF-8'?><plist version='1.0'><dict>"
        b"<key>Greeting</key><string>Hello world</string><key>List</key>"
        b"<array><string>One thing</string><string>Two things</string></array></dict></plist>"
    )
    keys = [r.key for r in PlistFilter().records(ok_plist)]
    _ok(keys == ["Greeting", "List/0", "List/1"], f"1032 normal plist keys: {keys}")
    ok_android = (
        b'<resources><string name="s">Hi</string><string-array name="planets">'
        b"<item>Mercury</item><item>Venus</item></string-array></resources>"
    )
    names = [r["name"] for r in key_files_bridge.parse_resource_keys(ok_android, "xml")]
    _ok(names == ["s", "planets::0", "planets::1"], f"1032 normal android keys: {names}")
    print("  1032 plist and Android string-array parent keys are capped OK")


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


def _refused(fn, *a, why="far more"):
    """True when fn(*a) is refused with an InputLimitError whose message holds `why`."""
    from app.filters.base import InputLimitError

    try:
        fn(*a)
    except InputLimitError as e:
        return why in str(e)
    return False


def test_1035_docx_pptx_budget_counts_every_xml_part():
    _ran("test_1035_docx_pptx_budget_counts_every_xml_part")
    from docx import Document

    from app.filters import docx_filter, pptx_filter

    w = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    over = 2 * 1000 + 1
    runs = "<w:r><w:t>x</w:t></w:r>" * over
    body = f"<w:document {w}><w:body><w:p>{runs}</w:p></w:body></w:document>"
    with _Segments(1000):
        # Main part at a name the old budget skipped, or stored as UTF-16: all counted.
        for name, raw in (
            ("x/d.xml", body.encode()),
            ("word/document.dat", body.encode()),
            ("word/document.xml", body.encode("utf-16")),
            ("x/u.xml", body.encode("utf-16-le")),
        ):
            data = _zip([("[Content_Types].xml", b"<Types/>"), (name, raw)])
            _ok(_refused(docx_filter._check_markup_budget, data), f"1035 docx {name} passed")
        a = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
        slide = f"<p:sld {a}><a:p>{'<a:r/>' * over}</a:p></p:sld>".encode()
        for name in ("x/s.xml", "ppt/slides/slide1.xml"):
            data = _zip([(name, slide)])
            _ok(_refused(pptx_filter.check_markup_budget, data), f"1035 pptx {name} passed")
        # Under the cap, and a binary member full of '<' bytes, still pass.
        under = body.replace("<w:r><w:t>x</w:t></w:r>", "", over - 10).encode()
        data = _zip([("x/d.xml", under), ("word/media/i.png", b"\x89PNG" + b"<" * 50_000)])
        _ok(not _refused(docx_filter._check_markup_budget, data), "1035 small docx refused")
    # An ordinary document still parses.
    d = Document()
    d.add_paragraph("Hello there, world.")
    buf = io.BytesIO()
    d.save(buf)
    res = docx_filter.DocxFilter().parse(buf.getvalue())
    _ok([u.text for u in res.units] == ["Hello there, world."], "1035 normal docx units")
    print("  1035 DOCX and PPTX markup budgets count every XML part, any name OK")


def test_1042_vsdx_page_target_outside_pages_counted():
    _ran("test_1042_vsdx_page_target_outside_pages_counted")
    from app.filters import bilingua_adapter, vsdx_filter

    ns = "http://schemas.microsoft.com/office/visio/2012/main"
    r = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    pages = (
        f"<Pages xmlns='{ns}' xmlns:r='{r}'><Page ID='0' Name='P'><Rel r:id='rId1'/></Page></Pages>"
    )
    rels = (
        "<Relationships xmlns='http://schemas.openxmlformats.org/package/2006/relationships'>"
        "<Relationship Id='rId1' Type='page' Target='../../big.xml'/></Relationships>"
    )
    big = (
        f"<PageContents xmlns='{ns}'><Shapes><Shape ID='1'><Text>"
        + "<cp IX='0'/>a" * 40_100
        + "</Text></Shape></Shapes></PageContents>"
    )
    data = _zip(
        [
            ("visio/pages/pages.xml", pages),
            ("visio/pages/_rels/pages.xml.rels", rels),
            ("big.xml", big),
        ]
    )
    with _Segments(1000):
        _ok(_refused(vsdx_filter._walk, data), "1042 vsdx ../../big.xml page passed the budget")
        _ok(_refused(bilingua_adapter._gate_vsdx, data), "1042 bilingua vsdx gate passed")
    # Under the cap the outside target is no longer a page at all.
    small = big.replace("<cp IX='0'/>a" * 40_100, "Hello")
    data = _zip(
        [
            ("visio/pages/pages.xml", pages),
            ("visio/pages/_rels/pages.xml.rels", rels),
            ("big.xml", small),
        ]
    )
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        parts = vsdx_filter._page_parts(
            zf, vsdx_filter._parse_part(zf.read(vsdx_filter._PAGES), "p")
        )
    _ok(parts == [], f"1042 page parts {parts}")
    print("  1042 VSDX budget counts page targets outside visio/pages/ OK")


def test_1036_html_guard_unmatched_end_tags_linear():
    _ran("test_1036_html_guard_unmatched_end_tags_linear")
    from app.filters import html_guard

    k = 20_000  # about 18 s (HTML) and 29 s (SVG) on the old stack walk
    for page in (
        "<html><body><p>Hello world.</p>" + "<b>" * k + "</i>" * k + "</body></html>",
        "<svg>" + "<g>" * k + "</q>" * k,
    ):
        _out, dt = _timed(html_guard.browser_view, page)
        _ok(dt < FAST_S, f"1036 browser_view took {dt:.2f} s")
    # End tags still close the right element, foreign content and integration points too.
    v = html_guard.browser_view(
        "<div><b><svg><g><foreignObject><i></b></i></foreignObject></g></svg></b>"
        "<style>a{}</style><math><mi><script>x</script></mi></math></div>"
    )
    _ok(
        [(s.name, s.ns) for s in v.starts]
        == [
            ("div", "html"),
            ("b", "html"),
            ("svg", "svg"),
            ("g", "svg"),
            ("foreignobject", "svg"),
            ("i", "html"),
            ("style", "html"),
            ("math", "math"),
            ("mi", "math"),
            ("script", "html"),
        ],
        f"1036 starts {[(s.name, s.ns) for s in v.starts]}",
    )
    _ok([b[0] for b in v.bodies] == ["style", "script"], f"1036 bodies {v.bodies}")
    print("  1036 html_guard resolves unmatched end tags without walking the stack OK")


def test_1037_js_dotted_prefix_checked_in_parse():
    _ran("test_1037_js_dotted_prefix_checked_in_parse")
    import tracemalloc

    from app.filters.base import InputLimitError
    from app.filters.js_module_filter import JsModuleFilter

    body = "{" + ",".join(f'k{i}: "hi"' for i in range(2000)) + "}"
    for src in (
        "module.exports" + ".a" * 20_000 + " = " + body + ";\n",
        "export default {" + ("a" * 100 + ": {") * 20 + "x: " + body + "}" * 20 + "};\n",
    ):
        tracemalloc.start()
        try:
            JsModuleFilter().parse(src.encode())
            _fail("1037 parse() copied a huge key path into every unit")
        except InputLimitError as e:
            _ok("nests too deeply" in str(e), f"1037 message: {e}")
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        _ok(peak < 20_000_000, f"1037 peak {peak / 1e6:.1f} MB")
    res = JsModuleFilter().parse(b'module.exports.app.home = { title: "Hello there" };\n')
    _ok([u.text for u in res.units] == ["Hello there"], "1037 normal module units")
    print("  1037 JS module parse() refuses a huge key path before copying it OK")


def test_1041_mif_facet_atoms_linear():
    _ran("test_1041_mif_facet_atoms_linear")
    from app.filters import mif_filter

    head = "<MIFFile 2015>\n<Para <ParaLine <String `Hello'>>>\n"
    hostile = head + "<X" + " =a" * 20_000 + " >\n"  # about 2 s on the old lexer
    out, dt = _timed(mif_filter._parse_tree, hostile)
    _ok(not isinstance(out, Exception), f"1041 hostile line refused: {out!r}")
    _ok(dt < FAST_S, f"1041 _parse_tree took {dt:.2f} s")
    # A facet line is still skipped; a mid-line '=x' is still an atom.
    text = head + "=EndInset\n<Y =x &z>\n  &facet data\n"
    tree = mif_filter._parse_tree(text)
    y = tree.children[-1]
    _ok(y.name == "Y", f"1041 last statement {y.name}")
    _ok([text[a:b] for _k, a, b in y.args] == ["=x", "&z"], f"1041 args {y.args}")
    print("  1041 MIF lexer handles mid-line '=' atoms in linear time OK")


def test_1043_xlsx_markup_and_drawing_run_budget():
    _ran("test_1043_xlsx_markup_and_drawing_run_budget")
    import warnings

    warnings.filterwarnings("ignore", module="openpyxl")
    from app.filters import xlsx_guard
    from app.filters.xlsx_filter import XlsxFilter
    from tests.fixtures.formats.xlsx import make_xlsx_objects as M

    base = M.make_workbook()
    with zipfile.ZipFile(io.BytesIO(base)) as zf:
        parts = {i.filename: zf.read(i) for i in zf.infolist()}
    run = b'<a:r><a:rPr lang="en-US" sz="1100"/><a:t>Box line one</a:t></a:r>'
    _ok(run in parts["xl/drawings/drawing1.xml"], "1043 fixture drawing run")
    sheet = next(n for n in parts if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))

    def book(**over):
        return _zip([(n, over.get(n, d)) for n, d in parts.items()])

    many_runs = book(
        **{"xl/drawings/drawing1.xml": parts["xl/drawings/drawing1.xml"].replace(run, run * 2001)}
    )
    junk = b"<extLst>" + b'<ext uri="x"/>' * 50_000 + b"</extLst></worksheet>"
    many_elements = book(**{sheet: parts[sheet].replace(b"</worksheet>", junk)})
    with _Segments(1000):
        for name, data in (("drawing runs", many_runs), ("sheet elements", many_elements)):
            _ok(
                _refused(xlsx_guard.check, data, why="far more drawing text runs or markup"),
                f"1043 {name} passed the guard",
            )
            _ok(_refused(XlsxFilter().parse, data, why="far more"), f"1043 {name} parsed")
        # The ordinary workbook, text box included, still opens under the low cap.
        res = XlsxFilter().parse(base)
        _ok(any(u.text == "Box line one" for u in res.units), "1043 normal workbook units")
    print("  1043 XLSX guard budgets markup and DrawingML runs OK")


def test_1044_its_string_value_predicates_budgeted():
    _ran("test_1044_its_string_value_predicates_budgeted")
    from app.filters.xml_its import ItsXmlFilter

    its_ns = 'xmlns:its="http://www.w3.org/2005/11/its" version="2.0"'

    def doc(selector, rules, depth, leaves):
        its = (
            f"<its:rules {its_ns}>"
            + (f'<its:translateRule selector="{selector}" translate="no"/>' * rules)
            + "</its:rules>"
        )
        body = "<d>" * depth + f"<p>{'word ' * 40}</p>" * leaves + "</d>" * depth
        return f"<root>{its}{body}</root>".encode()

    terms = " or ".join(f"contains(.,'q{i}')" for i in range(20))
    hostile = doc(f"//*[{terms}]", 2, 110, 500)  # about 100 KB: 1.6 s on the old code
    out, dt = _timed(ItsXmlFilter().parse, hostile)
    _ok("read the text of whole elements" in str(out), f"1044 hostile not refused: {out!r}")
    _ok(dt < FAST_S, f"1044 refusal took {dt:.2f} s")
    # Attribute and name selectors are never charged; a small contains(.) rule still runs.
    res = ItsXmlFilter().parse(doc("//p[@class='x' or contains(@id, 'y')]", 50, 110, 500))
    _ok(len(res.units) == 500, f"1044 attribute rules: {len(res.units)} units")
    res = ItsXmlFilter().parse(doc("//p[contains(., 'word')]", 1, 3, 20))
    _ok(len(res.units) == 0, f"1044 small contains(.) rule: {len(res.units)} units")
    print("  1044 ITS selectors reading element text are budgeted before evaluation OK")


def test_1045_yaml_plural_lookup_linear():
    _ran("test_1045_yaml_plural_lookup_linear")
    from app.filters.yaml_filter import YamlFilter

    hostile = ("- other: 1\n" * 8000).encode()  # about 3 s on the old linear scan
    out, dt = _timed(YamlFilter().records, hostile)
    _ok(dt < 4 * FAST_S, f"1045 records took {dt:.2f} s ({out!r:.80})")
    recs = YamlFilter().records(
        b"en:\n  apples:\n    one: One apple\n    other: '%{count} apples'\n"
    )
    _ok(
        [(r.key, r.plural_forms) for r in recs]
        == [("apples", {"one": "One apple", "other": "%{count} apples"})],
        f"1045 plural records {[(r.key, r.plural_forms) for r in recs]}",
    )
    print("  1045 YAML records() finds plural maps by path OK")


def test_1056_glossary_json_collision_check_linear():
    _ran("test_1056_glossary_json_collision_check_linear")
    import tracemalloc

    from app.services import glossary_concepts_part2 as g2
    from app.services.glossary_concepts_common import ConceptError

    saved = g2._source_locales
    g2._source_locales = lambda session, gid: set()  # no pairs: sources inferred from the file
    try:
        n = 20_000  # one concept, one term per locale: 400 M set entries on the old check
        terms = [{"term": f"t{i}", "locale": f"x-{i}", "status": "preferred"} for i in range(n)]
        doc = {"concepts": [{"terms": terms}]}
        tracemalloc.start()
        out, dt = _timed(g2._refuse_doc_source_surface_collisions, None, 1, doc)
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        _ok(out is None, f"1056 one big concept refused: {out!r}")
        _ok(dt < FAST_S and peak < 30_000_000, f"1056 took {dt:.2f} s, peak {peak / 1e6:.0f} MB")
        # The same concept twice in one homonym group merges every key: capped, not quadratic.
        doc = {"concepts": [{"terms": terms, "homonym_group": "h"}] * 2}
        out, dt = _timed(g2._refuse_doc_source_surface_collisions, None, 1, doc)
        _ok(isinstance(out, ConceptError) or out is None, f"1056 grouped twice: {out!r}")
        _ok(dt < 4 * FAST_S, f"1056 grouped twice took {dt:.2f} s")
        # Collisions are still found: same surface, overlapping targets, no group.
        two = [
            {
                "terms": [
                    {"term": "cat", "locale": "en", "status": "preferred"},
                    {"term": "Katze", "locale": "de", "status": "preferred"},
                ]
            },
            {
                "terms": [
                    {"term": "cat", "locale": "en", "status": "preferred"},
                    {"term": "Kater", "locale": "de", "status": "preferred"},
                ]
            },
        ]
        out, _dt = _timed(g2._refuse_doc_source_surface_collisions, None, 1, {"concepts": two})
        _ok(isinstance(out, ConceptError) and "conflicting" in str(out), f"1056 collision {out!r}")
        two[1]["terms"][1]["locale"] = "fr"  # disjoint targets: the multi-language shape
        out, _dt = _timed(g2._refuse_doc_source_surface_collisions, None, 1, {"concepts": two})
        _ok(out is None, f"1056 disjoint targets refused: {out!r}")
    finally:
        g2._source_locales = saved
    print("  1056 glossary JSON collision check is linear in the concept's terms OK")


def test_1060_po_nplurals_refused_before_babel_allocates():
    _ran("test_1060_po_nplurals_refused_before_babel_allocates")
    import tracemalloc

    from app.services import key_files_po_parse_render as po
    from app.services.key_files_po_parse_render import KeyFileError

    head = 'msgid ""\nmsgstr ""\n"Content-Type: text/plain; charset=UTF-8\\n"\n'
    plural = 'msgid "a"\nmsgid_plural "as"\nmsgstr[0] "x"\n\n'
    for nplurals, msgs in ((5 * 10**6, 1), (2 * 10**6, 3)):  # 80+ MB on the old code
        data = (
            head
            + f'"Plural-Forms: nplurals={nplurals}; plural=(n != 1);\\n"\n\n'
            + "".join(plural.replace('"a"', f'"a{i}"') for i in range(msgs))
        ).encode()
        tracemalloc.start()
        try:
            po.parse_po_keys(data, locale="en")
            _fail(f"1060 nplurals={nplurals} was read")
        except KeyFileError as e:
            _ok("nplurals=" in str(e), f"1060 message: {e}")
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        _ok(peak < 20_000_000, f"1060 peak {peak / 1e6:.0f} MB for nplurals={nplurals}")
    ok = (head + '"Plural-Forms: nplurals=2; plural=(n != 1);\\n"\n\n' + plural).encode()
    recs = po.parse_po_keys(ok, locale="en")
    _ok(len(recs) == 1 and recs[0].get("is_plural"), f"1060 normal plural record {recs}")
    print("  1060 PO import refuses a huge nplurals before Babel allocates OK")


def test_1067_extract_inline_tags_url_runs_linear():
    _ran("test_1067_extract_inline_tags_url_runs_linear")
    import random

    from app.services import segment

    text = "<ahttp://x>" * 20_000  # about 2 s on the old walk (46 s at 1 MB)
    out, dt = _timed(segment.extract_inline_tags, text)
    _ok(dt < FAST_S, f"1067 extract_inline_tags took {dt:.2f} s")
    _ok(out == segment._TAG_RE.findall(text), "1067 output differs from _TAG_RE.findall")
    rng = random.Random(1067)
    parts = [
        "<a",
        ">",
        "http://",
        "https://",
        "x",
        " ",
        "\t",
        "{",
        "}",
        "%s",
        "%{a}",
        "<b>",
        "</i>",
        "\u2003",
        "\u27e6x1\u27e7",
        "h",
        "/",
        ":",
        "<",
    ]
    for _ in range(20_000):
        t = "".join(rng.choice(parts) for _ in range(rng.randint(0, 20)))
        _ok(segment.extract_inline_tags(t) == segment._TAG_RE.findall(t), f"1067 differs on {t!r}")
    print("  1067 extract_inline_tags finds URL ends once per run OK")


def test_1069_strict_tbx_relaxng_bounded():
    _ran("test_1069_strict_tbx_relaxng_bounded")
    from app import config
    from app.services import glossary_tbx
    from app.services import tbx_conformance as tc

    if not tc.schemas_available():
        # The official TBX-Basic files are not shipped (scripts/fetch_tbx_schemas.py).
        print("  1069 SKIP: TBX-Basic schemas not fetched")
        return

    ns = tc.TBX_NS
    head = (
        f'<?xml version="1.0"?>\n<tbx xmlns="{ns}" type="TBX-Basic" style="dca" xml:lang="en">'
        "<tbxHeader><fileDesc><sourceDesc><p>x</p></sourceDesc></fileDesc></tbxHeader>"
        "<text><body>\n"
    )
    good = (
        "<conceptEntry id='c{i}'><langSec xml:lang='en'><termSec><term>t{i}</term></termSec>"
        "</langSec></conceptEntry>\n"
    )
    bad = good.replace("</term>", "</term><bogus/>")

    def doc(entries):
        return (
            head + "".join(e.format(i=i) for i, e in enumerate(entries)) + "</body></text></tbx>"
        ).encode()

    saved = config.TBX_STRICT_RNG_TIMEOUT_S
    config.TBX_STRICT_RNG_TIMEOUT_S = 2
    try:
        # 40,000 wrong entries: about 30 s of error paths in the app process before.
        hostile = doc([bad] * 40_000)
        out, dt = _timed(glossary_tbx.validate_strict, hostile)
        _ok(isinstance(out, glossary_tbx.TbxError), f"1069 hostile TBX not refused: {out!r}")
        _ok(dt < 3 * config.TBX_STRICT_RNG_TIMEOUT_S, f"1069 refusal took {dt:.1f} s")
        # A wide document goes to the child and gets the same findings as in process.
        mixed = doc([good] * 3000 + [bad] + [good] * 3000 + [bad])
        _ok(
            tc._error_path_work(tc._as_tree(mixed).getroot(), 10**9) > tc.RNG_INPROCESS_PATH_WORK,
            "1069 the mixed document should take the child path",
        )
        child = tc.relaxng_findings(mixed)
        saved_work = tc.RNG_INPROCESS_PATH_WORK
        tc.RNG_INPROCESS_PATH_WORK = 10**12
        try:
            local = tc.relaxng_findings(mixed)
        finally:
            tc.RNG_INPROCESS_PATH_WORK = saved_work
        _ok(child == local and len(local) >= 2, f"1069 child {child[:2]} != local {local[:2]}")
        _ok(tc.relaxng_findings(doc([good] * 7000)) == [], "1069 a big valid TBX has findings")
    finally:
        config.TBX_STRICT_RNG_TIMEOUT_S = saved
    print("  1069 strict TBX RELAX NG runs in a time-limited child for wide documents OK")


def test_1070_tmx_bytes_capped_outside_units():
    _ran("test_1070_tmx_bytes_capped_outside_units")
    import tracemalloc
    from unittest.mock import patch

    from sqlmodel import Session

    from app import config
    from app.db import engine
    from app.services import seed_caps, tm

    unit = (
        '<tu><tuv xml:lang="en-US"><seg>Hello</seg></tuv>'
        '<tuv xml:lang="de-DE"><seg>Hallo</seg></tuv></tu>'
    )

    def tmx(header="", body="", root='<tmx version="1.4">'):
        return (
            f'<?xml version="1.0" encoding="UTF-8"?>{root}<header srclang="en-US">{header}'
            f"</header><body>{unit}{body}</body></tmx>"
        ).encode()

    big = "x" * 3_000_000  # over the 200 KB unit cap at MAX_SEGMENT_CHARS=1000
    cases = {
        "header note": tmx(header=f"<note>{big}</note>"),
        "loose body text": tmx(body=big),
        "namespaced seg": tmx(
            body=unit.replace("Hello", big), root='<tmx xmlns="urn:x" version="1.4">'
        ),
        "empty elements in a seg": tmx(body=unit.replace("Hello", "<a/>" * 20_000)),
        "deep nesting": tmx(header="<a>" * 5000 + "</a>" * 5000),
    }
    with patch.object(config, "MAX_SEGMENT_CHARS", 1000), Session(engine) as s:
        # An ordinary file still imports (and warms the import path up before measuring).
        rep = tm.import_tmx(s, None, tmx(header="<note>a note</note>"), "en-US", "de-DE")
        _ok(rep["imported"] == 1, f"1070 normal TMX report {rep}")
        for name, data in cases.items():
            tracemalloc.start()
            try:
                tm.import_tmx(s, None, data, "en-US", "de-DE")
                _fail(f"1070 {name} was imported")
            except seed_caps.InputLimitError as exc:
                _ok("Nothing was stored" in str(exc), f"1070 {name} message {exc}")
            peak = tracemalloc.get_traced_memory()[1]
            tracemalloc.stop()
            _ok(peak < 3_000_000, f"1070 {name} peak {peak} bytes")
    print("  1070 TMX bytes are capped between end tags, unit elements and depth too OK")


def test_1083_dxf_mtext_build_linear():
    _ran("test_1083_dxf_mtext_build_linear")
    from app.filters import get_filter

    flt = get_filter("dxf")

    def dxf(pairs, nl):
        return "".join(f"{code:>3}{nl}{val}{nl}" for code, val in pairs).encode()

    head = [(0, "SECTION"), (2, "HEADER"), (9, "$ACADVER"), (1, "AC1032"), (0, "ENDSEC")]
    head += [(0, "SECTION"), (2, "ENTITIES")]

    def doc(n, nl):
        body = []
        for i in range(n):
            body += [(0, "MTEXT"), (5, f"{i:X}"), (8, "Notes")]
            body += [(3, "a" * 250), (3, "b" * 250), (1, f"Note {i}")]
        return dxf(head + body + [(0, "ENDSEC"), (0, "EOF")], nl)

    # LF-only, every MTEXT translated: rfind of a CR scanned the file per chunk (quadratic).
    # Build parses the file twice; the old rfind made it about 10 parses (6 s) here.
    data = doc(3000, "\n")
    res, parse_s = _timed(flt.parse, data)
    texts = {str(u.p_index): "Translated " + str(u.p_index) for u in res.units}
    out, dt = _timed(flt.build, data, texts)
    _ok(isinstance(out, bytes), f"1083 build failed: {out!r}")
    _ok(dt < 4 * parse_s + 0.3, f"1083 build took {dt:.2f} s (a parse {parse_s:.2f} s)")
    _ok([u.text for u in flt.parse(out).units] == list(texts.values()), "1083 built units")
    # CRLF files keep their line structure: the re-chunked block starts at its line start.
    small = doc(2, "\r\n")
    built = flt.build(small, {"0": "x" * 300})
    _ok(b"\r\n  3\r\n" + b"x" * 250 + b"\r\n  1\r\n" + b"x" * 50 in built, "1083 CRLF rechunk")
    print("  1083 DXF MTEXT export finds line starts without scanning the file OK")


def test_1084_email_header_fields_linear():
    _ran("test_1084_email_header_fields_linear")
    from app.filters import email_filter

    # One folded header of 120,000 continuation lines (600 KB, under MAX_HEADER_BLOCK):
    # bytes += copied the growing field once per line.
    block = b"X-Long: a\r\n" + b" bb\r\n" * 120_000 + b"Subject: Hi\r\n"
    out, dt = _timed(email_filter._fields, block)
    _ok(dt < FAST_S, f"1084 _fields took {dt:.2f} s")
    _ok([f[0] for f in out] == ["x-long", "subject"], f"1084 names {[f[0] for f in out]}")
    _ok(b"".join(f[1] for f in out) == block, "1084 fields do not rebuild the block")
    msg = (
        b"From: a@example.com\r\nSubject: Weekly\r\n update\r\nMIME-Version: 1.0\r\n"
        b"Content-Type: text/plain; charset=us-ascii\r\n\r\nHello there.\r\n"
    )
    flt = email_filter.EmailFilter()
    _ok([u.text for u in flt.parse(msg).units] == ["Weekly update", "Hello there."], "1084 units")
    print("  1084 email header fields are assembled in linear time OK")


def _epub_book(chapters):
    import io
    import zipfile

    container = (
        b'<?xml version="1.0"?><container version="1.0" '
        b'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
        b'<rootfile full-path="OEBPS/content.opf" '
        b'media-type="application/oebps-package+xml"/></rootfiles></container>'
    )
    items = "".join(
        f'<item id="c{i}" href="c{i}.xhtml" media-type="application/xhtml+xml"/>'
        for i in range(len(chapters))
    )
    refs = "".join(f'<itemref idref="c{i}"/>' for i in range(len(chapters)))
    opf = (
        '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0" '
        'unique-identifier="uid"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        '<dc:identifier id="uid">urn:x</dc:identifier><dc:title>Book</dc:title>'
        "<dc:language>en</dc:language></metadata>"
        f"<manifest>{items}</manifest><spine>{refs}</spine></package>"
    ).encode()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(zipfile.ZipInfo("mimetype"), b"application/epub+zip")
        z.writestr("META-INF/container.xml", container)
        z.writestr("OEBPS/content.opf", opf)
        for i, body in enumerate(chapters):
            z.writestr(f"OEBPS/c{i}.xhtml", body, zipfile.ZIP_STORED)  # under the ratio cap
    return buf.getvalue()


def test_1085_epub_tag_budget_is_book_wide():
    _ran("test_1085_epub_tag_budget_is_book_wide")
    from app import config
    from app.filters import bilingua_adapter, get_filter

    flt = get_filter("epub")
    page = b'<html xmlns="http://www.w3.org/1999/xhtml"><body><p>Hello there.</p></body></html>'
    res = flt.parse(_epub_book([page, page]))
    _ok([u.text for u in res.units][-2:] == ["Hello there.", "Hello there."], "1085 small book")
    # Three chapters each at 80 % of the per-file tag cap: each passed alone and was
    # tokenized in turn (about 2 s a chapter); together they are over the cap for the book.
    n = 8 * config.MAX_DOCUMENT_SEGMENTS
    heavy = b"<html><body><p>" + b"<b>x" * n + b"</p></body></html>"
    book = _epub_book([heavy, heavy, heavy])
    refused, dt = _timed(_refused, flt.parse, book, why="across its chapters")
    _ok(refused and dt < FAST_S, f"1085 refused {refused} in {dt:.2f} s")
    refused, dt = _timed(_refused, bilingua_adapter._gate_epub, book, why="across its chapters")
    _ok(refused and dt < FAST_S, f"1085 bilingua gate refused {refused} in {dt:.2f} s")
    print("  1085 EPUB tag budget covers the whole book, not each chapter OK")


def test_1086_fluent_placeables_linear():
    _ran("test_1086_fluent_placeables_linear")
    from app.filters import fluent_filter, get_filter

    # _encode tried every placeable of the run at every "{" of the translation.
    n = 20_000
    placeables = [f"{{ $v{i} }}" for i in range(n)]
    run = fluent_filter._Run(0, 0, "", sorted(placeables, key=len, reverse=True), "m", "    ")
    new = "Bonjour " + " ".join(placeables) + " fin { stray"
    out, dt = _timed(fluent_filter._encode, new, run, "\n")
    _ok(dt < FAST_S, f"1086 _encode took {dt:.2f} s")
    _ok(out == "Bonjour " + " ".join(placeables) + ' fin {"{"} stray', f"1086 {out[-30:]!r}")
    # Placeables kept as written: nested, string literals holding braces, function calls.
    flt = get_filter("ftl")
    src = (
        b'a = Hi { $n } and { NUMBER($n, style: "}") } or { { "x" } } { "{" } end\n'
        b"b = { $only }\n"
        b"c = Plain { -brand } text\n"
    )
    units = [u.text for u in flt.parse(src).units]
    _ok(len(units) == 2, f"1086 units {units}")
    built = flt.build(src, {"0": units[0].replace("Hi", "Salut"), "1": "Texte { -brand } { $x }"})
    _ok(
        built
        == (
            b'a = Salut { $n } and { NUMBER($n, style: "}") } or { { "x" } } {"{"} end\n'
            b"b = { $only }\n"
            b'c = Texte { -brand } {"{"} $x {"}"}\n'
        ),
        f"1086 built {built!r}",
    )
    print("  1086 Fluent placeables are found by span, not one pass per placeable OK")


def test_1087_md_cjk_autolinks_linear():
    _ran("test_1087_md_cjk_autolinks_linear")
    from app.filters.md_emphasis import fix_cjk_autolinks

    src = "See https://example.com/a for details."
    # Every occurrence of the source URL glued to CJK text: one edit each. The overlap test
    # scanned all earlier edits and the string was rebuilt once per edit.
    new = "详见https://example.com/a" * 16_000
    out, dt = _timed(fix_cjk_autolinks, src, new)
    _ok(dt < FAST_S, f"1087 took {dt:.2f} s")
    _ok(out == "详见<https://example.com/a>" * 16_000, "1087 output")
    out = fix_cjk_autolinks(src, "详见https://example.com/a。", mdx=True)
    _ok(out == "详见[https://example.com/a](https://example.com/a)。", out)
    print("  1087 Markdown CJK autolink fixes are applied in one pass OK")


def test_1088_php_key_path_checked_for_every_value():
    _ran("test_1088_php_key_path_checked_for_every_value")
    from app.filters import get_filter
    from app.filters.php_array_filter import PhpArrayFilter

    flt = PhpArrayFilter()
    # A deep prefix over numbers only: check_key_path sat on the string branch alone, so
    # the 40,000-segment path was copied for each of 40,000 items (7 s, twice per upload).
    deep = b"<?php $x" + b"[0]" * 40_000 + b" = [" + b"1," * 40_000 + b"1];\n"
    refused, dt = _timed(_refused, flt.parse, deep, why="nests too deeply")
    _ok(refused and dt < 2 * FAST_S, f"1088 refused {refused} in {dt:.2f} s")  # tokenizing
    # The .php router asks the array parser first; it now refuses the file at once.
    refused, dt = _timed(_refused, get_filter("php").parse, deep, why="")
    _ok(refused and dt < 2 * FAST_S, f"1088 router refused {refused} in {dt:.2f} s")
    _ok(_refused(flt.parse, b"<?php $x" + b"[0]" * 20_000 + b" = [1,1];\n", why="nests"), "1088")
    ok = b"<?php $lang['menu']['file'] = ['open' => 'Open', 'n' => 3, 'list' => [1, 'Save']];\n"
    keys = [u.text for u in get_filter("php").parse(ok).units]
    _ok(len(keys) == 2, f"1088 units {keys}")
    print("  1088 PHP key paths are capped when built, not only at string values OK")


def test_1143_tm_spreadsheet_tmx_bounded():
    _ran("test_1143_tm_spreadsheet_tmx_bounded")
    import tracemalloc

    from app import config
    from app.filters.base import InputLimitError
    from app.services import tabular_import

    ok = tabular_import.tm_tmx(b"source,target\nHello & bye,Hallo & tschuss\n", None, "en", "de")
    _ok(b"<seg>Hello &amp; bye</seg>" in ok and ok.endswith(b"</body></tmx>\n"), f"1143 {ok!r}")
    # Each "&" escapes to "&amp;": the pieces, their join and the encoding were all held
    # with no running total, about 15x the upload before the size check after conversion.
    cell = "&" * 99_000
    data = ("source,target\n" + f"{cell},{cell}\n" * 10).encode()
    old = config.MAX_UPLOAD_BYTES
    config.MAX_UPLOAD_BYTES = 4 * 1024 * 1024
    tracemalloc.start()
    try:
        tabular_import.tm_tmx(data, None, "en", "de")
        _fail("1143 a TMX over MAX_UPLOAD_BYTES was built")
    except InputLimitError as e:
        _ok("MAX_UPLOAD_BYTES" in str(e), f"1143 message {e}")
    finally:
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        config.MAX_UPLOAD_BYTES = old
    _ok(peak < 5 * len(data), f"1143 peak {peak / 1e6:.1f} MB for a {len(data) / 1e6:.1f} MB file")
    print("  1143 spreadsheet TM conversion keeps a running TMX byte total OK")


def main():
    test_1032_plist_android_key_parent_path_capped()
    test_1035_docx_pptx_budget_counts_every_xml_part()
    test_1042_vsdx_page_target_outside_pages_counted()
    test_1036_html_guard_unmatched_end_tags_linear()
    test_1037_js_dotted_prefix_checked_in_parse()
    test_1041_mif_facet_atoms_linear()
    test_1043_xlsx_markup_and_drawing_run_budget()
    test_1044_its_string_value_predicates_budgeted()
    test_1045_yaml_plural_lookup_linear()
    test_1056_glossary_json_collision_check_linear()
    test_1060_po_nplurals_refused_before_babel_allocates()
    test_1067_extract_inline_tags_url_runs_linear()
    test_1069_strict_tbx_relaxng_bounded()
    test_1070_tmx_bytes_capped_outside_units()
    test_1083_dxf_mtext_build_linear()
    test_1084_email_header_fields_linear()
    test_1085_epub_tag_budget_is_book_wide()
    test_1086_fluent_placeables_linear()
    test_1087_md_cjk_autolinks_linear()
    test_1088_php_key_path_checked_for_every_value()
    test_1143_tm_spreadsheet_tmx_bounded()
    defined = {
        n
        for n, v in globals().items()
        if n.startswith("test_") and isinstance(v, types.FunctionType)
    }
    missing = sorted(defined - set(_RAN))
    _ok(not missing, f"tests defined but not run: {missing}")
    print("SEC LOCOS3 FILTERS OK")


if __name__ == "__main__":
    main()
