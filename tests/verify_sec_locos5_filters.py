"""Security regressions, 2026-12 review run 5, filters group (#1356,
#1360, #1361, #1366, #1373, #1381, #1382, #1399, #1416, #1417, #1470, #1471, #1472, #1510).
Offline; throwaway LOC_TMS_DATA_DIR; ASCII-only prints.

Each CPU or memory finding is checked with a test whose input took seconds (or a large
multiple of its size in memory) on the old code and is fast and small now, plus a behaviour
check that ordinary files still work.

Run directly (python tests/verify_sec_locos5_filters.py) or through test_verify_suites.py.
Final line: "SEC LOCOS5 FILTERS OK".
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

init_env("loctms_sec_locos5_filters_")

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


# Budget for one hostile call. The old code took seconds on every input below.
FAST_S = 0.5


def test_1356_bplist_shared_non_string_leaves_bounded():
    _ran("test_1356_bplist_shared_non_string_leaves_bounded")
    from app.filters.apple_filter import PlistFilter, read_plist

    flt = PlistFilter()
    # One int array referenced many times: no strings, so the #1196 character budget never
    # tripped; 90k nodes from a 656-byte file (the reported 3 KB file made 2M nodes).
    hostile = plistlib.dumps([[0] * 300] * 300, fmt=plistlib.FMT_BINARY)
    _ok(len(hostile) < 2_000, f"1356 payload size {len(hostile)}")
    _ok(_refused(read_plist, hostile, why="repeats"), "1356 shared int arrays not refused")
    _ok(_refused(flt.parse, hostile, why="repeats"), "1356 parse not refused")
    _, dt = _timed(read_plist, plistlib.dumps({"k": [[0] * 1400] * 1400}, fmt=plistlib.FMT_BINARY))
    _ok(dt < FAST_S, f"1356 reported payload took {dt:.2f}s")
    # Ordinary binary plists with many plain values still read.
    _ok(
        len(read_plist(plistlib.dumps([0] * 100_000, fmt=plistlib.FMT_BINARY)).root.children)
        == 100_000,
        "1356 flat ints",
    )
    obj = {"items": [{"Title": "Hello there friend", "Kind": "Yes"} for _ in range(300)]}
    res = flt.parse(plistlib.dumps(obj, fmt=plistlib.FMT_BINARY))
    _ok(len(res.units) == 600, f"1356 normal binary plist units: {len(res.units)}")
    print("  1356 binary plist nodes are bounded by the file size OK")


def test_1360_email_content_language_not_parsed_on_export():
    _ran("test_1360_email_content_language_not_parsed_on_export")
    from app.filters.email_filter import EmailFilter

    flt = EmailFilter()
    head = b"From: a@b.c\r\nSubject: Hi\r\nContent-Language: "
    tail = b"\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nHello there, this is a test.\r\n"
    hostile = head + b"x=?a?q?b?=" * 5000 + tail  # 50 KB: about 1 s on the old code
    out, dt = _timed(flt.build_localized, hostile, {}, "fr-FR")
    _ok(dt < FAST_S, f"1360 localized export took {dt:.2f}s")
    _ok(
        isinstance(out, bytes) and b"Content-Language: fr-FR" in out,
        "1360 hostile header not rewritten",
    )
    ordinary = flt.build_localized(head + b"en-US" + tail, {}, "fr-FR")
    _ok(b"Content-Language: fr-FR" in ordinary and b"en-US" not in ordinary, "1360 ordinary header")
    plain = flt.build_localized(b"From: a@b.c\r\nSubject: Hi" + tail, {}, "fr-FR")
    _ok(b"Content-Language" not in plain, "1360 header added where none was")
    print("  1360 email Content-Language is found by name on export OK")


def _flare_zip(flvar_body: str) -> bytes:
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("p.flprj", '<?xml version="1.0" encoding="utf-8"?><CatapultProject />')
        zf.writestr(
            "Project/VariableSets/x.flvar",
            '<?xml version="1.0" encoding="utf-8"?><CatapultVariableSet>'
            + flvar_body
            + "</CatapultVariableSet>",
        )
    return buf.getvalue()


def test_1361_flare_markup_counted_before_structured_parse():
    _ran("test_1361_flare_markup_counted_before_structured_parse")
    from app import config
    from app.filters import bilingua_adapter, flare_filter

    calls: list[str] = []
    real = flare_filter._check_xml

    def spy(text, name, structured):
        if structured:
            calls.append(name)
        return real(text, name, structured)

    saved = config.MAX_DOCUMENT_SEGMENTS
    flare_filter._check_xml = spy
    try:
        config.MAX_DOCUMENT_SEGMENTS = 1_000  # markup cap 10,000 '<'
        hostile = _flare_zip("<a/>" * 20_000)
        _ok(
            _refused(flare_filter.FlareFilter().parse, hostile, why="far more markup"),
            "1361 parse not refused",
        )
        _ok(not calls, f"1361 parse built a tree before the markup cap: {calls}")
        _ok(
            _refused(bilingua_adapter._gate_flare, hostile, why="far more markup"),
            "1361 gate not refused",
        )
        _ok(not calls, f"1361 gate built a tree before the markup cap: {calls}")
        ok = _flare_zip(
            '<Variable Name="Product" EvaluatedDefinition="Hello there world">'
            "Hello there world</Variable>"
        )
        res = flare_filter.FlareFilter().parse(ok)
        _ok(calls and res.units, f"1361 ordinary flvar: calls={calls} units={len(res.units)}")
    finally:
        config.MAX_DOCUMENT_SEGMENTS = saved
        flare_filter._check_xml = real
    print("  1361 Flare structured members are counted before lxml parses them OK")


def _mo(pairs: list[tuple[bytes, bytes]]) -> bytes:
    """A little-endian revision-0 MO file of (msgid, msgstr) byte pairs, sorted by msgid."""
    import struct

    pairs = sorted(pairs)
    n = len(pairs)
    o, t = 28, 28 + 8 * n
    pos = 28 + 16 * n
    blob = b""
    otab, ttab = b"", b""
    for i, which in ((0, "o"), (1, "t")):
        for p in pairs:
            s = p[i]
            entry = struct.pack("<II", len(s), pos + len(blob))
            blob += s + b"\0"
            if which == "o":
                otab += entry
            else:
                ttab += entry
    return struct.pack("<7I", 0x950412DE, 0, n, o, t, 0, 0) + otab + ttab + blob


def test_1366_mo_plural_slots_bounded():
    _ran("test_1366_mo_plural_slots_bounded")
    import tracemalloc

    from app.filters import bilingua_adapter, mo_filter

    head = (
        b"",
        b"Content-Type: text/plain; charset=UTF-8\nPlural-Forms: nplurals=2; plural=(n != 1);\n",
    )
    hostile = _mo([head, (b"one\0many", b"\0" * 400_000)])  # 0.4 MB: about 400k slots before
    tracemalloc.start()
    try:
        refused = _refused(mo_filter.read_entries, hostile, why="plural forms")
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    _ok(refused, "1366 NUL plural msgstr not refused")
    _ok(peak < 5_000_000, f"1366 peak {peak / 1e6:.1f} MB")
    _ok(_refused(bilingua_adapter._gate_mo, hostile, why="plural forms"), "1366 gate not refused")
    _ok(_refused(mo_filter.MoFilter().parse, hostile, why="plural forms"), "1366 parse not refused")
    # Ordinary plural entries (two and six forms) still read.
    ok = _mo(
        [
            head,
            (b"one file\0%d files", b"un fichier\0%d fichiers"),
            (b"x\0y", b"\0".join([b"a"] * 6)),
        ]
    )
    entries, _codec = mo_filter.read_entries(ok)
    plural = next(e for e in entries if e["msgid"] == "one file")
    _ok(plural["msgstr1"] == "%d fichiers", f"1366 ordinary plural: {plural}")
    _ok("msgstr5" in next(e for e in entries if e["msgid"] == "x"), "1366 six forms")
    print("  1366 MO plural slots are bounded before the split OK")


def test_1373_its_chained_descendant_steps_refused():
    _ran("test_1373_its_chained_descendant_steps_refused")
    from app.filters.xml_its import ItsXmlFilter, XmlFilterError, _check_xpath

    def doc(selector: str) -> bytes:
        rules = (
            '<its:rules xmlns:its="http://www.w3.org/2005/11/its" version="2.0">'
            f'<its:translateRule selector="{selector}" translate="no"/></its:rules>'
        )
        body = "<d>" * 100 + "<e/>" * 4000 + "</d>" * 100  # 100 deep, 4k leaves
        return f"<doc>{rules}{body}<p>Hello there world</p></doc>".encode()

    for sel in (
        "//*//*//*",
        "//*/descendant::*",
        "/doc/descendant-or-self::*//e",
        "//p | //d//e",
        "//p | //li",  # #1528: a union merges node sets quadratically
        "/doc/*/descendant::p",  # #1528: one search from each of many contexts
    ):
        out, dt = _timed(lambda s=sel: ItsXmlFilter().parse(doc(s)))
        _ok(isinstance(out, XmlFilterError) and "only once" in str(out), f"1373 {sel!r}: {out!r}")
        _ok(dt < FAST_S, f"1373 {sel!r} took {dt:.2f}s")
    for sel in (
        "//p",
        "//table/tr/td",
        "/doc/descendant::p",
        "//p[@a='//x//y']",
        "@title",
    ):
        _check_xpath(sel, "selector")  # one search from the root, or none, is still fine
    res = ItsXmlFilter().parse(doc("//e"))
    _ok([u.text for u in res.units] == ["Hello there world"], "1373 ordinary rule")
    print("  1373 ITS selectors search the tree at most once per branch OK")


_TBX_ENTRY = (
    '<termEntry id="e{i}"><langSet xml:lang="en"><tig><term>apple{i}</term></tig></langSet>'
    '<langSet xml:lang="de"><tig><term>Apfel{i}</term></tig></langSet></termEntry>'
)


def _tbx(header="", entries=1, after=""):
    body = "".join(_TBX_ENTRY.format(i=i) for i in range(entries)) + after
    return (
        '<?xml version="1.0" encoding="UTF-8"?><martif type="TBX" xml:lang="en">'
        f"<martifHeader><fileDesc><sourceDesc>{header}</sourceDesc></fileDesc></martifHeader>"
        f"<text><body>{body}</body></text></martif>"
    ).encode()


def test_1381_tbx_open_depth_bounded():
    _ran("test_1381_tbx_open_depth_bounded")
    import tracemalloc

    from app.services import glossary_tbx

    n = 100_000  # 700 KB of nesting after one valid entry: about 40 MB held on the old code
    hostile = _tbx(after="<a>" * n + "</a>" * n)
    tracemalloc.start()
    try:
        try:
            rows, _stats = glossary_tbx.parse_rows(hostile, "en", "de")
            list(rows)
            refused = ""
        except glossary_tbx.TbxError as exc:
            refused = str(exc)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    _ok("deep" in refused, f"1381 deep nesting not refused: {refused!r}")
    _ok(peak < 10_000_000, f"1381 peak {peak / 1e6:.1f} MB for {len(hostile)} bytes")
    rows, _stats = glossary_tbx.parse_rows(
        _tbx(entries=5, after="<a>" * 20 + "</a>" * 20), "en", "de"
    )
    _ok(len(list(rows)) == 5, "1381 ordinary TBX rows")
    print("  1381 TBX import bounds the open element depth OK")


def test_1382_strict_tbx_counts_attributes_and_utf32_tags():
    _ran("test_1382_strict_tbx_counts_attributes_and_utf32_tags")
    from app import config
    from app.filters.xml_guard import tag_budget_exceeded
    from app.services import glossary_tbx

    calls: list[int] = []
    from app.services import tbx_conformance

    real = tbx_conformance.non_los_findings

    def spy(data):
        calls.append(len(data))
        return real(data)

    saved = config.MAX_DOCUMENT_SEGMENTS
    tbx_conformance.non_los_findings = spy
    try:
        config.MAX_DOCUMENT_SEGMENTS = 1_000  # budget 40,000 elements and attributes
        wide = "<p " + " ".join(f'a{i}=""' for i in range(2000)) + "/>"
        hostile = _tbx(header=wide * 25)  # 25 tags (under the '<' budget), 50k attributes
        try:
            glossary_tbx.validate_strict(hostile)
            msg = ""
        except glossary_tbx.TbxError as exc:
            msg = str(exc)
        _ok("too much markup for strict" in msg, f"1382 attribute-heavy strict TBX: {msg!r}")
        _ok(not calls, "1382 strict TBX was parsed before the budget refused it")
    finally:
        config.MAX_DOCUMENT_SEGMENTS = saved
        tbx_conformance.non_los_findings = real
    # BOM-less and BOM UTF-32 tags are counted like every other encoding.
    tag = (
        '<?xml version="1.0" encoding="UTF-32"?><p '
        + " ".join(f'a{i}=""' for i in range(5000))
        + "/>"
    )
    for codec, bom in (
        ("utf-32-le", b""),
        ("utf-32-be", b""),
        ("utf-32-le", b"\xff\xfe\x00\x00"),
        ("utf-32-be", b"\x00\x00\xfe\xff"),
    ):
        _ok(
            tag_budget_exceeded(bom + tag.encode(codec)),
            f"1382 {codec} bom={bool(bom)} tag not counted",
        )
    small = '<?xml version="1.0" encoding="UTF-32"?><p a="1" b="2">Hello</p>'
    _ok(not tag_budget_exceeded(small.encode("utf-32-le")), "1382 ordinary UTF-32 tag")
    _ok(not tag_budget_exceeded(small.encode("utf-16")), "1382 ordinary UTF-16 tag")
    print("  1382 strict TBX counts attributes; UTF-32 tags meet the attribute cap OK")


def _srx(rules: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<srx xmlns="http://www.lisa.org/srx20" version="2.0"><header segmentsubflows="yes"/>'
        f'<body><languagerules><languagerule languagerulename="d">{rules}</languagerule>'
        '</languagerules><maprules><languagemap languagepattern=".*" languagerulename="d"/>'
        "</maprules></body></srx>"
    ).encode()


def test_1399_srx_unicode_properties_not_expanded():
    _ran("test_1399_srx_unicode_properties_not_expanded")
    from app.services import srx

    rule = '<rule break="no"><beforebreak>{p}x{i}</beforebreak><afterbreak>{p}</afterbreak></rule>'
    pat = r"\p{L}" * 198
    hostile = _srx("".join(rule.format(p=pat, i=i) for i in range(4)))  # 8 KB, 4 rules
    out, dt = _timed(srx.parse, hostile)  # about 1.75 s per rule on the old code
    _ok(isinstance(out, srx.SrxDocument), f"1399 parse: {out!r}")
    _ok(dt < FAST_S, f"1399 four \\p{{L}} rules took {dt:.2f}s")
    # Same matches as the spelled-out classes, and the same refusals.
    doc = srx.parse(
        _srx(
            r'<rule break="yes"><beforebreak>[\p{Ll}\p{N}][.!?]</beforebreak>'
            r"<afterbreak>\s+\p{Lu}</afterbreak></rule>"
        )
    )
    spans = doc.segment_spans("Hello there. Next one 7. Again. no break", "en")
    _ok(len(spans) == 3, f"1399 segmentation spans {spans}")
    for bad in (r"\p{Greek}", r"[\P{L}]"):
        _ok(
            _refused_srx(srx.parse, _srx(f"<rule><beforebreak>{bad}</beforebreak></rule>")),
            f"1399 {bad} accepted",
        )
    _ok(srx.icu_to_python(r"\p{L}").startswith("[A-Za-z"), "1399 icu_to_python still spells out")
    # Every door caps the ruleset at 1 MB, and a create's second check reuses the first.
    ok, msg = srx.validate(hostile + b"<!--" + b"x" * (1024 * 1024) + b"-->")
    _ok(not ok and "1 MB" in msg, f"1399 oversized ruleset: {ok} {msg}")
    calls: list[int] = []
    real = srx.parse
    srx.parse = lambda xml: calls.append(1) or real(xml)
    try:
        first = srx.validate(hostile)
        second = srx.validate(hostile)
    finally:
        srx.parse = real
    _ok(first == second and first[0] and len(calls) == 1, f"1399 validate twice: {calls} {first}")
    # The async web and API doors run the check off the event loop.
    import inspect

    from app.web import admin, api_cli_admin_1, api_cli_misc_1

    for mod, fn in (
        (admin, "settings_segmentation_save"),
        (admin, "segprofile_create"),
        (api_cli_admin_1, "api_srx_validate"),
        (api_cli_admin_1, "api_srx_upload"),
        (api_cli_misc_1, "api_segprofiles_create"),
    ):
        src = inspect.getsource(getattr(mod, fn))
        _ok("offload" in src, f"1399 {fn} validates on the event loop")
    print("  1399 SRX rule patterns keep \\p{L} native (no 330x expansion) OK")


def _refused_srx(fn, *a):
    from app.services import srx

    try:
        fn(*a)
    except srx.SrxError:
        return True
    return False


def test_1470_1471_srx_stamp_full_digest_and_cached():
    _ran("test_1470_1471_srx_stamp_full_digest_and_cached")
    import hashlib

    from app.services import srx

    ruleset = _srx(
        '<rule break="yes"><beforebreak>;</beforebreak><afterbreak> </afterbreak></rule>'
    )
    stamp = srx.engine_identity_for_bytes(True, ruleset)
    _ok(stamp == "srx:" + hashlib.sha256(ruleset).hexdigest(), f"1471 stamp {stamp}")
    calls: list[int] = []
    real_parse = srx.parse

    def counting_parse(xml):
        calls.append(1)
        return real_parse(xml)

    saved_resolver = srx._PROFILE_BLOB_RESOLVER
    lookups: list[str] = []

    def resolver(want):
        lookups.append(want)
        return ruleset if srx._hash_matches(ruleset, want) else None

    srx.parse = counting_parse
    srx.register_profile_blob_resolver(resolver)
    try:
        for _ in range(50):  # one export, 50 paragraphs
            spans = srx.segment_spans_for_engine("One; two; three", "en", stamp)
        _ok(spans and len(spans) == 3, f"1470 spans {spans}")
        _ok(
            len(calls) <= 1 and len(lookups) <= 1,
            f"1470 parses {len(calls)} lookups {len(lookups)}",
        )
        # A document stamped before #1471 (12-char sha1 prefix) still resolves.
        legacy = "srx:" + hashlib.sha1(ruleset, usedforsecurity=False).hexdigest()[:12]
        _ok(srx.segment_spans_for_engine("One; two", "en", legacy) is not None, "1471 legacy stamp")
        # A ruleset whose sha1 prefix matches is not taken for a full-digest stamp.
        other = _srx(
            '<rule break="yes"><beforebreak>,</beforebreak><afterbreak> </afterbreak></rule>'
        )
        digest = stamp[4:]
        _ok(not srx._hash_matches(other, digest) and srx._hash_matches(ruleset, digest), "1471")
    finally:
        srx.parse = real_parse
        srx.register_profile_blob_resolver(saved_resolver)
    print("  1470/1471 SRX stamps use the full digest and resolve once OK")


def test_1416_pdf_slot_wait_bounded():
    _ran("test_1416_pdf_slot_wait_bounded")
    import threading

    from app.filters import pdf_filter

    saved = (pdf_filter._slots_sem, getattr(pdf_filter, "PDF_SLOT_WAIT_S", None))
    pdf_filter._slots_sem = threading.BoundedSemaphore(1)
    pdf_filter.PDF_SLOT_WAIT_S = 0.3
    pdf_filter._slots_sem.acquire()  # every PDFium slot is held by slow files
    box: list = []
    t = threading.Thread(
        target=lambda: box.append(_timed(pdf_filter._ChildBackend, b"%PDF-1.4")), daemon=True
    )
    try:
        t.start()
        t.join(5)
        _ok(box, "1416 PDF parse waited with no limit for a slot")
        out, dt = box[0]
        _ok("busy" in str(out) and dt < 3, f"1416 slot wait: {out!r} after {dt:.2f}s")
    finally:
        pdf_filter._slots_sem.release()
        if t.is_alive():
            t.join(10)
        pdf_filter._slots_sem, wait = saved
        if wait is not None:
            pdf_filter.PDF_SLOT_WAIT_S = wait
    print("  1416 PDF slot wait is bounded and refused as busy OK")


def test_1417_toml_key_path_bounded_in_scanner():
    _ran("test_1417_toml_key_path_bounded_in_scanner")
    import tracemalloc

    from app.filters.toml_filter import TomlFilter

    flt = TomlFilter()
    key = ".".join(["k"] * 300)
    hostile = (key + " = [" + ", ".join(['"hello world"'] * 10_000) + "]\n").encode()
    for fn in (flt.parse, flt.records):
        tracemalloc.start()
        try:
            refused = _refused(fn, hostile, why="nested too deeply")
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        _ok(refused, f"1417 {fn.__name__}: 300-part key not refused")
        _ok(peak < 20_000_000, f"1417 {fn.__name__} peak {peak / 1e6:.1f} MB")
    _ok(_refused(flt.build, hostile, {}, why="nested too deeply"), "1417 build not refused")
    ok = b'[a.b.c]\nd.e = ["Hello there world", "Second string here"]\n[[x.y]]\nz = "Third one"\n'
    _ok(len(flt.parse(ok).units) == 3, "1417 ordinary TOML")
    print("  1417 TOML key paths are bounded in the scanner OK")


def test_1472_tabular_import_streams_rows():
    _ran("test_1472_tabular_import_streams_rows")
    import tracemalloc

    from app.services import tabular_import as tab

    data = ("source,target,c,d,e\n" + "ab,cd,ef,gh,ij\n" * 100_000).encode()  # 1.5 MB
    peaks = {}
    for name, fn in (
        ("tm", lambda: tab.tm_tmx(data, "x.csv", "en", "de")),  # old peak about 63 MB
        ("glossary", lambda: tab.glossary_csv(data, "x.tsv")),  # old peak about 21 MB
    ):
        tracemalloc.start()
        try:
            out = fn()
            peaks[name] = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        _ok(out.count(b"<tu>" if name == "tm" else b"\r\n") >= 100_000, f"1472 {name} output")
    _ok(peaks["tm"] < 20_000_000, f"1472 tm peak {peaks['tm'] / 1e6:.1f} MB")
    _ok(peaks["glossary"] < 12_000_000, f"1472 glossary peak {peaks['glossary'] / 1e6:.1f} MB")
    # Same output as before for ordinary files: blank leading rows, no header, header.
    tmx = tab.tm_tmx(b"\n\nHello,Hallo\nCat,Katze\n", "x.csv", "en", "de")
    _ok(tmx.count(b"<tu>") == 2 and b"Katze" in tmx, f"1472 headerless TM {tmx!r}")
    gl = tab.glossary_csv(b"\nsource\ttarget\tdefinition\nCat\tKatze\tan animal\n", "x.tsv")
    _ok(
        gl.startswith(b"source_term,target_term,definition\r\nCat,Katze,an animal"),
        f"1472 glossary {gl!r}",
    )
    _ok(
        _refused(tab.tm_tmx, b"one\ntwo\n", "x.csv", "en", "de", why="two columns"),
        "1472 one column",
    )
    print("  1472 spreadsheet TM and glossary imports stream their rows OK")


def test_1510_paired_span_bodies_linear():
    _ran("test_1510_paired_span_bodies_linear")
    from app.services import native, quality_common, segment

    n = 6000  # 54k chars of nested pairs: about 2 s per call on the old code
    nested = "⟦g1⟧" * n + "x" + "⟦/g1⟧" * n
    out, dt = _timed(segment.paired_span_bodies, nested)
    _ok(out == {"g1": True}, f"1510 nested verdict {out!r}")
    _ok(dt < FAST_S, f"1510 nested pairs took {dt:.2f}s")
    # Same verdicts as before: blank, point tokens only, nested words, emptied span.
    OPN, CLS = "⟦", "⟧"
    s = (
        f"{OPN}r1{CLS}A{OPN}r2{CLS} {OPN}x3{CLS} {OPN}/r2{CLS}{OPN}/r1{CLS}"
        f"{OPN}g4{CLS}{OPN}g5{CLS}b{OPN}/g5{CLS}{OPN}/g4{CLS}"
    )
    want_verdicts = {"r2": False, "r1": True, "g5": True, "g4": True}
    _ok(segment.paired_span_bodies(s) == want_verdicts, "1510 verdicts")
    _ok(segment.paired_span_bodies(f"{OPN}g1{CLS}{OPN}/g2{CLS}x") == {}, "1510 unmatched close")
    src, tgt = f"{OPN}r1{CLS}Acme{OPN}/r1{CLS} x", f"{OPN}r1{CLS}{OPN}/r1{CLS} Acme x"
    _ok(quality_common.tag_damage_py(src, tgt) == "inline tag emptied span r1", "1510 emptied span")
    _ok(quality_common.tag_damage_py(src, src) == "", "1510 clean pair")
    # The native port's stamp follows the new Python reference.
    with open(
        os.path.join(_ROOT, "native", "locos_native", "src", "stamps.rs"), encoding="utf-8"
    ) as fh:
        stamps = fh.read()
    want = f'("tag_damage", "{native.fingerprint("tag_damage")}")'
    _ok(want in stamps, "1510 tag_damage stamp is stale")
    print("  1510 paired span bodies are judged in linear time OK")


def main():
    test_1356_bplist_shared_non_string_leaves_bounded()
    test_1360_email_content_language_not_parsed_on_export()
    test_1361_flare_markup_counted_before_structured_parse()
    test_1366_mo_plural_slots_bounded()
    test_1373_its_chained_descendant_steps_refused()
    test_1381_tbx_open_depth_bounded()
    test_1382_strict_tbx_counts_attributes_and_utf32_tags()
    test_1399_srx_unicode_properties_not_expanded()
    test_1416_pdf_slot_wait_bounded()
    test_1417_toml_key_path_bounded_in_scanner()
    test_1470_1471_srx_stamp_full_digest_and_cached()
    test_1472_tabular_import_streams_rows()
    test_1510_paired_span_bodies_linear()
    defined = {
        n
        for n, v in globals().items()
        if n.startswith("test_") and isinstance(v, types.FunctionType)
    }
    missing = sorted(defined - set(_RAN))
    _ok(not missing, f"tests defined but not run: {missing}")
    print("SEC LOCOS5 FILTERS OK")


if __name__ == "__main__":
    main()
