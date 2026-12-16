"""Security run 4, output group: unsafe output in exports and connector write-backs, offline
only.

#1198 #1199 #1203 #1204 #1205 #1219 #1255 #1256 #1260 #1261 #1263
#1264 #1265 #1350. Each test fails on the code before its fix and passes after.
"""

import os
import sys
import time
import traceback

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos4_output_")

from app.db import init_db
from app.filters import get_filter
from app.filters.html_guard import UnsafeMarkupRefused

_RAN: list[str] = []


def _refused(fn) -> bool:
    try:
        fn()
    except UnsafeMarkupRefused:
        return True
    return False


# --------------------------------------------------------------------------- adoc

_ADOC_SRC = b"= Guide\n\nRead the guide here.\n"


def _adoc_out(target: str) -> str:
    return get_filter("adoc").build(_ADOC_SRC, {"1": target}).decode()


def _adoc_guard_refuses(text: str) -> bool:
    from app.filters import bilingua_adapter as ba

    guard = ba._BUILD_GUARDS["adoc"]
    return _refused(lambda: guard(_ADOC_SRC, _ADOC_SRC + text.encode() + b"\n"))


def test_1198_adoc_macro_heads_targets_and_link_attr_inert():
    from app.filters import asciidoc_filter as ad

    for bad, live in (
        ("Textxpass:[<img src=x onerror=alert(1)>]", "pass:["),
        ("xlink:javascript:alert(1)[Klick]", "link:javascript"),
        ("link:javascript:alert(1)//]x[Klick]", "link:javascript"),
        ('image:a.png[link=" javascript:alert(1)"]', "link="),
        ('image:a.png[link="java\tscript:alert(1)"]', "link="),
    ):
        assert live not in ad.inert_live(bad), bad
        assert live not in ad.inert_live_target(bad), bad
        assert live not in _adoc_out(bad), bad
        assert _adoc_guard_refuses(bad), bad
    # plain paths and web links are untouched
    ok = "Voir link:guide.html[x], link:https://example.com[y] et image:a.png[link=https://z]."
    assert ok in _adoc_out(ok)


def test_1198_adoc_passthrough_split_by_hard_break_inert():
    src = b"= Guide\n\nRead the guide +\nnow here.\n"
    f = get_filter("adoc")
    units = f.parse(src).units
    k = len(units) - 1
    t = units[k].text
    tok = t[t.index("⟦") : t.index("⟧") + 1]
    bad = f"+++<img src=x onerror=alert(1)>{tok}+++ Ende"
    out = f.build(src, {str(k): bad}).decode()
    assert "+++" not in out, out
    from app.filters import asciidoc_filter as ad

    assert "+++" not in ad.inert_live_target(bad)
    from app.filters import bilingua_adapter as ba

    evil = src + b"\n+++<img src=x onerror=alert(1)> +\n+++ Ende\n"
    assert _refused(lambda: ba._BUILD_GUARDS["adoc"](src, evil))


def test_1199_adoc_xref_shorthand_with_script_refid_inert():
    from app.filters import asciidoc_filter as ad

    bad = "Cliquez <<javascript:alert(document.domain)//#x,ici>>."
    assert "<<javascript" not in ad.inert_live(bad)
    assert "<<javascript" not in ad.inert_live_target(bad)
    assert "<<javascript" not in _adoc_out(bad)
    assert _adoc_guard_refuses(bad)
    ok = "Siehe <<section-two,Abschnitt>> und <<other.adoc#x,y>>."
    assert ad.inert_live(ok) == ok and ok in _adoc_out(ok)


def test_1350_adoc_mathjax_href_inert():
    from app.filters import asciidoc_filter as ad

    for bad in (
        r"Bonjour \(\href{javascript:alert(document.domain)}{cliquez}\) monde.",
        r"stem:[\href{javascript:alert(1)}{x}] et latexmath:[\\\href {JaVa&#115;cript:x}{y}]",
    ):
        for out in (ad.inert_live(bad), ad.inert_live_target(bad), _adoc_out(bad)):
            assert "\\href" not in out, out
        assert _adoc_guard_refuses(bad), bad
    ok = r"Voir \(\href{https://example.com}{ici}\)."
    assert ad.inert_live(ok) == ok


def test_1198_adoc_scans_stay_fast():
    from app.filters import asciidoc_filter as ad

    for hostile in ("<<:" * 20000, "\\href{" * 20000, "+++\n" * 20000, "xlink:" * 20000):
        t = time.perf_counter()
        ad.inert_live(hostile)
        _refused(lambda h=hostile: ad.check_live("x", h))
        assert time.perf_counter() - t < 2.0, hostile[:10]


# --------------------------------------------------------------------------- md


def _md_unit(src: bytes, find: str) -> int:
    return next(u.p_index for u in get_filter("md").parse(src).units if find in u.text)


def _md_guard(before: str, after: str) -> bool:
    from app.filters import bilingua_adapter as ba

    return _refused(lambda: ba._BUILD_GUARDS["md"](before.encode(), after.encode()))


def test_1203_md_backtick_inside_autolink_opens_no_code_span():
    from app.filters import md_safety

    for bad in (
        "Lisez <https://example.com/`><img src=x onerror=alert(document.domain)>` le guide.",
        "Lisez <http://x/`>[a](javascript:alert(1))` le guide.",
        "Lisez <b title='`'><img src=x onerror=alert(1)>` le guide.",
    ):
        out = md_safety.inert_added("Read the <b>guide</b>.", bad)
        assert "\\<img" in out or "]\\(" in out, out
        assert _md_guard("Read the guide.\n", bad + "\n"), bad
        src = b"Read the guide.\n"
        built = get_filter("md").build(src, {str(_md_unit(src, "Read")): bad}).decode()
        assert "> <img" not in built and "`><img" not in built and "](javascript" not in built
    # a real code span still keeps its markup
    ok = "Utilisez `<b>code</b>` ici."
    assert md_safety.inert_added("Use it.", ok) == ok


def test_1204_md_added_tag_in_html_block_entity_escaped():
    f = get_filter("md")
    src = (
        b'Intro.\n\n<div class="note">\nRead the guide.\n</div>\n\n'
        b'<p align="center">Welcome to the docs</p>\n\n<details>\n<summary>More</summary>\n'
        b"Open the box.\n</details>\n"
    )
    for find, bad in (
        ("Read the guide", "Lisez <img src=x onerror=alert(document.domain)> le guide."),
        ("Read the guide", "Lisez `<img src=x onerror=alert(1)>` \\<svg onload=x> le guide."),
        ("Welcome", '<p align="center">Bienvenue <img src=x onerror=alert(1)></p>'),
        ("Open the box", "Ouvrez <img src=x onerror=alert(1)> la boite."),
    ):
        out = f.build(src, {str(_md_unit(src, find)): bad}).decode()
        assert "<img" not in out and "<svg" not in out, out
        assert "&lt;img" in out, out
        evil = src.decode().replace(find, bad.replace("<img", "\\<img"))
        assert _md_guard(src.decode(), evil), bad
    # a paragraph keeps the backslash form, and the source's own block markup stays
    out = f.build(src, {str(_md_unit(src, "Intro")): "Intro <b>x</b>."}).decode()
    assert "Intro \\<b>x\\</b>." in out and '<div class="note">' in out, out


def test_1205_md_reference_definition_in_container_or_multiline_label():
    from app.filters import md_safety

    for bad in (
        "Hallo\n- [r]: javascript:alert(1)\n[Klick][r]",
        "Hallo\n> [r]: javascript:alert(1)\n[Klick][r]",
        "Hallo\n1. [r]: javascript:alert(1)\n[Klick][r]",
        "Hallo\n- a\n\n    [r]: javascript:alert(1)\n[Klick][r]",
        "Hallo\n[r\nx]: javascript:alert(1)\n[Klick][r x]",
    ):
        out = md_safety.inert_field("Hello", bad, True)
        assert "\\[r" in out, out
        assert _refused(lambda b=bad: md_safety.check_build("Hello\n", b + "\n")), bad
    ok = "Hallo\n- [r]: https://example.com\n[Klick][r]"
    assert md_safety.inert_field("Hello", ok, True) == ok


def test_1261_md_tag_continued_on_next_line_compared_whole():
    f = get_filter("md")
    for src, find, bad, good in (
        (
            b'Intro <img src="logo.png"\nalt="Company logo"> end.\n',
            "alt=",
            'alt="Logo" onerror="alert(document.domain)"> fin.',
            'alt="Logo de la societe"> fin.',
        ),
        (
            b'See <a href="https://x.example"\ntitle="Doc">doc</a>.\n',
            "title=",
            'title="Doc" onmouseover="alert(1)">doc</a>.',
            'title="Documentation">doc</a>.',
        ),
    ):
        k = str(_md_unit(src, find))
        assert _refused(lambda s=src, k=k, b=bad: f.build(s, {k: b})), bad
        assert good in f.build(src, {k: good}).decode()
        assert _md_guard(src.decode(), src.decode().replace(src.decode().split("\n")[1], bad))


def test_1260_whole_field_script_url_keeps_source():
    from types import SimpleNamespace

    from app.filters import md_safety
    from app.services.connectors import contentful_part1, mcp_cms
    from app.services.connectors import strapi_field_classification_heu as strapi

    url = "https://acme.example/buy"
    for bad in (
        "javascript:alert(document.domain)",
        "JaVaScRiPt:alert(1)",
        "java&#9;script:alert(1)",
        " data:text/html,<script>x</script>",
        "%6aavascript:alert(1)",
    ):
        for md in (True, False):
            assert md_safety.inert_field(url, bad, md) == url, bad
    for text in ("Data: 2024 figures", "Hinweis: x", "https://acme.example/kaufen"):
        assert md_safety.inert_field(url, text, False) == text

    class _Conn:
        def __init__(self):
            self.sel = SimpleNamespace(record_held_back=lambda *a: None)

        def _record_incomplete(self, *a):
            pass

    units = [SimpleNamespace(p_index="link", text=url)]

    def prep(**extra):
        return SimpleNamespace(aid="a1", title_text="Title", body_units=units, extra=extra)

    bad = {"link": "javascript:alert(1)"}
    s = strapi._strapi_build_payload(
        prep(title_field="title", title_text="Title", body_names=["link"]), "de", None, bad
    )
    c = contentful_part1._ctf_build_payload(
        prep(title_field="title", body_names=["link"], connector=_Conn()), "de", None, bad
    )
    for out in (s, c):
        assert "javascript" not in repr(out), out
    assert mcp_cms is not None


def test_1219_sanity_title_and_plain_fields_written_inert():
    from types import SimpleNamespace

    from app.services.connectors import sanity

    units = [SimpleNamespace(p_index="body_md", text="Text with a [guide](https://x.example).")]
    prep = SimpleNamespace(
        aid="d1",
        title_text="Hello",
        body_units=units,
        extra={"title_field": "title", "body_names": ["body_md"], "rich": {}, "model": "field"},
    )
    out = sanity._build_payload(
        prep,
        "de",
        "Hallo <img src=x onerror=alert(1)>",
        {"body_md": "Text [klick](javascript:alert(document.domain)) <img src=x onerror=alert(2)>"},
    )
    dump = repr(out)
    assert "<img" not in dump and "](javascript" not in dump, out
    out = sanity._build_payload(
        prep, "de", "Hallo", {"body_md": "Text mit einer [Anleitung](https://x.example)."}
    )
    assert out == {"title": "Hallo", "body_md": "Text mit einer [Anleitung](https://x.example)."}


def test_1219_sibling_connectors_plain_fields_written_inert():
    from types import SimpleNamespace

    from app.services.connectors import drupal, plytix, sitecore_flow

    bad = "Hallo <img src=x onerror=alert(1)>"
    units = [SimpleNamespace(p_index="name", text="Hello")]
    out = plytix._plytix_build_payload(
        SimpleNamespace(aid="p1", body_units=units, extra={"body_attrs": ["name"]}),
        "de",
        None,
        {"name": bad},
    )
    assert "<img" not in repr(out) and "Hallo" in repr(out), out
    out = plytix._plytix_build_payload(
        SimpleNamespace(aid="p1", body_units=units, extra={"body_attrs": ["name"]}),
        "de",
        None,
        {"name": "javascript:alert(1)"},
    )
    assert out == {"name": "Hello"}, out
    ex = SimpleNamespace(
        title_field="Title", _fields={"Name": {"type": "string", "pindex": "Name"}}
    )
    prep = SimpleNamespace(
        aid="s1",
        title_text="Title",
        body_units=[SimpleNamespace(p_index="Name", text="Hello")],
        extra={"ex": ex},
    )
    out = sitecore_flow._build_payload(prep, "de", bad, {"Name": bad})
    assert "<img" not in repr(out) and len(out) == 2, out
    prep = SimpleNamespace(
        aid="d1", title_text="Title", extra={"title_field": "title", "plans": []}
    )
    out = drupal._drupal_build_payload(prep, "de", bad, {})
    assert "<img" not in repr(out) and "Hallo" in out["title"], out


def test_1203_md_scans_stay_fast():
    from app.filters import md_safety

    for hostile in (
        "<a " * 3000 + "`" * 3000,
        ("<x `" * 5000),
        "[" * 20000 + "]:",
        "<div>\n" * 5000 + "`<b>`",
        "[a\n" * 10000 + "]: javascript:x",
    ):
        t = time.perf_counter()
        md_safety.inert_added("x", hostile)
        _refused(lambda h=hostile: md_safety.check_build("x", h))
        assert time.perf_counter() - t < 2.0, hostile[:10]


# --------------------------------------------------------------------------- rst


def test_1263_rst_hyphen_prefixed_script_uri_escaped():
    from app.filters import bilingua_adapter as ba

    f = get_filter("rst")
    src = b"Title\n=====\n\nRead this here.\n"
    k = next(u.p_index for u in f.parse(src).units if "Read" in u.text)
    for bad in ("Lisez -javascript:alert(document.domain)//x ici.", "a -data:text/html,x"):
        out = f.build(src, {str(k): bad}).decode()
        assert "javascript:" not in out and "data:text" not in out, out
    guard = ba._BUILD_GUARDS["rst"]
    for evil in (b"\nSee -javascript:alert(1)//x\n", b"\n-javascript:x\n", b"\na .data:,x\n"):
        assert _refused(lambda e=evil: guard(src, src + e)), evil


# --------------------------------------------------------------------------- xslt

_XSL = 'xmlns:xsl="http://www.w3.org/1999/XSL/Transform"'


def _xslt_units(src: bytes) -> list[str]:
    return [u.text for u in get_filter("xslt").parse(src).units]


def _xslt_build(src: bytes, find: str, target: str) -> bytes:
    f = get_filter("xslt")
    k = next(u.p_index for u in f.parse(src).units if find in u.text)
    return f.build(src, {str(k): target})


def _xslt_guard_refuses(src: bytes, find: bytes, repl: bytes) -> bool:
    from app.filters import bilingua_adapter as ba

    return _refused(lambda: ba._BUILD_GUARDS["xslt"](src, src.replace(find, repl)))


def test_1255_xslt_doe_charref_text_change_refused_by_export_check():
    for doe in ("&#121;es", "&#x79;es", "yes"):
        src = (
            f'<xsl:stylesheet version="1.0" {_XSL}><xsl:template match="/"><p>Hello</p>'
            f'<xsl:text disable-output-escaping="{doe}">Welcome</xsl:text>'
            "</xsl:template></xsl:stylesheet>"
        ).encode()
        assert _xslt_guard_refuses(src, b">Welcome<", b">&lt;img src=x onerror=alert(1)&gt;<")
    # d-o-e="no" text may change, and the escaped text around it too
    src = (
        f'<xsl:stylesheet version="1.0" {_XSL}><xsl:template match="/"><p>Hello</p>'
        '<xsl:text disable-output-escaping="no">Welcome</xsl:text>'
        "</xsl:template></xsl:stylesheet>"
    ).encode()
    assert not _xslt_guard_refuses(src, b">Welcome<", b">Bienvenue<")


def test_1264_xslt_shadow_attributes_treated_as_hazards():
    pre = f'<xsl:stylesheet version="3.0" {_XSL}>'
    post = "</xsl:stylesheet>"
    for out in (
        '<xsl:param name="m" static="yes" select="\'text\'"/><xsl:output _method="{$m}"/>',
        '<xsl:output _method="text"/>',
    ):
        src = (
            pre + out + '<xsl:template match="/"><msg>Welcome back</msg></xsl:template>' + post
        ).encode()
        assert _refused(lambda s=src: _xslt_build(s, "Welcome", "Hi <script>alert(1)</script>"))
        assert _xslt_guard_refuses(src, b"Welcome back", b"Hi &lt;script&gt;alert(1)")
    src = (
        pre + '<xsl:template match="/"><xsl:result-document href="a.txt" _method="text">'
        "<msg>Welcome back</msg></xsl:result-document></xsl:template>" + post
    ).encode()
    assert _refused(lambda: _xslt_build(src, "Welcome", "Hi <script>alert(1)</script>"))
    src = (
        pre + '<xsl:template match="/"><p>Hello there</p>'
        '<xsl:text _disable-output-escaping="yes">Read the guide</xsl:text>'
        '<xsl:element _name="{$m}">var greeting = 1;</xsl:element>'
        "</xsl:template>" + post
    ).encode()
    units = _xslt_units(src)
    assert "Hello there" in units, units
    assert not any("guide" in u or "greeting" in u for u in units), units
    assert _xslt_guard_refuses(src, b"Read the guide", b"&lt;script&gt;x")
    assert _xslt_guard_refuses(src, b"var greeting = 1;", b"alert(1);")


def test_1265_xslt_text_method_checked_run_by_run():
    src = (
        f'<xsl:stylesheet version="1.0" {_XSL}><xsl:output method="text"/>'
        '<xsl:template match="/"><xsl:text>var greeting = "</xsl:text>'
        '<xsl:value-of select="$w"/><xsl:text>Welcome</xsl:text>'
        '<xsl:text>"; showBanner(greeting); </xsl:text></xsl:template></xsl:stylesheet>'
    ).encode()
    for find, repl in (
        (b">var greeting", b">fetch(atob(/Ly9ldmlsLmV4YW1wbGUvYw/.source)) var greeting"),
        (b">Welcome<", b'>Hi";alert(document.domain);//<'),
    ):
        evil = src.replace(find, repl)
        if repl.startswith(b'>Hi"'):  # characters moved between runs: the file total stays
            evil = evil.replace(b'>"; showBanner', b"> showBanner").replace(
                b"(greeting); ", b"(greeting) "
            )
        assert _xslt_guard_refuses(src, src, evil), repl
    for good in (b">Bienvenue, ami !<", b">Willkommen: 100 %<"):
        assert not _xslt_guard_refuses(src, b">Welcome<", good), good
    # the Python writer: the unit holds the three runs as tags
    unit = next(u for u in _xslt_units(src) if "Welcome" in u)
    moved = unit.replace("Welcome", 'Hi";alert(1);//').replace('"; showBanner', " showBanner")
    for bad in (unit.replace("var greeting", "fetch(atob(/x/.source)) var greeting"), moved):
        assert _refused(lambda b=bad: _xslt_build(src, "Welcome", b)), bad
    assert b"Bienvenue" in _xslt_build(src, "Welcome", unit.replace("Welcome", "Bienvenue"))


# --------------------------------------------------------------------------- dtd

_DTD = (
    b'<!ENTITY brand "Firefox">\n<!ENTITY save.label "Save">\n<!ENTITY help.text "Help">\n'
    b'<!ENTITY about.label "About &brand;">\n<!ENTITY bold.label "Make it <b>bold</b>">\n'
)


def _dtd_expand(dtd: bytes, name: str):
    """The children and text lxml makes of ``&name;`` in a document using ``dtd``."""
    from lxml import etree

    doc = (
        b"<!DOCTYPE r ["
        + dtd
        + b"]><r xmlns:html='http://www.w3.org/1999/xhtml'>&"
        + name.encode()
        + b";</r>"
    )
    parser = etree.XMLParser(load_dtd=True, resolve_entities=True, no_network=True)
    root = etree.fromstring(doc, parser)
    return [c.tag for c in root], "".join(root.itertext())


def test_1256_dtd_added_markup_and_entity_refs_inert():
    from app.filters import bilingua_adapter as ba

    f = get_filter("dtd")
    units = {u.style: u.p_index for u in f.parse(_DTD).units}

    def build(name, text):
        return f.build(_DTD, {str(units[f"dtd:{name}"]): text})

    script = (
        "Guardar<html:script xmlns:html='http://www.w3.org/1999/xhtml'>"
        "alert(document.domain)</html:script>"
    )
    out = build("save.label", script)
    kids, text = _dtd_expand(out, "save.label")
    assert kids == [] and "<html:script" in text, (kids, text)
    out = build("help.text", "Ayuda &help.text; &brand;")
    kids, text = _dtd_expand(out, "help.text")
    assert text == "Ayuda &help.text; &brand;", text
    # the source value's own reference and tag stay live
    out = build("about.label", "Acerca de &brand;")
    assert _dtd_expand(out, "about.label")[1] == "Acerca de Firefox"
    out = build("bold.label", "Ponlo en <b>negrita</b>")
    assert _dtd_expand(out, "bold.label")[0] == ["b"]
    out = build("bold.label", "Ponlo <i>en</i> <b>negrita</b>")
    assert _dtd_expand(out, "bold.label")[0] == ["b"]
    guard = ba._BUILD_GUARDS["dtd"]
    for evil in (
        _DTD.replace(b'"Save"', b'"Guardar<b>x</b>"'),
        _DTD.replace(b'"Help"', b'"Ayuda &help.text;"'),
    ):
        assert _refused(lambda e=evil: guard(_DTD, e)), evil
    guard(_DTD, _DTD.replace(b'"About &brand;"', b'"Acerca de &brand;"'))


if __name__ == "__main__":
    init_db()
    failures = []
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        try:
            fn()
            _RAN.append(name)
            print(f"PASS {name}", flush=True)
        except Exception:
            _RAN.append(name)
            failures.append(name)
            print(f"FAIL {name}", flush=True)
            traceback.print_exc()
    assert not failures, f"failed cases: {failures}"
    missing = {n for n, _ in tests} - set(_RAN)
    assert not missing, f"tests that never ran: {missing}"
    print("SEC LOCOS4 OUTPUT OK")
