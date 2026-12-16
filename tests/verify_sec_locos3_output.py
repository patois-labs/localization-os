"""Security run 3, output group: unsafe output in exports, write-backs and banners, offline
only.

#1033 #1034 and the rest of the run-3 output group. Each test fails on
the code before its fix and passes after.
"""

import os
import sys
import time
import traceback

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos3_output_")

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


# --------------------------------------------------------------------------- #1033 #1034 adoc

_ADOC_SRC = b"= Guide\n\nRead the guide link:{base}/start[here].\n"


def _adoc_out(target: str) -> str:
    f = get_filter("adoc")
    return f.build_localized(_ADOC_SRC, {"1": target}, "de-DE").decode()


def test_1033_adoc_attribute_reference_targets_inert():
    from app.filters import asciidoc_filter as ad
    from app.filters import bilingua_adapter as ba

    for bad, live in (
        ("Voir link:javascript{amp}#58;alert(1)[le guide] maintenant", "link:javascript"),
        ("image:x.png[Logo,link=javascript{amp}#58;alert(1)]", "link=javascript"),
        ("xref:java{empty}script{amp}#58;x[y] icon:{x}[z]", "xref:java"),
        ("{set:x:javascript&#58;a} link:{x}[y]", "link:{x}"),
    ):
        out = _adoc_out(bad)
        assert live not in out, (live, out)
        assert live not in ad.inert_live_target(bad), bad
        guard = ba._BUILD_GUARDS["adoc"]
        assert _refused(lambda b=bad, g=guard: g(_ADOC_SRC, _ADOC_SRC + b.encode() + b"\n")), bad
    assert "{set:" not in _adoc_out("{set:x:javascript&#58;a} ok")
    # the source's own attribute-built link, kept in the translation, stays a link
    src_unit = get_filter("adoc").parse(_ADOC_SRC).units[1].text
    out = _adoc_out(src_unit.replace("Read the guide", "Lies die Anleitung"))
    assert "Lies die Anleitung link:{base}/start[here]." in out, out
    keep = "Lies die Anleitung link:{base}/start[hier]."
    assert ad.inert_live_target(keep, "Read link:{base}/start[here].") == keep
    assert ad.inert_live_target(keep) != keep
    # plain paths and web links are untouched
    ok = "Voir link:guide.html[x], link:https://example.com[y] et image:a.png[link=https://z]."
    assert ok in _adoc_out(ok)


def test_1034_adoc_long_targets_and_passthroughs_inert():
    from app.filters import asciidoc_filter as ad
    from app.filters import bilingua_adapter as ba

    guard = ba._BUILD_GUARDS["adoc"]
    for pad in (499, 501, 5000):
        a = "a" * pad
        link = f"Lies link:javascript:alert(1)//{a}[die Anleitung]."
        raw = f"Lies +++<img src=x onerror=alert(1)><!--{a}-->+++ hier."
        attr = f"image:x.png[link=javascript:alert(1)//{a}]"
        out = _adoc_out(link)
        assert "link:javascript" not in out and "link&#58;javascript" in out, pad
        out = _adoc_out(raw)
        assert "+++<img" not in out and "&#43;&#43;&#43;<img" in out, pad
        assert "link=javascript" not in _adoc_out(attr), pad
        for bad in (link, raw):
            assert _refused(lambda b=bad: ad.check_live("x\n", "x\n" + b + "\n")), pad
            assert _refused(lambda b=bad, g=guard: g(_ADOC_SRC, _ADOC_SRC + b.encode() + b"\n")), (
                pad
            )
        assert _refused(lambda a=a: ad.check_live("x\n", f"x pass:[{a}<script>]\n"))
    # no window, and still linear (#927): one long run of heads stays fast
    for s in ("link:" * 20000 + "[x]", "link=javascript:" * 20000, "+++a" * 20000):
        t0 = time.perf_counter()
        ad.inert_live(s, s)
        ad._live_parts(s)
        assert time.perf_counter() - t0 < 3, s[:20]


# --------------------------------------------------------------------------- #1038-#1040 md


_MD_SRC = b'# Guide\n\nSee <a href="https://example.com" title="Docs">the docs</a> today.\n'


def _md_out(target: str, fmt: str = "md") -> str:
    f = get_filter(fmt)
    units = f.parse(_MD_SRC).units
    k = next(u.p_index for u in units if "today" in u.text)
    return f.build(_MD_SRC, {str(k): target}).decode()


def test_1038_md_escaped_backslash_does_not_escape_markup():
    from app.filters import bilingua_adapter as ba
    from app.filters import md_safety

    b = "\\"
    for n in (2, 4):
        tag = f"Klicken {b * n}<img src=x onerror=alert(1)> hier."
        out = _md_out(tag)
        assert f"{b * (n + 1)}<img" in out, (n, out)
        link = f"[Klicken{b * n}](javascript:alert(1))"
        assert f"{b * n}]{b}(javascript" in _md_out(link), (n, _md_out(link))
        guard = ba._BUILD_GUARDS["md"]
        for bad in (tag, link):
            assert _refused(lambda x=bad, g=guard: g(_MD_SRC, _MD_SRC + x.encode() + b"\n")), bad
    # one or three backslashes: already escaped, left as written
    for n in (1, 3):
        t = f"Klicken {b * n}<img src=x> hier."
        assert md_safety.inert_added("Click.", t) == t, n


def test_1039_md_reference_definition_and_split_destination():
    from app.filters import bilingua_adapter as ba
    from app.filters import md_safety

    for bad in (
        "Bienvenue.\n[g]: javascript:alert(document.domain)\nLisez le [guide][g].",
        "Bienvenue.\n[g]:\n  javascript:alert(1)\nLisez le [guide][g].",
        "Bienvenue. Lisez le [guide](\njavascript:alert(1)).",
        "Bienvenue. Lisez le [guide](  \r\n  javascript:alert(1)).",
    ):
        out = md_safety.inert_field("Welcome.", bad, True)
        assert out != bad and ("\\[g]:" in out or "]\\(" in out), (bad, out)
    guard = ba._BUILD_GUARDS["md"]
    for bad in (b"x\n[x]:\njavascript:a\n", b"x [y](\njavascript:a)\n"):
        assert _refused(lambda x=bad, g=guard: g(_MD_SRC, _MD_SRC + b"\n" + x)), bad
        assert _refused(lambda x=bad: ba._BUILD_GUARDS["mdx"](_MD_SRC, _MD_SRC + b"\n" + x))
    # a safe multi-line field and an unchanged source definition pass
    ok = "Hallo.\n[g]: https://example.com\nLies den [Leitfaden][g]."
    assert md_safety.inert_field("Hello.", ok, True) == ok
    md_safety.check_build("a\n\n[x]: javascript:a\n", "b\n\n[x]: javascript:a\n")


def test_1040_md_quoted_gt_and_long_tags_compared_whole():
    from app.filters import bilingua_adapter as ba
    from app.filters import md_safety

    bad = (
        'Voir <a href="https://example.com" title=">" onmouseover="alert(document.domain)" '
        'x="">the docs</a> today.'
    )
    out = _md_out(bad)
    assert '\\<a href="https://example.com" title=">" onmouseover' in out, out
    assert _refused(lambda: ba._BUILD_GUARDS["md"](_MD_SRC, _MD_SRC + bad.encode() + b"\n"))
    ok = 'Voir <a href="https://example.com" title="Doku">die Doku</a> heute.'
    assert ok in _md_out(ok), _md_out(ok)
    long_src = '<img src="data:image/png;base64,' + "A" * 1200 + '">'
    added = long_src[:-1] + ' onerror="alert(1)">'
    assert md_safety.inert_added(long_src, added).startswith("\\<img")
    assert md_safety.inert_added(long_src, long_src) == long_src
    assert _refused(lambda: md_safety.check_build(long_src + "\n", added + "\n"))
    # attribute text that is not whole name=value pairs is never matched by signature
    assert md_safety._tag_key('<a href="x" title=">')[1]
    # still linear: quoted values full of tags, unclosed quotes, long backslash runs
    for s in ('<a x="<b>' * 20000, '<a title="' * 20000, "\\" * 40000 + "<x", "<a\n" * 20000):
        t0 = time.perf_counter()
        md_safety.inert_added("", s)
        assert time.perf_counter() - t0 < 3, s[:20]


# --------------------------------------------------------------------------- #1048 mcp_cms


def test_1048_mcp_cms_write_payload_markup_inert():
    from app.services.connectors import flow, mcp_cms

    body = [mcp_cms._Unit("Read <b>this</b> guide.", "body"), mcp_cms._Unit("Plain.", "summary")]
    prep = flow.ArticlePrep(
        aid="a1",
        chash="h",
        title_text="Welcome",
        body_units=body,
        extra_skeleton={},
        doc_title="t",
        extra={"title_field": "title", "body_names": ["body", "summary"]},
    )
    out = mcp_cms._build_payload(
        prep,
        "fr-FR",
        "Bienvenue <img src=x onerror=alert(1)>",
        {
            "body": "Lisez <b>ce</b> guide <script>alert(2)</script>.",
            "summary": "Simple [x](javascript:alert(3)).",
        },
    )
    assert "<img" not in out["title"] and "onerror" in out["title"], out
    assert "<script>" not in out["body"] and "&lt;script&gt;" in out["body"], out
    assert "](javascript" not in out["summary"], out
    ok = mcp_cms._build_payload(prep, "fr-FR", "Bienvenue", {"body": "Lisez <b>ce</b> guide."})
    assert ok == {"title": "Bienvenue", "body": "Lisez <b>ce</b> guide."}, ok


# --------------------------------------------------------------------------- web banners

_PHISH = "Security notice your token leaked rotate it at support-locos.example"


def _client():
    from fastapi.testclient import TestClient

    from app.main import app
    from tests._csrf import csrf_for

    c = TestClient(app)
    c.get("/")
    csrf_for(c)
    return c


def _project(name: str, **kw) -> int:
    from sqlmodel import Session

    from app.db import engine
    from app.services import content

    with Session(engine) as s:
        cust = content.customer_create(s, f"{name} customer")
        return content.project_create(s, name, customer_id=str(cust.id), **kw).id


def test_1153_termbase_report_query_text_not_shown():
    from urllib.parse import quote

    c = _client()
    pid = _project("locos3 tbx report")
    page = c.get(f"/projects/{pid}?gl_dialect={quote(_PHISH)}&gl_why={quote(_PHISH)}").text
    assert "support-locos.example" not in page, "unrecorded gl_dialect/gl_why was shown"
    from app.services import oidc

    assert oidc.is_message_param("gl_dialect") and oidc.is_message_param("gl_why")


def test_1172_referer_messages_dropped_on_connector_posts():
    from urllib.parse import quote

    c = _client()
    ref = f"http://testserver/connectors/manage?err={quote(_PHISH)}&tab=all"
    r = c.post(
        "/connectors/manage/strapi",
        data={"enabled": "1"},
        headers={"referer": ref},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.status_code
    loc = r.headers["location"]
    assert "err=" not in loc and loc == "/connectors/manage?tab=all", loc
    assert "support-locos.example" not in c.get(loc).text
    ref = f"http://testserver/connectors/strapi?err={quote(_PHISH)}"
    r = c.post("/connectors/token/regenerate", headers={"referer": ref}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/connectors/strapi", r.headers
    # the page guard never recorded the text: a direct visit does not show it
    assert "support-locos.example" not in c.get("/connectors/manage?err=" + quote(_PHISH)).text


def test_1174_key_empties_locale_validated_and_encoded():
    from app.models import ProjectType
    from app.services import settings

    settings.set_many({"key_projects_enabled": "1"})
    c = _client()
    pid = _project(
        "locos3 keys",
        source_locale="en-US",
        target_locales="de-DE",
        project_type=ProjectType.KEY_BASED,
    )
    from sqlmodel import Session

    from app.db import engine
    from app.models import Project
    from app.services import keys as keys_svc

    with Session(engine) as s:
        keys_svc.create_key(s, s.get(Project, pid), "k_novalue", base_value="Home")
    r = c.get(f"/projects/{pid}/keys/empties", params={"locale": "xx&locale=de-DE"})
    assert r.status_code == 404, r.status_code
    r = c.get(f"/projects/{pid}/keys/empties", params={"locale": "de-DE - " + _PHISH})
    assert r.status_code == 404 and "support-locos.example" not in r.text, r.status_code
    r = c.get(f"/projects/{pid}/keys/empties", params={"locale": "de_DE"})
    assert r.status_code == 200, r.status_code
    assert f"/projects/{pid}/keys/deliver-approve?locale=de-DE" in r.text
    # the document panel: a locale the document does not carry is refused
    dpid = _project("locos3 doc empties", source_locale="en-US", target_locales="de-DE")
    up = c.post(
        f"/projects/{dpid}/documents",
        data={"mode": "segmented"},
        files={"file": ("a.txt", b"Hello world.", "text/plain")},
        follow_redirects=False,
    )
    assert up.status_code == 303, up.status_code
    doc = _project_doc(dpid)
    r = c.get(f"/documents/{doc}/empties", params={"locale": "xx&locale=de-DE"})
    assert r.status_code == 404, r.status_code
    assert c.get(f"/documents/{doc}/empties", params={"locale": "de-DE"}).status_code == 200


def _project_doc(pid):
    from sqlmodel import Session, select

    from app.db import engine
    from app.models import Document

    with Session(engine) as s:
        return s.exec(select(Document.id).where(Document.project_id == pid)).first()


def test_1178_sdl_return_package_refusal_not_attested():
    from unittest.mock import patch

    from app.services import delivery

    c = _client()
    pid = _project("locos3 sdl")
    for msg, code in (
        (
            "this project holds documents from more than one Trados package; name one: " + _PHISH,
            "sdl_return_pick_package",
        ),
        (
            "nothing to return: every document of this package is held or quarantined ("
            + _PHISH
            + ": held)",
            "sdl_return_nothing",
        ),
        ("some other refusal " + _PHISH, "export"),
    ):
        with patch.object(delivery, "export_sdl_return_package", side_effect=ValueError(msg)):
            r = c.get(f"/projects/{pid}/export?sdl_return_package=1", follow_redirects=False)
        assert r.status_code == 303, r.status_code
        loc = r.headers["location"]
        assert loc.startswith(f"/projects/{pid}?err={code}"), loc
        assert "support-locos.example" not in c.get(loc).text
    own = "that Trados package is not in this project"
    with patch.object(delivery, "export_sdl_return_package", side_effect=ValueError(own)):
        r = c.get(f"/projects/{pid}/export?sdl_return_package=1", follow_redirects=False)
    assert own in c.get(r.headers["location"]).text


def test_1180_manual_vendor_return_error_is_the_products_text():
    import json

    from sqlmodel import Session

    from app.db import engine
    from app.models import Vendor, VendorDispatch, VendorDispatchStatus
    from app.services import settings

    settings.set_many({"vendors_enabled": "1"})
    with Session(engine) as s:
        s.connection().exec_driver_sql("PRAGMA foreign_keys=OFF")  # no run/document fixture
        v = Vendor(name="locos3 manual vendor")
        s.add(v)
        s.flush()
        leg = VendorDispatch(
            vendor_id=v.id,
            workflow_run_id=999101,
            document_id=999101,
            target_locale="fr-FR",
            status=VendorDispatchStatus.DISPATCHED,
            claim_token="locos3-manual",
        )
        s.add(leg)
        s.commit()
        vid, did = v.id, leg.id
    c = _client()
    payload = json.dumps({"claim_token": "locos3-manual", "target_locale": _PHISH, "segments": []})
    r = c.post(
        f"/vendors/{vid}/dispatches/{did}/return",
        data={"payload": payload},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.status_code
    loc = r.headers["location"]
    assert "err=" in loc and "support" not in loc, loc
    page = c.get(loc).text
    assert "support-locos.example" not in page and "the return is DROPPED" in page
    # the refusals that quote vendor values keep their reason without the values
    from app.web.vendors import vendor_free_message

    for msg in (
        f"return target_locale {_PHISH!r} does not match the locale of dispatch 4, 'fr-FR'; "
        "the WHOLE return is refused.",
        f"segments[0] names id {_PHISH!r}, which dispatch 4 never sent; the WHOLE return",
        f"actual_cost_usd must be a number (got {[_PHISH]!r}).",
        f"return payload is not valid JSON: {_PHISH}",
        f"dispatch 4: returned id(s) {_PHISH}, x no longer resolve to a segment",
        "segments[0] names id " + repr(_PHISH + chr(39) + chr(34)) + ", which d 4 never sent",
    ):
        shown = vendor_free_message(msg)
        assert "support-locos" not in shown, (msg, shown)
    assert "never sent" in vendor_free_message("segments[1] names id 'x', which d 4 never sent")


# --------------------------------------------------------------------------- #1089 rst


def test_1089_rst_translator_script_uri_not_live():
    from app.filters import bilingua_adapter as ba

    f = get_filter("rst")
    src = b"Guide\n=====\n\nRead the guide here.\n"
    units = f.parse(src).units
    k = next(u.p_index for u in units if "here" in u.text)
    for bad in (
        "Lies javascript:alert(document.domain)//x hier.",
        "Lies JaVaScript:alert(1)//x und data:text/html,x hier.",
    ):
        out = f.build(src, {str(k): bad}).decode()
        assert "script:alert" not in out.replace("script\\:alert", ""), out
        assert "data:text" not in out, out
    ok = "Lies https://example.com/a und mailto:x@example.com hier: fertig."
    assert ok in f.build(src, {str(k): ok}).decode()
    guard = ba._BUILD_GUARDS["rst"]
    assert _refused(lambda: guard(src, src + b"\nSee javascript:alert(1)//x\n"))
    both = src + b"\nCode: javascript:void(0)//x\n"
    guard(both, both.replace(b"Code", b"Kode"))  # the source's own: fine


# --------------------------------------------------------------------------- #1090-#1092 xslt

_XSL = 'xmlns:xsl="http://www.w3.org/1999/XSL/Transform"'


def _xslt_units(src: bytes) -> list[str]:
    return [u.text for u in get_filter("xslt").parse(src).units]


def test_1091_xslt_doe_charref_and_entity_element_name_not_offered():
    for doe in ("&#121;es", "&#x79;es", "y&#101;s"):
        src = (
            f'<xsl:stylesheet version="1.0" {_XSL}><xsl:template match="/"><p>'
            f'<xsl:text disable-output-escaping="{doe}">Raw welcome</xsl:text> Hello there'
            "</p></xsl:template></xsl:stylesheet>"
        ).encode()
        units = _xslt_units(src)
        assert not any("Raw welcome" in u for u in units), (doe, units)
    src = (
        '<!DOCTYPE xsl:stylesheet [<!ENTITY s "script">]>'
        f'<xsl:stylesheet version="1.0" {_XSL}><xsl:template match="/"><div>'
        '<xsl:element name="&s;">var greeting = 1;</xsl:element><p>Hello there</p>'
        "</div></xsl:template></xsl:stylesheet>"
    ).encode()
    units = _xslt_units(src)
    assert "Hello there" in units and not any("greeting" in u for u in units), units
    # a plain d-o-e="no" text is still offered
    src = (
        f'<xsl:stylesheet version="1.0" {_XSL}><xsl:template match="/"><p>'
        '<xsl:text disable-output-escaping="&#110;o">Shown text</xsl:text></p>'
        "</xsl:template></xsl:stylesheet>"
    ).encode()
    assert any("Shown text" in u for u in _xslt_units(src))


def _xslt_build(src: bytes, find: str, target: str) -> bytes:
    f = get_filter("xslt")
    units = f.parse(src).units
    k = next(u.p_index for u in units if find in u.text)
    return f.build(src, {str(k): target})


def test_1090_xslt_character_map_chars_refused():
    from app.filters import bilingua_adapter as ba

    src = (
        f'<xsl:stylesheet version="2.0" {_XSL}>'
        '<xsl:output method="html" use-character-maps="m"/>'
        '<xsl:character-map name="m"><xsl:output-character character="«" string="&lt;"/>'
        '<xsl:output-character character="»" string="&gt;"/></xsl:character-map>'
        '<xsl:template match="/"><p>Welcome to the shop</p><p>«%@ page x %»</p>'
        "</xsl:template></xsl:stylesheet>"
    ).encode()
    bad = "Bienvenue «script»alert(document.cookie)«/script»"
    assert _refused(lambda: _xslt_build(src, "Welcome", bad))
    assert _refused(lambda: _xslt_build(src, "page", "«%@ page y %»"))
    out = _xslt_build(src, "Welcome", "Bienvenue dans la boutique")
    assert "Bienvenue dans la boutique" in out.decode()
    guard = ba._BUILD_GUARDS["xslt"]
    evil = src.replace(b"Welcome to the shop", bad.encode())
    assert _refused(lambda: guard(src, evil))
    guard(src, out)


def test_1092_xslt_text_method_markup_refused():
    from app.filters import bilingua_adapter as ba

    src = (
        f'<xsl:stylesheet version="1.0" {_XSL}><xsl:output method="text"/>'
        '<xsl:template match="/"><xsl:text>Order received for you</xsl:text>'
        "</xsl:template></xsl:stylesheet>"
    ).encode()
    for bad in ("Commande <img src=x onerror=alert(1)>", 'Commande"; alert(1); "'):
        assert _refused(lambda b=bad: _xslt_build(src, "Order", b)), bad
        evil = src.replace(b"Order received for you", bad.replace("<", "&lt;").encode())
        assert _refused(lambda e=evil: ba._BUILD_GUARDS["xslt"](src, e)), bad
    out = _xslt_build(src, "Order", "Commande recue pour vous")
    assert b"Commande recue pour vous" in out
    # an HTML-method stylesheet is unaffected
    html = src.replace(b'method="text"', b'method="html"')
    assert b"&lt;b&gt;" in _xslt_build(html, "Order", "Commande <b>x</b>")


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
    print("SEC LOCOS3 OUTPUT OK")
