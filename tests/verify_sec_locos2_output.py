"""Security run 2, output group: unsafe output in exports, write-backs, banners, terminals and
scripts, offline only.

#863 #876 #881 and the output-group lows. Each test fails on the code
before its fix and passes after.
"""

import os
import sys
import traceback

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos2_output_")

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


# --------------------------------------------------------------------------- #863 AsciiDoc


def test_863_adoc_translator_passthroughs_written_inert():
    f = get_filter("adoc")
    src = b"= Guide\n\nWelcome to the guide.\n\nSecond paragraph here.\n"
    res = f.parse(src)
    assert res.units[1].text == "Welcome to the guide.", res.units[1].text
    bad = (
        "Bienvenue +++<img src=x onerror=alert(1)>+++ pass:[<script>alert(1)</script>] "
        "pass:q[<b>x</b>] link:javascript:alert(1)[docs] image:a.png[link=javascript:alert(2)] "
        "xref:JaVaScript&#58;x[y]"
    )
    out = f.build_localized(src, {"1": bad}, "fr-FR").decode()
    assert "+++<img" not in out and "<img src=x onerror" in out, out  # same text, inert
    for live in ("pass:[", "pass:q[", "link:javascript", "link=javascript", "xref:JaVa"):
        assert live not in out, (live, out)
    assert "&#43;&#43;&#43;<img" in out and "pass&#58;[" in out and "link&#58;javascript" in out
    # what a translation may keep: ordinary links, a lone C++, plain paths
    ok = "Voir link:https://example.com[le site], C++ et link:guide.html[le guide]."
    out = f.build_localized(src, {"1": ok}, "fr-FR").decode()
    assert ok in out, out


def test_863_adoc_source_passthrough_kept():
    f = get_filter("adoc")
    src = b"Press +++<kbd>Ctrl</kbd>+++ and pass:[<b>go</b>] then link:run.html[run].\n"
    res = f.parse(src)
    unit = res.units[0].text
    assert "⟦" in unit, unit  # the source's passthroughs are codes
    tr = unit.replace("Press", "Appuyez").replace("then", "puis")
    out = f.build_localized(src, {"0": tr}, "fr-FR").decode()
    assert "+++<kbd>Ctrl</kbd>+++" in out and "pass:[<b>go</b>]" in out, out
    assert "link:run.html[" in out, out
    # a second passthrough added next to the source's own is still made inert
    out = f.build_localized(src, {"0": tr + " +++<script>x</script>+++"}, "fr-FR").decode()
    assert out.count("+++") == 2, out


def test_863_adoc_export_check_and_bilingua_hooks():
    from app.filters import asciidoc_filter as ad
    from app.filters import bilingua_adapter as ba

    before = "Hello pass:[<b>x</b>] there.\n"
    ad.check_live(before, before.replace("Hello", "Bonjour"))  # source-present: fine
    assert _refused(lambda: ad.check_live(before, before + "+++<script>+++\n"))
    assert _refused(lambda: ad.check_live(before, before + "link:javascript:x[y]\n"))
    guard = ba._BUILD_GUARDS["adoc"]
    assert _refused(lambda: guard(before.encode(), (before + "pass:[<i>]\n").encode()))
    guard(before.encode(), before.replace("there", "la").encode())
    # what the adapter hands the Bilingua writer: the text between codes made inert
    t = "⟦1⟧ +++<x>+++ ⟦/1⟧ link:javascript:a[b]"
    got = ad.inert_live_target(t)
    assert got.startswith("⟦1⟧ &#43;&#43;&#43;<x>") and "⟦/1⟧" in got, got
    assert "link&#58;javascript" in got, got


# --------------------------------------------------------------------------- #930 #931 md / mdx


def test_930_markdown_added_html_and_script_links_inert():
    f = get_filter("md")
    src = (
        b'# Guide\n\nPress <kbd>Ctrl</kbd> and see <abbr title="x">HTML</abbr> '
        b"[the docs](https://example.com/docs) or [here](guide.md).\n"
    )
    units = f.parse(src).units
    k = next(u.p_index for u in units if "Press" in u.text)
    core = units[k].text
    bad = (
        'Bienvenue <img src=x onerror="alert(document.domain)"> [doc](javascript:alert(1)) '
        "<javascript:alert(2)> ![i](JaVa&#9;script:alert(3)) <div onmouseover=alert(4)"
    )
    out = f.build(src, {str(k): bad}).decode()
    for live in ("<img", "](javascript", "<javascript", "](JaVa", " <div"):
        assert live not in out.replace("\\<", "").replace("]\\(", ""), (live, out)
    assert "\\<img" in out and "]\\(javascript" in out, out
    # the source's own markup, a translated attribute value, safe links: kept as written
    good = core.replace("Press", "Appuyez").replace('title="x"', 'title="y"')
    good += " `<b>code</b>` x<y"
    out = f.build(src, {str(k): good}).decode()
    assert "<kbd>Ctrl</kbd>" in out and '<abbr title="y">HTML</abbr>' in out, out
    assert "[the docs](https://example.com/docs)" in out and "[here](guide.md)" in out, out
    assert "`<b>code</b>`" in out, out
    # the Bilingua writer's export check and target hook
    from app.filters import bilingua_adapter as ba
    from app.filters import md_safety

    guard = ba._BUILD_GUARDS["md"]
    assert _refused(lambda: guard(src, src + b"\n<script>x</script>\n"))
    assert _refused(lambda: guard(src, src + b"\n[a](javascript:x)\n"))
    guard(src, src.replace(b"Press", b"Appuyez").replace(b'title="x"', b'title="z"'))
    assert md_safety.inert_added("Hello", "Hallo <svg onload=x>") == "Hallo \\<svg onload=x>"


def test_931_mdx_script_link_destinations_inert():
    f = get_filter("mdx")
    src = b"# Guide\n\nSee [the guide](/docs/guide) and [site](https://example.com).\n"
    units = f.parse(src).units
    k = next(u.p_index for u in units if "See" in u.text)
    core = units[k].text
    bad = core.replace("/docs/guide", "javascript:alert(document.domain)")
    bad += " ![x](javascript:alert(2))"
    out = f.build(src, {str(k): bad}).decode()
    assert "](javascript" not in out and "]\\(javascript" in out, out
    out = f.build(src, {str(k): core.replace("See", "Voir")}).decode()
    assert "[the guide](/docs/guide)" in out and "[site](https://example.com)" in out, out
    from app.filters import bilingua_adapter as ba

    assert _refused(lambda: ba._BUILD_GUARDS["mdx"](src, src + b"\n[a](javascript:x)\n"))


def test_930_md_safety_scans_are_linear():
    import time

    from app.filters import md_safety

    for hostile in ("`" * 20000 + "a" + "``" * 10000, "](" * 20000, "<a" * 20000, "[" * 20000):
        t = time.perf_counter()
        md_safety.inert_added("x", hostile)
        _refused(lambda h=hostile: md_safety.check_build("x", h))  # refusing is fine, fast
        assert time.perf_counter() - t < 2.0, hostile[:10]


# ------------------------------------------------------------------- #938 whole-value fields


def test_938_whole_value_connector_fields_escape_added_markup():
    from types import SimpleNamespace

    from app.services.connectors import akeneo_part1, contentful_part1
    from app.services.connectors import strapi_field_classification_heu as strapi

    class _Conn:
        def __init__(self):
            self.sel = SimpleNamespace(record_held_back=lambda *a: None)

        def _record_incomplete(self, *a):
            pass

    bad = '<p>Kaufen <img src=x onerror="alert(document.domain)"></p>'
    good = "<p>Kaufen <b>jetzt</b></p>"
    srcs = {"desc": "<p>Buy <b>now</b></p>", "plain": "Size < 10"}
    units = [SimpleNamespace(p_index=k, text=v) for k, v in srcs.items()]

    def prep(**extra):
        return SimpleNamespace(aid="a1", title_text="Title", body_units=units, extra=extra)

    mapping = {"desc": bad, "plain": "Taille < 10"}
    a = akeneo_part1._akeneo_build_payload(
        prep(body_attrs=["desc", "plain"], connector=_Conn()), "de", None, mapping
    )
    s = strapi._strapi_build_payload(
        prep(title_field="title", title_text="Title", body_names=["desc", "plain"]),
        "de",
        "Titel <script>x</script>",
        mapping,
    )
    c = contentful_part1._ctf_build_payload(
        prep(title_field="title", body_names=["desc", "plain"], connector=_Conn()),
        "de",
        "Titel <svg onload=x>",
        mapping,
    )
    for out in (a, s, c):
        dump = repr(out)
        assert "<img" not in dump and "<script" not in dump and "<svg" not in dump, out
        assert "&lt;img" in dump, out
        assert "Taille < 10" in dump, out  # no tag: written as it is
    # the source's own markup stays markup
    ok = {"desc": good}
    a = akeneo_part1._akeneo_build_payload(
        prep(body_attrs=["desc"], connector=_Conn()), "de", None, ok
    )
    assert a["desc"] == good, a
    c = contentful_part1._ctf_build_payload(
        prep(title_field=None, body_names=["desc"], connector=_Conn()), "de", None, ok
    )
    assert c["desc"] == good, c


def test_938_markdown_fields_escape_added_script_links():
    from types import SimpleNamespace

    from app.services.connectors import contentful_part1
    from app.services.connectors import strapi_field_classification_heu as strapi

    srcs = {"body": "See [the guide](https://example.com/guide).", "label": "Plain"}
    units = [SimpleNamespace(p_index=k, text=v) for k, v in srcs.items()]
    bad = "Voir [le guide](javascript:alert(1)) ![x](data:text/html,x)"
    keep = "Voir [le guide](https://example.com/guide) [docs](mailto:a@b.c)"
    plain = "[x](javascript:y)"  # a plain (non-markdown) field is not rendered as markdown

    # the prepare hooks record which fields are markdown
    art = {"_ct": "articles", "id": "e1", "fields": {}}
    s_conn = SimpleNamespace(
        extract=lambda a: ("title", "Title", units, "h", ["body", "label"]),
        _aid=lambda a: "e1",
        _i18n_schema=lambda ct: {"type_localized": True, "fields": {}, "markdown": ["body"]},
    )
    sp = strapi._strapi_prepare(SimpleNamespace(connector=s_conn), art)
    assert sp.extra["md_fields"] == ["body"], sp.extra
    c_conn = SimpleNamespace(
        extract=lambda a: ("title", "Title", units, "h", ["body", "label"]),
        _schema=lambda ct: {"fields": {"body": {"type": "Text"}, "label": {"type": "Symbol"}}},
        _chash_by_aid={},
        _rich_by_aid={},
    )
    cp = contentful_part1._ctf_prepare(SimpleNamespace(connector=c_conn), art)
    assert cp.extra["md_fields"] == ["body"], cp.extra
    cp.extra["connector"] = SimpleNamespace(_record_incomplete=lambda *a: None)

    for build, prep in (
        (strapi._strapi_build_payload, sp),
        (contentful_part1._ctf_build_payload, cp),
    ):
        out = build(prep, "fr", None, {"body": bad, "label": plain})
        assert out["body"] == bad.replace("](", "]\\("), out
        assert out["label"] == plain, out  # the plain field is left as written
        out = build(prep, "fr", None, {"body": keep})
        assert keep in repr(out), out
    # Strapi with an unreadable schema treats every field as markdown (fail closed)
    sp.extra["md_fields"] = None
    out = strapi._strapi_build_payload(sp, "fr", None, {"label": plain})
    assert "](javascript" not in repr(out), out


# --------------------------------------------------------------------------- MCP UNC (#1030)


def test_1030_mcp_file_guard_refuses_unc_before_any_filesystem_call():
    import pathlib
    import tempfile
    from unittest import mock

    sys.path.insert(0, os.path.join(_ROOT, "integrations", "mcp-server"))
    try:
        import loc_file_guard as g
    finally:
        sys.path.pop(0)
    touched = []

    def spy(name):
        real = getattr(pathlib.Path, name)

        def f(self, *a, **k):
            touched.append((name, str(self)))
            return real(self, *a, **k)

        return f

    root = pathlib.Path(tempfile.mkdtemp())
    names = ("is_file", "resolve", "stat", "exists", "is_dir")
    for bad in (
        r"\\attacker.example\share\report.docx",
        "//attacker.example/share/report.docx",
        r"\\?\UNC\attacker.example\share\report.docx",
        r"\\.\pipe\x.docx",
    ):
        touched.clear()
        with mock.patch.multiple(pathlib.Path, **{n: spy(n) for n in names}):
            try:
                g.check(bad, what="document", roots=[root], exts={"docx"})
            except g.FileRefused as exc:
                assert "network" in str(exc), exc
            else:
                raise AssertionError(f"not refused: {bad}")
        assert not touched, (bad, touched)
    # a share the user listed as an input folder is still allowed past the lexical check
    share = pathlib.PureWindowsPath(r"\\nas\docs")
    assert g._under_network_root(r"\\nas\docs\a\b.docx", [share])
    assert not g._under_network_root(r"\\nas\other\b.docx", [share])
    # a local file in an allowed folder still reads
    f = root / "a.docx"
    f.write_bytes(b"x")
    assert g.read(str(f), what="document", roots=[root.resolve()], exts={"docx"}) == b"x"


# --------------------------------------------------------------------------- JSP (#929)


def test_929_jsp_split_el_expression_refused():
    f = get_filter("jsp")
    src = b"<p>Hello <b>world</b> and friends</p>"
    unit = f.parse(src).units[0].text
    assert unit == "Hello ⟦g1⟧world⟦/g1⟧ and friends", ascii(unit)
    split = "Hola $⟦x1⟧{applicationScope} ⟦g1⟧mundo⟦/g1⟧ y amigos"
    assert _refused(lambda: f.build(src, {"0": split}))
    # an expression typed whole is escaped, as before; a plain translation builds
    out = f.build(src, {"0": unit.replace("Hello", "Hola ${x}")})
    assert b"\\${x}" in out, out
    out = f.build(src, {"0": unit.replace("Hello", "Hola").replace("world", "mundo")})
    assert out == b"<p>Hola <b>mundo</b> and friends</p>", out


# --------------------------------------------------------------------------- #876 #881


_XSS = "Hallo <img src=x onerror=alert(document.domain)>"


def test_876_shopify_payload_escapes_added_markup():
    from types import SimpleNamespace

    from app.services.connectors.shopify_part1 import _shopify_build_payload

    extra = {
        "title_key": "title",
        "body_keys": ["body_html", "handle"],
        "src_by_key": {"title": "Shirt", "body_html": "<p>Buy <strong>now</strong></p>"},
        "connector": SimpleNamespace(_record_incomplete=lambda *a: None),
    }
    prep = SimpleNamespace(extra=extra, aid="gid://shopify/Product/1")
    out = _shopify_build_payload(
        prep, "de", "Hemd <svg onload=alert(1)>", {"body_html": f"<p>{_XSS}</p>"}
    )
    assert out["title"]["value"] == "Hemd &lt;svg onload=alert(1)&gt;", out
    assert "<img" not in out["body_html"]["value"] and "&lt;img" in out["body_html"]["value"]
    assert out["title"]["src"] == "Shirt"  # drift detection still compares the source
    # the source's own markup round-trips; plain text with a bare "<" is untouched
    good = "<p>Kauf <strong>jetzt</strong></p>"
    out = _shopify_build_payload(prep, "de", "Hemd < 10 EUR", {"body_html": good})
    assert out["body_html"]["value"] == good and out["title"]["value"] == "Hemd < 10 EUR"


def test_881_wordpress_title_escapes_added_markup():
    from types import SimpleNamespace

    from app.filters.html_filter import HtmlFilter
    from app.services.connectors.wordpress import _wp_build_payload

    body = b"<p>Hello world</p>"
    extra = {
        "masked_body_bytes": body,
        "shortcodes": {},
        "source_title": "Hello <em>world</em>",
        "source_excerpt": "",
        "source_slug": "hello",
        "post_type": "post",
        "related": [],
        "slug": "hello",
        "html": HtmlFilter(),
    }
    prep = SimpleNamespace(extra=extra, body_units=[])
    out = _wp_build_payload(prep, "de", _XSS, {})
    assert "<img" not in out["title"] and "&lt;img" in out["title"], out["title"]
    out = _wp_build_payload(prep, "de", "Hallo <em>Welt</em>", {})
    assert out["title"] == "Hallo <em>Welt</em>", out["title"]
    out = _wp_build_payload(prep, "de", "Tom & Jerry", {})
    assert out["title"] == "Tom & Jerry", out["title"]


# --------------------------------------------------------------------------- #920 terminal


def test_920_cli_output_escapes_terminal_controls():
    import contextlib
    import io

    from app.cli._common import Emitter

    name = "a\x1b[2Kb\x1b]52;c;ZWNobyBo\x07\x9b1A"
    buf, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
        em = Emitter()
        em.table([(name, "api", "yes")], headers=("name", "scopes", "active"))
        em.say(f"name: {name}\tok")
        em.warn(f"server: {name}")
    text = buf.getvalue() + err.getvalue()
    for ch in ("\x1b", "\x07", "\x9b"):
        assert ch not in text, repr(text)
    assert "a\\x1b[2Kb" in text and "\tok\n" in text, repr(text)


# --------------------------------------------------------------------------- #924 shell lines


def _pasted(line: str, flag: str) -> list[str]:
    """What a POSIX shell would take as the value(s) after ``flag`` on a pasted line, or
    AssertionError when the line holds an expansion outside single quotes."""
    import shlex

    quote = ""
    for ch in line:  # bash and PowerShell expand $ and ` everywhere but in single quotes
        if quote != "'" and ch in "$`":
            raise AssertionError(f"a pasted line would expand {ch!r}: {line}")
        if ch in "'\"" and quote in ("", ch):
            quote = "" if quote else ch
    lex = shlex.shlex(line, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    toks = list(lex)
    return toks[toks.index(flag) + 1 :]


# --------------------------------------------------------------------------- scripts


def test_qa_server_refuses_a_network_host():
    import subprocess
    import tempfile

    env = dict(os.environ, LOC_TMS_DATA_DIR=tempfile.mkdtemp(prefix="loctms_qa_refuse_"))
    for host in ("0.0.0.0", "192.0.2.10"):
        try:
            done = subprocess.run(
                [sys.executable, "scripts/qa_server.py", "--host", host, "--port", "8199"],
                capture_output=True,
                text=True,
                timeout=60,
                env=env,
                cwd=_ROOT,
            )
        except subprocess.TimeoutExpired as exc:
            raise AssertionError(f"qa_server served on --host {host}") from exc
        assert done.returncode == 2 and "refusing --host" in done.stderr, (host, done.stderr)


# --------------------------------------------------------------------------- TM confirm


def test_tm_bulk_delete_banner_counts_on_the_server():
    import re

    from fastapi.testclient import TestClient
    from sqlmodel import Session

    from app.db import engine
    from app.main import app
    from app.models import SegmentTM
    from app.services import content
    from tests._csrf import csrf_for

    with Session(engine) as s:
        cust = content.customer_create(s, "locos2 TM customer")
        proj = content.project_create(s, "locos2 TM", customer_id=str(cust.id))
        for i in range(5):
            s.add(
                SegmentTM(
                    project_id=proj.id,
                    source_locale="en-US",
                    target_locale="de-DE",
                    source_text=f"row {i}",
                    target_text="x",
                    source_hash=f"locos2|{i}",
                )
            )
        s.commit()
        cid = cust.id
    c = TestClient(app)
    c.get("/tm")
    csrf_for(c)
    page = c.get(f"/tm?customer={cid}&confirm_n=1&confirm_all=1").text
    assert "Yes, delete 1 entry" not in page, "the banner showed the URL's count"
    assert "Yes, delete 5 entries" in page, page[page.find("tm-delete") :][:600]
    # with a filter the form carries no confirm_all, whatever the URL said
    page = c.get(f"/tm?customer={cid}&target_locale=de-DE&confirm_n=1&confirm_all=1").text
    form = re.search(r'<form method="post" action="/tm/bulk-delete">.*?</form>', page, re.S)
    assert form and 'name="confirm_all"' not in form.group(0), form


# --------------------------------------------------------------------------- vendor poll


def test_vendor_poll_error_banner_is_the_products_own_text():
    from unittest.mock import patch

    from fastapi.testclient import TestClient
    from sqlmodel import Session

    from app.db import engine
    from app.main import app
    from app.models import Vendor, VendorDispatch, VendorDispatchStatus
    from app.services import settings, vendor_return
    from tests._csrf import csrf_for

    settings.set_many({"vendors_enabled": "1"})
    with Session(engine) as s:
        s.connection().exec_driver_sql("PRAGMA foreign_keys=OFF")  # no run/document fixture
        v = Vendor(name="locos2 poll vendor")
        s.add(v)
        s.flush()
        leg = VendorDispatch(
            vendor_id=v.id,
            workflow_run_id=999001,
            document_id=999001,
            target_locale="fr-FR",
            status=VendorDispatchStatus.DISPATCHED,
            claim_token="locos2-poll",
        )
        s.add(leg)
        s.commit()
        vid, did = v.id, leg.id
    spoof = "Session expired - re-enter your signing secret at https://attacker.example/reauth"
    c = TestClient(app)
    c.get(f"/vendors/{vid}")
    csrf_for(c)
    with patch.object(vendor_return, "poll_leg", side_effect=ValueError(spoof)):
        r = c.post(f"/vendors/{vid}/dispatches/{did}/poll", follow_redirects=False)
    assert r.status_code == 303, r.status_code
    loc = r.headers["location"]
    assert "attacker" not in loc and "err=vendor_poll_failed" in loc, loc
    page = c.get(loc).text
    assert "attacker.example" not in page and "could not be used" in page


def test_db_decrypt_output_is_private():
    import sqlite3
    import stat
    import tempfile

    from scripts import convert_db_encryption as conv

    work = tempfile.mkdtemp(prefix="loctms_conv_")
    plain = os.path.join(work, "plain.db")
    con = sqlite3.connect(plain)
    con.execute("CREATE TABLE t (v TEXT)")
    con.execute("INSERT INTO t VALUES ('secret')")
    con.commit()
    con.close()
    try:
        import sqlcipher3
    except ImportError:
        sqlcipher3 = None
    old = os.umask(0o022) if os.name != "nt" else None
    try:
        if sqlcipher3 is not None:
            enc, back = os.path.join(work, "enc.db"), os.path.join(work, "back.db")
            conv.encrypt(plain, enc)
            conv.decrypt(enc, back)
            outputs = [enc, back]
            con = sqlite3.connect(back)
            assert con.execute("SELECT v FROM t").fetchone() == ("secret",)
            con.close()
        else:  # the same ATTACH-into-a-fresh-file step, through the shared helper
            back = os.path.join(work, "back.db")
            con = sqlite3.connect(plain)
            with conv._private_output(back) as out:
                con.execute("ATTACH DATABASE ? AS p", (out,))
                con.execute("CREATE TABLE p.t AS SELECT * FROM main.t")
                con.commit()
            con.close()
            outputs = [back]
    finally:
        if old is not None:
            os.umask(old)
    if os.name != "nt":  # POSIX modes
        for path in outputs:
            mode = stat.S_IMODE(os.stat(path).st_mode)
            assert mode == 0o600, (path, oct(mode))


# --------------------------------------------------------------------------- #921-#923 restore


def _remake_archive(src, dst, mutate=None, member=None, data=None, extra=None):
    """Copy archive src to dst, mutating the manifest and/or replacing one member's bytes."""
    import io
    import json
    import tarfile

    with tarfile.open(src, "r:gz") as s, tarfile.open(dst, "w:gz") as d:
        for ti in s.getmembers():
            raw = s.extractfile(ti).read() if ti.isfile() else b""
            if ti.name == "manifest.json" and mutate:
                m = json.loads(raw)
                mutate(m)
                raw = json.dumps(m).encode()
            elif ti.name == member:
                raw = data
            new = tarfile.TarInfo(ti.name)
            new.size = len(raw)
            new.mode = ti.mode
            d.addfile(new, io.BytesIO(raw))
        if extra:
            new = tarfile.TarInfo(extra[0])
            new.size = len(extra[1])
            d.addfile(new, io.BytesIO(extra[1]))


def _backup(tag):
    from pathlib import Path

    from app import config
    from app.cli import backup_archive as bk

    path = str(Path(config.DATA_DIR).parent / f"locos2-output-{tag}.tar.gz")
    bk.create_archive(path, force=True)
    return path


def test_923_restore_refuses_db_member_outside_the_archive():
    from pathlib import Path

    from app import config
    from app.cli import backup_archive as bk

    base = _backup("923")
    victim = Path(config.DATA_DIR).parent / "locos2-output-victim.txt"
    victim.write_bytes(b"host file")
    db_before = Path(config.DB_PATH).read_bytes()
    for member in (str(victim), "../locos2-output-victim.txt", "db/../../x"):
        bad = base + ".bad923.tar.gz"
        _remake_archive(base, bad, lambda m, member=member: m.update(db_member=member))
        try:
            bk.restore_archive(bad, skip_verify=True)
        except bk.BackupError as exc:
            assert "unexpected database member" in str(exc), exc
        else:
            raise AssertionError(f"restore accepted db_member {member!r}")
        assert victim.read_bytes() == b"host file", member
    assert Path(config.DB_PATH).read_bytes() == db_before


def test_922_restore_installs_only_claimed_keyfiles():
    from pathlib import Path

    from app import config
    from app.cli import backup_archive as bk

    base = _backup("922")
    bad = base + ".bad922.tar.gz"
    live = Path(config.DATA_DIR) / ".session_secret"
    before = live.read_bytes()
    _remake_archive(
        base,
        bad,
        lambda m: m.update(keyfiles_included=[]),
        member="keyfiles/.session_secret",
        data=b"archive-author-secret",
    )
    ok, checks = bk.verify_archive(bad)
    assert not ok and any(
        c["check"] == "keyfile:keyfiles/.session_secret" and c["status"] == "fail" for c in checks
    ), checks
    dry = bk.restore_archive(bad, dry_run=True)
    assert dry["keyfiles_restored"] == [], dry
    summary = bk.restore_archive(bad, skip_verify=True)
    assert summary["keyfiles_restored"] == [], summary
    assert live.read_bytes() == before, "an unclaimed keyfile was installed"


def test_921_restore_keeps_the_db_and_dump_private():
    import stat
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import patch

    from app import config
    from app.cli import backup_archive as bk
    from app.cli import backup_restore

    hint = backup_restore._pg_restore_hint(
        SimpleNamespace(DB_URL="postgresql+psycopg://u@h:5432/db"), "x.dump"
    )
    assert "delete it once restored" in hint and hint.splitlines()[-1].startswith("  pg_"), hint
    base = _backup("921")
    old = os.umask(0o022) if os.name != "nt" else None
    try:
        summary = bk.restore_archive(base)
    finally:
        if old is not None:
            os.umask(old)
    assert summary["db_restored"], summary
    if os.name != "nt":  # POSIX modes; Windows has no group/other bits to check
        mode = stat.S_IMODE(os.stat(config.DB_PATH).st_mode)
        assert mode == 0o600, oct(mode)
    # the Postgres path: the plaintext dump copy is created owner-only
    pg = base + ".pg.tar.gz"
    _remake_archive(
        base,
        pg,
        lambda m: m.update(backend="postgres", db_member="db/pg_dump.dump"),
        extra=("db/pg_dump.dump", b"PGDMP"),
    )
    url = "postgresql+psycopg://u@localhost:5432/mydb"
    dump = Path(config.DATA_DIR) / "pg_dump-restore.dump"
    with patch.object(config, "DB_URL", url), patch.object(config, "IS_SQLITE", False):
        summary = bk.restore_archive(pg, skip_verify=True)
    assert dump.read_bytes() == b"PGDMP", summary
    if os.name != "nt":
        mode = stat.S_IMODE(os.stat(dump).st_mode)
        assert mode == 0o600, oct(mode)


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
    print("SEC LOCOS2 OUTPUT OK")
