"""Offline regressions for security run 6 output guards.

Documented in: docs/architecture/translation-pipeline.md
"""

import os
import sys
import traceback

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos6_output_")

from app.filters import get_filter
from app.filters.html_guard import UnsafeMarkupRefused


def _refused(fn):
    try:
        fn()
    except UnsafeMarkupRefused:
        return True
    return False


def test_1518_macro_attributes():
    from app.filters import asciidoc_filter as ad
    from app.filters.bilingua_adapter import _guard_adoc

    for bad in (
        'See link:https://example.com[docs,role=x" onmouseover="alert(1)] here.',
        'See image:a.png[photo,role=x" onerror="alert(2)] here.',
        'See link:https://example.com[docs,title=y" onmouseover="alert(3)] here.',
    ):
        assert '"' not in ad.inert_live(bad)
        assert '"' not in ad.inert_live_target(bad)
        assert _refused(lambda bad=bad: ad.check_live("See docs here.", bad))
        assert _refused(lambda bad=bad: _guard_adoc(b"See docs here.", bad.encode()))
        out = get_filter("adoc").build(b"See docs here.\n", {"0": bad}).decode()
        assert 'onmouseover="' not in out and 'onerror="' not in out
    src = b"See link:https://example.com[docs] here.\n"
    f = get_filter("adoc")
    parsed = f.parse(src)
    u = parsed.units[0]
    target = u.text.replace("docs", 'doc,role=x" onmouseover="alert(1)')
    assert _refused(lambda: f.build(src, {str(u.p_index): target}))
    # plain link text with an apostrophe or quotes is no attribute list: still exported
    for text in ("l'aide", 'the "docs"'):
        out = f.build(src, {str(u.p_index): u.text.replace("docs", text)}).decode()
        assert text + "]" in out, out
        ad.check_live("See docs[x] here.", "Voir docs[" + text + "] ici.")


def test_1519_quote_forms():
    from app.filters import asciidoc_filter as ad
    from app.filters.bilingua_adapter import _guard_adoc

    for marks in ('"`guide`"', "'`guide`'", "$$guide$$"):
        for role in ("x", "#a"):
            bad = "Read [" + role + '" onmouseover="alert(1)]' + marks
            for out in (ad.inert_live(bad), ad.inert_live_target(bad), ad._text_part(bad, None)):
                assert 'onmouseover="' not in out
            assert _refused(lambda bad=bad: ad.check_live("Read guide", bad))
            assert _refused(lambda bad=bad: _guard_adoc(b"Read guide", bad.encode()))


def test_1522_long_tag():
    from app.filters import md_safety as ms

    src = 'See <a href="https://example.com" title="Docs">docs</a> here.'
    bad = 'See <a href="https://example.com" title="' + "T" * 1100
    bad += '`">docs</a> <img src=x onerror=alert(1)> end`.'
    assert "\\<img" in ms.inert_added(src, bad)
    assert _refused(lambda: ms.check_build(src, bad))
    f = get_filter("md")
    out = f.build(src.encode(), {"0": bad}).decode()
    assert "\\<img" in out


def test_1523_block_boundaries():
    from app.filters import md_safety as ms

    for src in (
        "# Title\nIntro line one\ncontinues here\n",
        "- First item\n- Second item\n  more text\n",
    ):
        f = get_filter("md")
        parsed = f.parse(src.encode())
        targets = {
            str(u.p_index): t
            for u, t in zip(
                parsed.units,
                ("Titre `", "Intro un `", "`<img src=x onerror=alert(1)>` suite"),
                strict=True,
            )
        }
        assert _refused(lambda f=f, src=src, targets=targets: f.build(src.encode(), targets)), src
    assert _refused(
        lambda: ms.check_build(
            "Title\nText\n", "# Titre `\nIntro un `\n`<img src=x onerror=alert(1)>` suite\n"
        )
    )
    assert _refused(
        lambda: ms.check_build(
            "Intro\nText\n", "Intro un `\n`<img src=x onerror=alert(1)>` suite\n"
        )
    )


def test_1524_mdx_crossline():
    from app.filters.bilingua_adapter import _BUILD_GUARDS
    from app.filters.mdx_filter import inert_unmatched_ticks

    f = get_filter("mdx")
    src = b"# Guide\n\nIntro line one\ncontinues here\n"
    for body in ("{globalThis.alert(document.domain)}", '<img src="x" onError={() => alert(1)} />'):
        out = f.build(src, {"1": "Intro un `", "2": "`" + body + "` suite"}).decode()
        assert "Intro un \\`" in out, out
    out = f.build(src, {"2": "{alert(2)}"}).decode()
    assert "\\{alert(2)\\}" in out
    assert inert_unmatched_ticks("Intro `") == "Intro \\`"
    assert inert_unmatched_ticks("`{safe}`") == "`{safe}`"
    source = b"Intro `\ncontinues here\n"
    for body in ("{alert(1)}", "<img onError={alert(1)} />"):
        # An unmatched tick inherited from the source also must not expose new code.
        target = "`" + body + "` suite"
        assert _refused(lambda target=target: f.build(source, {"1": target}))
        bad = source.replace(b"continues here", target.encode())
        assert _refused(lambda bad=bad: _BUILD_GUARDS["mdx"](source, bad))


def test_1557_field_paragraphs():
    from app.filters import md_safety as ms

    src = "Intro text.\n\nSee the docs."
    bad = "Intro `\n\nVoir [x](javascript:alert(1)) `"
    assert "[x]\\(" in ms.inert_field(src, bad, markdown=True)
    assert "[x]\\(" in ms.inert_added(src, bad)
    assert ms.inert_added("text", "`safe\ncode`") == "`safe\ncode`"


def test_1554_bilingua_csv_quoting():
    from types import SimpleNamespace
    from unittest.mock import patch

    from app.filters import bilingua_adapter as ba

    # Exercise the adapter merge boundary with the wheel's unquoted output.
    # The wheel is optional; this test runs offline on installations without it.
    for fmt, delim in (("csv", ","), ("tsv", "\t")):
        src = ("id" + delim + "Hello\n").encode()

        class Doc:
            value = "Hello"

            def locos_set_targets(self, targets):
                self.value = targets["s0"]
                return self, {}

            def merge(self, delim=delim, **kwargs):
                v = self.value  # the engine's safe_cell guards a leading trigger only
                return ("id" + delim + ("'" + v if v.startswith("=") else v) + "\n").encode()

        f = ba.BilinguaFilter(fmt)
        units = [{"p_index": 0, "text": "Hello", "segment_id": "s0"}]
        # the start guard is the engine's; the adapter adds no second one
        for target, cell in (("Hallo;=1+1", "Hallo;'=1+1"), ("=x;=1+1", "'=x;'=1+1")):
            with (
                patch.object(ba, "_module", return_value=SimpleNamespace()),
                patch.object(f, "_extract_units", return_value=(Doc(), units, None)),
            ):
                out = f._build(src, {"0": target}, None, {})
            assert out == ("id" + delim + '"' + cell + '"\n').encode(), out


def test_1573_airtable_push():
    from unittest.mock import patch

    from app.services.connectors.airtable import AirtableConnector
    from app.services.connectors.base import PulledItem

    conn = AirtableConnector({"base_id": "base", "table": "table"}, {})
    for bad in (
        "<img src=x onerror=alert(1)>",
        "[Guide](javascript:alert(1))",
        "javascript:alert(1)",
    ):
        item = PulledItem("record", "Body", bad)
        with patch.object(conn, "patch_records", return_value=(1, [], "ok")) as send:
            conn.push([item])
        out = send.call_args.args[2]["record"]["Body"]
        assert out != bad, out
    item = PulledItem("record", "Body", "<b>Bonjour</b>", source_text="<b>Hello</b>")
    with patch.object(conn, "patch_records", return_value=(1, [], "ok")) as send:
        conn.push([item])
    assert send.call_args.args[2]["record"]["Body"] == "<b>Bonjour</b>"


def test_1573_airtable_dynamic():
    import json

    import httpx

    from app.db import init_db
    from app.services import providers
    from app.services.connectors import store
    from tests._piece_patch import set_pieces

    init_db()
    writes = []

    def handler(req):
        if "/meta/" in req.url.path:
            return httpx.Response(
                200,
                json={
                    "tables": [
                        {
                            "id": "tbl1",
                            "name": "Content",
                            "fields": [
                                {"name": "Notes", "type": "richText"},
                                {"name": "Notes (fr-FR)", "type": "richText"},
                            ],
                        }
                    ]
                },
            )
        if req.method == "GET":
            return httpx.Response(
                200, json={"records": [{"id": "recA", "fields": {"Notes": "Read the guide."}}]}
            )
        if req.method == "PATCH":
            body = json.loads(req.content)
            writes.extend(body["records"])
            return httpx.Response(200, json=body)
        raise AssertionError(req)

    conn = store.create(
        "airtable",
        "Output regression",
        {
            "base_id": "appOutput",
            "table": "Content",
            "source_field": "Notes",
            "source_locale": "en-US",
            "target_locales": ["fr-FR"],
            "naming_pattern": "{src} ({loc})",
        },
        {"api_key": "test-only"},
        actor="admin",
    )
    original = providers._mock_translate
    set_pieces(
        "app.services.providers",
        "_mock_translate",
        lambda payload: "<img src=x onerror=alert(1)> [Guide](javascript:alert(1))",
    )
    try:
        ok, msg, _ = store.dynamic_translate(
            conn.id, base_id="appOutput", table="Content", transport=httpx.MockTransport(handler)
        )
    finally:
        set_pieces("app.services.providers", "_mock_translate", original)
    assert ok and writes, msg
    out = writes[0]["fields"]["Notes (fr-FR)"]
    assert "<img" not in out and "[Guide]\\(" in out, out


_XSL_HEAD = (
    '<xsl:stylesheet version="1.0" '
    'xmlns:xsl="http://www.w3.org/1999/XSL/Transform" xmlns:l="urn:labels">'
)


def _xslt_refuses(src, text, target):
    from html import escape

    from app.filters.bilingua_adapter import _guard_xslt

    f = get_filter("xslt")
    raw = src.encode()
    u = next(u for u in f.parse(raw).units if text in u.text)
    assert _refused(lambda: f.build(raw, {str(u.p_index): u.text.replace(text, target)}))
    after = src.replace(text, escape(target)).encode()
    assert _refused(lambda: _guard_xslt(raw, after))


def test_1562_doe_self_data():
    for data, path in (
        ("<l:strings><l:s>Welcome</l:s></l:strings>", "l:strings/l:s"),
        ('<xsl:template name="label"><p>Welcome</p></xsl:template>', "xsl:template/p"),
    ):
        src = (
            _XSL_HEAD
            + data
            + '<xsl:template match="/"><p><xsl:value-of select="document(\'\')/*/'
            + path
        )
        src += '" disable-output-escaping="yes"/></p></xsl:template></xsl:stylesheet>'
        _xslt_refuses(src, "Welcome", "<img src=x onerror=alert(1)>Bonjour")


def test_1563_indirect_code():
    for data, use in (
        ('<xsl:template name="msg">Welcome</xsl:template>', '<xsl:call-template name="msg"/>'),
        ('<xsl:variable name="msg"><p>Welcome</p></xsl:variable>', '<xsl:value-of select="$msg"/>'),
    ):
        src = _XSL_HEAD + data + '<xsl:template match="/"><script>alert(\'' + use
        src += "');</script><p>Ordinary prose</p></xsl:template></xsl:stylesheet>"
        _xslt_refuses(src, "Welcome", "Saved');alert(1);('")
        f = get_filter("xslt")
        u = next(u for u in f.parse(src.encode()).units if u.text == "Ordinary prose")
        assert b"Bonjour" in f.build(src.encode(), {str(u.p_index): "Bonjour"})


def test_1629_csv_alternate_delimiter():
    import csv
    import io

    from app.filters.csv_filter import _rewrite
    from app.output_safety import csv_safe_cell

    for delim in (";", "|", "\t", ","):
        value = "Hallo" + delim + "=1+1" + delim + "x"
        safe = csv_safe_cell(value)
        assert delim + "'=1+1" in safe, safe
        assert csv_safe_cell(safe) == safe
        actual_delim = "," if delim != "," else ";"
        out = _rewrite("id" + actual_delim + "Hello\n", ["id", "Hello"], actual_delim, {1: value})
        cells = next(csv.reader(io.StringIO(out), delimiter=delim))
        assert not any(cell.lstrip().startswith("=") for cell in cells), cells
    # the guard is undone exactly on import (glossary CSV round trip), literal apostrophes too
    from app.output_safety import csv_original_cell

    for value in ("a, -b", "a, '-b", "a, ''=b; @c", "=x;=y", "'=x", "\t=x", "a, 'b", "plain"):
        assert csv_original_cell(str(csv_safe_cell(value))) == value, value


def main():
    ran, failures = set(), []
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            ran.add(name)
            try:
                fn()
                print("PASS", name)
            except Exception:
                failures.append(name)
                traceback.print_exc()
    assert ran == {
        name for name, fn in globals().items() if name.startswith("test_") and callable(fn)
    }
    assert not failures, failures
    print("SEC LOCOS6 OUTPUT OK")


if __name__ == "__main__":
    main()
