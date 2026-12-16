"""Security regressions, 2026-12 review run 2, cpu group (resource exhaustion in services).
Offline; throwaway LOC_TMS_DATA_DIR; ASCII-only prints.

  856  a tiny .xcstrings key import cannot drive the keys bridge into catastrophic regex
       backtracking (the placeholder alignment is str.find based now).
  857  the fence-echo strip is linear on crafted source and output.
  885  image fit-to-box is bounded on long unbroken text.
  887  a JSON key import (and the YAML, JSON5, JS, PHP, TOML and desktop resource filters)
       refuses a huge parent key path before every leaf copies it.
  888  a .po key import refuses a huge nplurals; the gettext cache is bounded.
  890  the MT chunk planner is linear in separators x protected spans.
  896  tag_repair._dedup is linear in surplus tokens.
  897  strict TBX sc/ec sibling rules run in one linear pass.
  898  a TMX unit over MAX_SEGMENT_CHARS is skipped; a huge <tu> is refused while read.
  911  the TMX body cap is only for member writers; CSRF never reads a huge body.
  916  the OAuth CIMD fetch has a total deadline on every socket operation.
  918  the MCP plan store keeps digests only, bounded per caller.
  943  a custom field link key search on a URL tail is bounded.
  965  inline tag extraction is linear on unclosed '<a' runs.
  974  an SRX languagepattern is length-capped, timed and resolved once per locale.
  996  one account or org holds only its share of the background-call slots.
  1026 deep Contentful/ADF/Portable Text is refused per record, not per connector run.
  966  the sentence splitter and SRX re-merge test cuts against protected spans by bisect.

Each timing test uses an input the old code took seconds on and checks it now runs in
well under that.

Run directly (python tests/verify_sec_locos2_cpu.py) or through test_verify_suites.py.
Final line: "SEC LOCOS2 CPU OK".
"""

import json
import os
import sys
import time
import types

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos2_cpu_")

from app.db import init_db

init_db()
_RAN: list[str] = []


def _ran(name):
    _RAN.append(name)


def _fail(msg):
    print("FAIL:", ascii(msg))
    sys.exit(1)


def _ok(cond, msg):
    if not cond:
        _fail(msg)


def _timed(fn, *a, **kw):
    t = time.perf_counter()
    out = fn(*a, **kw)
    return out, time.perf_counter() - t


def test_856_xcstrings_key_import_is_linear():
    _ran("test_856_xcstrings_key_import_is_linear")
    import re

    from app.services import key_files_bridge as bridge

    def mk(n, k):
        sub = "-".join(["%@"] * k) + "!x"
        loc = {
            "stringUnit": {"state": "translated", "value": "-" * n},
            "substitutions": {
                "s": {
                    "argNum": 1,
                    "formatSpecifier": "lld",
                    "variations": {
                        "plural": {"other": {"stringUnit": {"state": "translated", "value": sub}}}
                    },
                }
            },
        }
        obj = {
            "sourceLanguage": "en",
            "version": "1.0",
            "strings": {"k": {"localizations": {"en": loc}}},
        }
        return json.dumps(obj, separators=(",", ":")).encode()

    # n=28/k=12 took about 0.7 s on the old regex and n=32/k=14 about 12 s.
    _out, dt = _timed(bridge.parse_resource_keys, mk(32, 14), "xcstrings")
    _ok(dt < 0.5, f"856 a 32-dash / 14-specifier xcstrings parse took {dt:.2f}s")
    # The alignment gives the groups the old regex gave, on a deterministic sample.
    import random

    rnd = random.Random(856)
    alpha = "ab -\t\n"
    for _ in range(20000):
        pieces = [
            "".join(rnd.choice(alpha) for _ in range(rnd.randint(0, 2)))
            for _ in range(rnd.randint(2, 5))
        ]
        raw = "".join(rnd.choice(alpha) for _ in range(rnd.randint(0, 10)))
        pat = "\\s*" + "(.*?)".join(re.escape(x) for x in pieces) + "\\s*"
        m = re.fullmatch(pat, raw, re.S)
        _ok(
            (list(m.groups()) if m else None) == bridge._align(pieces, raw),
            f"856 alignment differs from the regex for {pieces!r} / {raw!r}",
        )
    print(
        f"  856 xcstrings key import parses in {dt * 1000:.0f} ms, "
        "alignment matches the old regex OK"
    )


def test_857_fence_echo_strip_is_linear():
    _ran("test_857_fence_echo_strip_is_linear")
    from app.services import refusal

    # Old code: about 2.5 s (whitespace run after `<` in the source), about 3.5 s (openers
    # plus half closers), about 2.7 s (openers with no `>`).
    cases = {
        "source <+tabs": (
            "Haga clic en <b>x</b> aqui",
            "Click <b>x</b> < " + "\t" * 8000 + " here <style_guide>",
        ),
        "output <+tabs": ("Haga <b>x</b> < " + "\t" * 8000 + " style_guide", "s"),
        "openers+half closers": ("<style_guide>" * 250 + "</style_guide x" * 250 + ">", "hello"),
        "openers, no >": ("<style_guide" * 8000, "hello"),
    }
    for label, (out, src) in cases.items():
        _r, dt = _timed(refusal.strip_meta_preamble, out, src)
        _ok(dt < 0.3, f"857 {label} took {dt:.2f}s")
    # Behaviour kept: a block, a truncated block, an orphan tag and source protection.
    strip = refusal._strip_injected_fences
    _ok(strip("Hola <style_guide a=1>x</style_guide> mundo")[0] == "Hola  mundo", "857 block")
    _ok(strip("Hola\n<lqa_findings>\nx\n</lqa_findings")[0] == "Hola", "857 truncated block")
    _ok(strip("Hola </ translation_context > mundo")[0] == "Hola  mundo", "857 orphan tag")
    _ok(strip("Hola <style_gu")[0] == "Hola", "857 truncated tail tag")
    kept = "Use <style_guide> here"
    _ok(strip(kept, "Use <style_guide> here")[0] == kept, "857 a source about the tag keeps it")
    print("  857 fence-echo strip is linear on crafted source and output, behaviour kept OK")


def test_890_mt_chunk_planner_is_linear():
    _ran("test_890_mt_chunk_planner_is_linear")
    from app.services import mt_chunking

    # Old code: about 4 s for each (cut x protected-span scan; `<a` runs rescanned to the end).
    for label, text in (("printf tokens", "%s " * 4000), ("unclosed <a", "<a" * 20000)):
        _p, dt = _timed(mt_chunking.plan_with_budget, text, 1000, "de-DE")
        _ok(dt < 1.0, f"890 {label} plan took {dt:.2f}s")
    # A protected token is still never cut.
    plan = mt_chunking.plan_with_budget(
        "Say hi. " * 300 + "{count, plural, one {# item here} other {# items here}} end.",
        200,
        "de-DE",
    )
    _ok(
        any("{count, plural, one {# item here} other {# items here}}" in p for p in plan.pieces),
        "890 ICU kept",
    )
    print("  890 MT chunk planner is linear in separators x protected spans OK")


def test_885_image_fit_to_box_is_bounded():
    _ran("test_885_image_fit_to_box_is_bounded")
    from app.services import image_localization as il

    # Old code: about 5 s for 100 unbroken characters, cubic beyond (minutes at 1000).
    for n in (100, 5000, 100000):
        il._fit_text_to_box_cached.cache_clear()
        fit, dt = _timed(il.fit_text_to_box, "W" * n, 200, 40)
        _ok(dt < 1.0, f"885 fit of {n} unbroken characters took {dt:.2f}s")
        _ok(fit["overflow"] is True, "885 an overlong text is flagged overflow")
    _ok(sum(len(x) for x in fit["lines"]) == il.FIT_MAX_CHARS, "885 only FIT_MAX_CHARS typeset")
    # A text that fits keeps the largest size, and callers get their own copy.
    a = il.fit_text_to_box("Kaufen", 300, 60)
    _ok(a["overflow"] is False and a["size"] == 27, f"885 Kaufen fit {a}")
    a["lines"].append("x")
    _ok(
        il.fit_text_to_box("Kaufen", 300, 60)["lines"] == ["Kaufen"], "885 cached fit is not shared"
    )
    print("  885 image fit-to-box is bounded on long unbroken text OK")


def test_887_json_key_parent_path_capped():
    _ran("test_887_json_key_parent_path_capped")
    import tracemalloc

    from app.services import key_files

    # Old code: every leaf copied the 100 KB parent key twice, about 100 MB peak here.
    body = {"A" * 100_000: {f"k{i}": "v" for i in range(500)}}
    data = json.dumps(body).encode()
    tracemalloc.start()
    try:
        key_files.parse_keys(data, "json")
        _fail("887 a 100 KB parent key path must be refused")
    except key_files.KeyFileError as exc:
        _ok("under a path longer than" in str(exc), f"887 message: {exc}")
    _cur, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    _ok(peak < 20_000_000, f"887 peak allocation {peak} bytes")
    # A long LEAF key (a source sentence used as the key) still imports.
    long_leaf = "Sentence " * 300
    recs = key_files.parse_keys(json.dumps({"ui": {"ok": "OK"}, long_leaf: "x"}).encode(), "json")
    _ok(
        {r["name"] for r in recs} == {"ui::ok", long_leaf},
        f"887 records {[r['name'][:20] for r in recs]}",
    )
    print(f"  887 JSON key import refuses a huge parent path (peak {peak // 1_000_000} MB) OK")


def test_888_po_nplurals_bounded():
    _ran("test_888_po_nplurals_bounded")
    from app.filters import plurals
    from app.services import key_files, keys

    def po(n):
        return (
            'msgid ""\nmsgstr ""\n"Content-Type: text/plain; charset=UTF-8\\n"\n'
            f'"Plural-Forms: nplurals={n}; plural=(n != 1);\\n"\n\n'
            'msgid "file"\nmsgid_plural "files"\nmsgstr[0] ""\nmsgstr[1] ""\n'
        ).encode()

    # Old code: nplurals=1000000 took about 5 s and 170 MB, kept in the cache for good.
    try:
        _r, dt = _timed(key_files.parse_keys, po(1_000_000), "po", locale="de-DE")
        _fail("888 nplurals=1000000 must be refused")
    except key_files.KeyFileError as exc:
        _ok("nplurals=1000000" in str(exc), f"888 message: {exc}")
    recs = key_files.parse_keys(po(2), "po", locale="de-DE")
    _ok(len(recs) == 1 and recs[0]["is_plural"], f"888 a normal catalog imports: {recs}")
    _r, dt = _timed(keys.gettext_categories_for, "de-DE", "(n != 1)", 50_000_000)
    _ok(dt < 0.5 and len(_r) <= plurals.MAX_GETTEXT_PLURALS, f"888 categories clamp ({dt:.2f}s)")
    _ok(
        len(plurals.gettext_slot_forms(50_000_000, "(n != 1)")) == plurals.MAX_GETTEXT_PLURALS,
        "888 slots",
    )
    for i in range(1500):
        keys.gettext_categories_for("de-DE", f"(n != {i + 2})", 2)
    _ok(len(keys._gettext_cache) <= 1024, f"888 cache bounded ({len(keys._gettext_cache)})")
    print("  888 PO nplurals is bounded and the gettext cache cannot grow without limit OK")


def test_896_tag_repair_dedup_is_linear():
    _ran("test_896_tag_repair_dedup_is_linear")
    from app.services import tag_repair

    src = "Click ⟦x1⟧here⟦/x1⟧ now"
    # Old code: about 4 s for 400k characters (the prefix re-joined per dropped token).
    out, dt = _timed(tag_repair._dedup, src, "⟦x1⟧ " * 80000)
    _ok(dt < 1.5, f"896 dedup of 80000 surplus tokens took {dt:.2f}s")
    _ok(out == "⟦x1⟧ ", f"896 dedup result {out!r}")
    # The seam rule still drops the doubled space where a surplus token was removed.
    got = tag_repair._dedup("a ⟦x1⟧b", "a ⟦x1⟧ ⟦x1⟧ b")
    _ok(got == "a ⟦x1⟧ b", f"896 seam {got!r}")
    print("  896 tag repair dedup is linear in surplus tokens OK")


def test_897_strict_tbx_sibling_rules_are_linear():
    _ran("test_897_strict_tbx_sibling_rules_are_linear")
    from app.services import tbx_conformance as tc

    if not tc.schemas_available():
        # The official TBX-Basic files are not shipped (scripts/fetch_tbx_schemas.py).
        print("  897 SKIP: TBX-Basic schemas not fetched")
        return

    ns = tc.TBX_NS
    # Old code: about 3.5 s for 10000 sibling <ec/> and 1.6 s for 10000 <sc/>, quadratic.
    for tag in ("ec", "sc"):
        doc = f'<tbx xmlns="{ns}"><text><body><p>{f"<{tag}/>" * 10000}</p></body></text></tbx>'
        _r, dt = _timed(tc.evaluate, doc.encode())
        _ok(dt < 1.0, f"897 10000 sibling <{tag}/> took {dt:.2f}s")
    # Same findings as the XPath rules: a paired sc/ec, an isolated pair, a lone ec.
    note = '<sc isolated="yes"/><ec/><ec isolated="no"/><hi><sc/></hi>'
    doc = f'<tbx xmlns="{ns}"><text><body><p>{note}</p></body></text></tbx>'.encode()
    got = sorted((f.context, f.locator) for f in tc.evaluate(doc) if "sibling" in f.context)
    want = [
        ("tbx:ec[preceding-sibling::tbx:sc]", f"{{{ns}}}ec"),
        ("tbx:ec[preceding-sibling::tbx:sc]", f"{{{ns}}}ec"),
        ("tbx:sc[following-sibling::tbx:ec]", f"{{{ns}}}sc"),
    ]
    _ok(got == want, f"897 sibling findings {got}")
    print("  897 strict TBX sc/ec sibling rules are linear, same findings OK")


def test_898_tmx_unit_size_capped():
    _ran("test_898_tmx_unit_size_capped")
    import tracemalloc
    from unittest.mock import patch

    from sqlmodel import Session

    from app import config
    from app.db import engine
    from app.services import seed_caps, tm

    def tmx(src, tgt):
        return (
            '<?xml version="1.0" encoding="UTF-8"?><tmx version="1.4"><header srclang="en-US"/>'
            f'<body><tu><tuv xml:lang="en-US"><seg>{src}</seg></tuv>'
            f'<tuv xml:lang="de-DE"><seg>{tgt}</seg></tuv></tu>'
            '<tu><tuv xml:lang="en-US"><seg>Hello</seg></tuv>'
            '<tuv xml:lang="de-DE"><seg>Hallo</seg></tuv></tu>'
            "</body></tmx>"
        ).encode()

    with patch.object(config, "MAX_SEGMENT_CHARS", 1000), Session(engine) as s:
        # A unit over MAX_SEGMENT_CHARS is skipped with its own code; the file goes on.
        rep = tm.import_tmx(s, None, tmx("a" * 1500, "b"), "en-US", "de-DE")
        _ok(rep["imported"] == 1, f"898 report {rep}")
        _ok(rep["skipped_by_code"].get(tm.TM_SKIP_TOO_LARGE) == 1, f"898 skip code {rep}")
        # One <tu> far over the per-unit byte cap is refused while the parser reads it.
        big = tmx("x" * 3_000_000, "y")
        tracemalloc.start()
        try:
            tm.import_tmx(s, None, big, "en-US", "de-DE")
            _fail("898 a 3 MB unit must be refused with MAX_SEGMENT_CHARS=1000")
        except seed_caps.InputLimitError as exc:
            _ok("translation unit" in str(exc), f"898 message {exc}")
        _cur, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
    # Old code held the 3 MB text several times over; now the parse stops near the cap.
    _ok(peak < 3_000_000, f"898 peak {peak} bytes")
    print("  898 TMX unit size is capped (skip over MAX_SEGMENT_CHARS, refuse a huge <tu>) OK")


def _self_signed_localhost(tmpdir):
    """(cert path, key path) for a throwaway 127.0.0.1 certificate."""
    import datetime
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = os.path.join(tmpdir, "c.pem"), os.path.join(tmpdir, "k.pem")
    with open(cert_path, "wb") as fh:
        fh.write(cert.public_bytes(serialization.Encoding.PEM))
    with open(key_path, "wb") as fh:
        fh.write(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
    return cert_path, key_path


def test_916_cimd_fetch_has_a_total_deadline():
    _ran("test_916_cimd_fetch_has_a_total_deadline")
    import socket
    import ssl
    import tempfile
    import threading
    from unittest.mock import patch

    from app.services import egress, mcp_as

    tmpdir = tempfile.mkdtemp(prefix="sec916_")
    cert_path, key_path = _self_signed_localhost(tmpdir)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert_path, key_path)
    # A server that drips its response headers one byte at a time: every read gets a
    # byte well inside the per-read timeout, so only a total deadline ends the request.
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    stop = threading.Event()

    def drip():
        try:
            raw, _ = srv.accept()
            conn = ctx.wrap_socket(raw, server_side=True)
        except (OSError, ssl.SSLError):
            return
        with conn:
            try:
                conn.recv(4096)
                conn.sendall(b"HTTP/1.1 200 OK\r\nX-Drip: ")
                for _ in range(60):  # 6 s of drip, then give up
                    if stop.wait(0.1):
                        return
                    conn.sendall(b"a")
            except (OSError, ssl.SSLError):
                return

    t = threading.Thread(target=drip, daemon=True)
    t.start()
    url = f"https://127.0.0.1:{port}/client.json"
    try:
        with (
            patch.dict(os.environ, {"SSL_CERT_FILE": cert_path}),
            patch.object(mcp_as, "_CIMD_TIMEOUT", 1.0),
            patch.object(mcp_as, "host_trusted", lambda *a, **k: True),
            patch.object(egress, "validate_target", lambda *a, **k: None),
            patch.object(egress, "_check_target", lambda *a, **k: None),
            patch.object(egress, "_install_peer_backend", lambda *a, **k: None),
        ):
            t0 = time.perf_counter()
            try:
                mcp_as._fetch_cimd(url)
                _fail("916 a dripping server must fail the fetch")
            except mcp_as.OAuthError as exc:
                err = str(exc)
            dt = time.perf_counter() - t0
    finally:
        stop.set()
        srv.close()
    # Old code: about 6 s (the whole drip); the 1 s budget now ends it.
    _ok(dt < 2.5, f"916 the dripping CIMD fetch took {dt:.2f}s ({err})")
    print(f"  916 CIMD fetch stops at its total deadline ({dt:.1f}s) OK")


def test_918_mcp_plan_store_keeps_no_raw_args():
    _ran("test_918_mcp_plan_store_keeps_no_raw_args")
    import tracemalloc

    sys.path.insert(0, os.path.join(_ROOT, "integrations", "mcp-server"))
    import loc_plan_binding as lpb

    store = lpb.PlanStore()
    anon = lpb.caller_fingerprint(None)
    victim = lpb.caller_fingerprint("lsu_victim")
    keep = store.issue("translate_text", {"text": "hi", "target_locale": "de"}, victim)
    big = "x" * 1_000_000
    tracemalloc.start()
    base, _ = tracemalloc.get_traced_memory()
    for i in range(100):  # an anonymous flood of 1 MB planning calls
        store.issue("translate_text", {"text": big + str(i), "target_locale": "de"}, anon)
    cur, _peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    _ok(cur - base < 1_000_000, f"918 100 x 1 MB plans retained {cur - base} bytes")
    _ok(len(store) <= lpb.DEFAULT_MAX_PLANS_PER_CALLER + 1, f"918 store size {len(store)}")
    # The flood did not evict another caller's plan, and a changed argument is still named.
    store.check("translate_text", {"text": "hi", "target_locale": "de"}, victim, keep)
    try:
        store.check("translate_text", {"text": "hi", "target_locale": "fr"}, victim, keep)
        _fail("918 a changed argument must be refused")
    except lpb.PlanRefused as exc:
        _ok("changed: target_locale" in str(exc), f"918 message {exc}")
    print("  918 MCP plan store keeps digests only, bounded per caller OK")


def test_911_tm_import_body_cap_and_csrf():
    _ran("test_911_tm_import_body_cap_and_csrf")
    import asyncio

    from sqlmodel import Session
    from starlette.requests import Request

    from app import config
    from app.db import engine
    from app.main import _csrf_ok
    from app.models import Project, Role
    from app.services import access, apikeys, security, settings
    from app.web import body_limit

    with Session(engine) as s:
        p = Project(name="sec911", source_locale="en-US")
        s.add(p)
        s.commit()
        s.refresh(p)
        pid = p.id
    viewer = security.create_user("sec911-v@x.test", "V", Role.VIEWER, "sec911-pw-123456")
    writer = security.create_user("sec911-w@x.test", "W", Role.TRANSLATOR, "sec911-pw-123456")
    outsider = security.create_user("sec911-o@x.test", "O", Role.TRANSLATOR, "sec911-pw-123456")
    with Session(engine) as s:
        access.add_member(s, pid, writer.email)
    keys = {
        u.id: apikeys.create_key(u.id, "sec911", scopes="api docs")[1]
        for u in (viewer, writer, outsider)
    }

    def cap(key):
        scope = {
            "type": "http",
            "method": "POST",
            "path": f"/api/projects/{pid}/tm/import",
            "query_string": b"",
            "headers": [
                (b"x-loc-token", key.encode()),
                (b"content-type", b"multipart/form-data; boundary=x"),
            ],
        }
        return body_limit.body_cap(scope)

    settings.set_many(
        {"security_auth_required": "1", "multi_org_enabled": "0", "project_scoping": "1"}
    )
    settings.invalidate_cache()
    try:
        big = config.TMX_IMPORT_MAX_BYTES
        _ok(cap(keys[writer.id]) > big, "911 a member writer keeps the TMX import cap")
        _ok(
            cap(keys[viewer.id]) < big,
            f"911 a viewer must not get the TMX cap ({cap(keys[viewer.id])})",
        )
        _ok(cap(keys[outsider.id]) < big, "911 a non-member writer must not get the TMX cap")
    finally:
        settings.set_many(
            {"security_auth_required": "0", "multi_org_enabled": "0", "project_scoping": "0"}
        )
        settings.invalidate_cache()

    # The CSRF check never reads a TMX-sized multipart body to find its token.
    async def receive():
        raise AssertionError("911 the CSRF check read the body")

    def req(length, header=""):
        headers = [
            (b"content-type", b"multipart/form-data; boundary=x"),
            (b"content-length", str(length).encode()),
        ]
        if header:
            headers.append((b"x-csrf-token", header.encode()))
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/projects/1/tm/import",
            "query_string": b"",
            "headers": headers,
            "session": {"csrf": "tok123"},
        }
        return Request(scope, receive)

    huge = config.REQUEST_MAX_BODY_BYTES + 1
    _ok(asyncio.run(_csrf_ok(req(huge))) is False, "911 a huge multipart with no header is refused")
    _ok(asyncio.run(_csrf_ok(req(huge, "tok123"))) is True, "911 the header still passes")
    print("  911 TM import: TMX body cap only for member writers; no huge CSRF body read OK")


def test_943_custom_field_link_key_search_bounded():
    _ran("test_943_custom_field_link_key_search_bounded")
    from app.services import custom_fields as cf

    pat = r"\w*\w*\w*-"
    _ok(cf._pattern_problem(pat) == "", "943 the shape is admitted by the guard")
    defn = types.SimpleNamespace(key_pattern=pat, link_system="", type="external_link")
    url = "https://acme.atlassian.net/browse/" + "a" * 200

    def run():
        try:
            return cf._external_link(defn, url)
        except cf.FieldError:
            return None

    _, dt = _timed(run)
    _ok(dt < 0.3, f"943 key search on a 200-char tail took {dt:.2f}s")
    jira = types.SimpleNamespace(key_pattern=r"[A-Z]+-\d+", link_system="", type="external_link")
    got = cf._external_link(jira, "https://acme.atlassian.net/browse/LOC-123")
    _ok(got["key"] == "LOC-123", f"943 a Jira key is still pulled from the URL: {got}")
    got = cf._external_link(jira, "https://x.test/p/LOC-9_draft")
    _ok(got["key"] == "LOC-9", f"943 a key inside the segment is still found: {got}")
    print(f"  943 custom field link key search bounded ({dt:.3f}s) OK")


def test_966_sentence_split_protected_spans_linear():
    _ran("test_966_sentence_split_protected_spans_linear")
    from app.services import segment

    o, c = "⟦", "⟧"
    inner = "".join(f"{o}g{i}{c}Go. Now. {o}/g{i}{c} Yes. " for i in range(2, 7000))
    para = f"{o}g1{c}" + inner + f"{o}/g1{c}"
    # The Python reference (installs without locos_native): the old per-cut scan of every
    # span took about 5 s here.
    out, dt = _timed(segment._legacy_split_py, para, "en")
    _ok(out == [para], "966 an all-protected paragraph stays one segment")
    _ok(dt < 1.5, f"966 legacy split took {dt:.2f}s on {len(para)} chars")
    # The SRX re-merge: the old code took about 8 s on half this many characters.
    half = para[: len(para) // 2]
    pieces = [(i, min(i + 5, len(half))) for i in range(0, len(half), 5)]
    out, dt2 = _timed(segment._merge_protected, half, pieces)
    _ok(dt2 < 1.0, f"966 SRX re-merge took {dt2:.2f}s")
    # Semantics kept: a cut between two pairs survives, one inside a pair does not, and two
    # spans that only touch leave the shared point uncovered.
    txt = f"{o}g1{c}Go now. Come{o}/g1{c}. Stay here. Leave."
    _ok(
        segment._legacy_split_py(txt, "en")
        == [f"{o}g1{c}Go now. Come{o}/g1{c}.", "Stay here.", "Leave."],
        "966 cuts outside a pair kept",
    )
    cover = segment._protected_cover([(0, 5), (5, 9), (2, 4), (20, 30)])
    _ok(cover == ([0, 5, 20], [5, 9, 30]), f"966 cover {cover}")
    _ok(not segment._in_protected_span(5, cover), "966 a touching point is not inside")
    _ok(segment._in_protected_span(3, cover) and segment._in_protected_span(29, cover), "966 in")
    edges = segment._in_protected_span(0, cover) or segment._in_protected_span(30, cover)
    _ok(not edges, "966 span ends are not inside")
    print(f"  966 sentence split vs protected spans linear ({dt:.2f}s, {dt2:.2f}s) OK")


def test_965_inline_tag_extract_is_linear():
    _ran("test_965_inline_tag_extract_is_linear")
    import random

    from app.services import mt_chunking, segment

    # '<a' with no '>' after it: the old regex scanned to the end from every '<a' (about 5 s).
    out, dt = _timed(segment.extract_inline_tags, "<a" * 49000)
    _ok(out == [], "965 no tag in an unclosed run")
    _ok(dt < 0.3, f"965 extract_inline_tags took {dt:.2f}s")
    _, dt2 = _timed(mt_chunking._protected, "<a" * 49000)
    _ok(dt2 < 0.3, f"965 the MT chunk planner's protected scan took {dt2:.2f}s")
    # Exactly the old findall, on a mix of every pattern family.
    rnd = random.Random(965)
    toks = ["<", "a", ">", "/", "<b>", "</b>", "{x}", "{", "}", "%s", "%1$s", "%{n}", "%(n)s"]
    toks += ["http://x.y", "https://a<b>", " ", "⟦g1⟧", "<é", "20%OFF", "Z"]
    for _ in range(20000):
        t = "".join(rnd.choice(toks) for _ in range(rnd.randint(0, 20)))
        _ok(segment.extract_inline_tags(t) == segment._TAG_RE.findall(t), f"965 parity {t!r}")
    print(f"  965 inline tag extraction linear ({dt:.3f}s) OK")


def _srx_doc(langpattern):
    return f"""<srx xmlns="http://www.lisa.org/srx20" version="2.0">
  <header cascade="no"/><body>
    <languagerules><languagerule languagerulename="R">
      <rule break="yes"><beforebreak>[.]</beforebreak><afterbreak>\\s</afterbreak></rule>
    </languagerule></languagerules>
    <maprules><languagemap languagepattern="{langpattern}" languagerulename="R"/></maprules>
  </body></srx>"""


def test_974_srx_languagepattern_bounded():
    _ran("test_974_srx_languagepattern_bounded")
    from app.services import srx

    ok, msg = srx.validate(_srx_doc(".*" * 400 + "X"))
    _ok(not ok and "languagepattern" in msg, f"974 an over-long languagepattern is refused: {msg}")
    # Under the length cap: about 2 s per paragraph on 'en-US' with stdlib re before.
    doc = srx.parse(_srx_doc(".*" * 60 + "X"))
    spans, dt0 = _timed(srx.spans_with_default_fallback, doc, "One here. Two there.", "en-US")
    _ok(dt0 < 0.3 and spans == [(0, 20)], f"974 no map match, one span, {dt0:.2f}s: {spans}")
    # A pattern that still backtracks: the regex timeout raises SrxError, the default rules
    # take over, and the outcome is cached so later paragraphs do not pay it again.
    bad = srx.parse(_srx_doc("(?:e|ee)+$"))
    loc = "e" * 40 + "b"
    t0 = time.perf_counter()
    for _ in range(20):
        spans = srx.spans_with_default_fallback(bad, "One here. Two there.", loc)
    dt = time.perf_counter() - t0
    _ok(dt < 1.0, f"974 20 paragraphs took {dt:.2f}s")
    _ok(len(spans) == 2, f"974 the default rules segmented the text: {spans}")
    try:
        bad.resolve_rules(loc)
        _fail("974 the timed-out languagepattern resolved")
    except srx.SrxError as e:
        _ok("languagepattern" in str(e), f"974 the error names the languagepattern: {e}")
    good = srx.parse(_srx_doc("[Ee][Nn].*"))
    _ok(len(good.resolve_rules("en-US")) == 1 and good.resolve_rules("fr") == [], "974 match")
    print(f"  974 SRX languagepattern capped and timed ({dt:.2f}s for 20 paragraphs) OK")


def test_996_background_calls_fair_share():
    _ran("test_996_background_calls_fair_share")
    import asyncio
    import threading

    from app.web import background_calls as bc
    from app.web import deps

    gate = {"ev": threading.Event()}

    async def inner(scope, receive, send):
        await asyncio.get_running_loop().run_in_executor(None, gate["ev"].wait, 20)
        hdrs = [(b"content-type", b"application/json")]
        await send({"type": "http.response.start", "status": 200, "headers": hdrs})
        await send({"type": "http.response.body", "body": b"{}"})

    mw = bc.BackgroundCallMiddleware(inner)
    who = {}
    real_identity = deps.api_identity
    deps.api_identity = lambda request: who["ident"]
    n = [0]

    def call(actor, org_id=None):
        who["ident"] = {"kind": "user", "actor": actor, "org_id": org_id, "scopes": "api"}
        n[0] += 1
        body = json.dumps({"text": f"t{n[0]}"}).encode()
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/translate/text",
            "raw_path": b"/api/translate/text",
            "root_path": "",
            "query_string": b"",
            "headers": [(b"prefer", b"respond-async"), (b"content-type", b"application/json")],
        }
        got = {}

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            if message["type"] == "http.response.start":
                got["status"] = message["status"]

        asyncio.run(mw(scope, receive, send))
        return got["status"]

    def drained():
        gate["ev"].set()
        deadline = time.time() + 20
        while time.time() < deadline and (bc._RUNNING or bc._SLOTS._value != bc.MAX_BACKGROUND):
            time.sleep(0.05)
        _ok(not bc._RUNNING, f"996 every share was given back: {bc._RUNNING}")
        _ok(bc._SLOTS._value == bc.MAX_BACKGROUND, "996 every slot was given back")
        gate["ev"] = threading.Event()

    try:
        # Before: one account could hold all 8 slots and every other caller got 503.
        a = [call("user:a") for _ in range(4)]
        _ok(a == [202, 202, 202, 429], f"996 one account holds at most its share: {a}")
        _ok(call("user:b") == 202, "996 another account still gets a slot")
        drained()
        org = [call(f"user:o{i}", 7) for i in range(7)]
        _ok(org == [202] * 6 + [429], f"996 one org holds at most its share: {org}")
        _ok(call("user:x", 8) == 202, "996 another org still gets a slot")
    finally:
        gate["ev"].set()
        deps.api_identity = real_identity
    drained()
    print("  996 background calls: per-account and per-org fair share OK")


def _deep_ctf(depth):
    node = {
        "nodeType": "paragraph",
        "data": {},
        "content": [{"nodeType": "text", "value": "Hello world", "marks": [], "data": {}}],
    }
    for _ in range(depth):
        node = {"nodeType": "list-item", "data": {}, "content": [node]}
        node = {"nodeType": "unordered-list", "data": {}, "content": [node]}
    return {"nodeType": "document", "data": {}, "content": [node]}


def _deep_adf(depth):
    node = {"type": "paragraph", "content": [{"type": "text", "text": "Hello world"}]}
    for _ in range(depth):
        node = {"type": "bulletList", "content": [{"type": "listItem", "content": [node]}]}
    return {"type": "doc", "version": 1, "content": [node]}


def _deep_pt(depth):
    obj = {"_type": "note", "_key": "n0", "text": "x"}
    for i in range(depth):
        obj = {"_type": "note", "_key": f"n{i + 1}", "inner": obj}
    span = {"_type": "span", "_key": "s1", "text": "Hello world", "marks": []}
    return [{"_type": "block", "_key": "b1", "children": [span, obj], "markDefs": []}]


def test_1026_deep_rich_text_refused_per_record():
    _ran("test_1026_deep_rich_text_refused_per_record")
    import httpx

    from app.filters import adf
    from app.filters import contentful_rich_text as crt
    from app.filters import sanity_portable_text as pt
    from app.filters.base import InputLimitError
    from app.services.connectors import jira_part2

    # Shallow values still extract.
    _ok(len(crt.extract(_deep_ctf(20))) == 1, "1026 shallow Rich Text extracts")
    _ok(len(adf.extract(_deep_adf(20)).units) == 1, "1026 shallow ADF extracts")
    _ok(len(pt.extract(_deep_pt(20))) == 1, "1026 shallow Portable Text extracts")
    # 750 levels: each walker raised RecursionError, which left the connector run's
    # per-record loop and aborted every later entry. Now a plain InputLimitError.
    for name, fn in (
        ("contentful", lambda: crt.extract(_deep_ctf(750))),
        ("adf", lambda: adf.extract(_deep_adf(750))),
        ("adf inline", lambda: adf.extract_inline(_deep_adf(750))),
        ("sanity", lambda: pt.extract(_deep_pt(1500))),
    ):
        try:
            fn()
            _fail(f"1026 {name}: a 1,500-level value was walked")
        except InputLimitError as e:
            _ok("nested more than" in str(e), f"1026 {name} message: {e}")
        except RecursionError:
            _fail(f"1026 {name}: RecursionError")

    # Jira: one deep issue no longer fails the fetch of the others.
    def handler(req):
        if req.url.path == "/rest/api/3/search/jql":
            # Built as text: json.dumps itself refuses to encode this depth.
            leaf = '{"type": "paragraph", "content": [{"type": "text", "text": "Hello"}]}'
            deep = '{"type": "bulletList", "content": [{"type": "listItem", "content": ['
            deep = deep * 550 + leaf + "]}]}" * 550
            deep = '{"type": "doc", "version": 1, "content": [' + deep + "]}"
            two = json.dumps(_deep_adf(3))
            body = (
                '{"isLast": true, "issues": ['
                '{"key": "LOC-1", "fields": {"summary": "One", "description": ' + deep + "}},"
                '{"key": "LOC-2", "fields": {"summary": "Two", "description": ' + two + "}}]}"
            )
            hdrs = {"content-type": "application/json"}
            return httpx.Response(200, content=body.encode(), headers=hdrs)
        return httpx.Response(404, json={})

    jr = jira_part2.JiraConnector(
        {"base_url": "https://team.atlassian.net", "jql": "project = LOC"},
        {"email": "b@x.com", "api_token": "tok"},
        transport=httpx.MockTransport(handler),
    )
    got = jr.fetch_issues(jql="project = LOC", fields=("summary", "description"))
    by_key = {i["key"]: i for i in got}
    _ok(set(by_key) == {"LOC-1", "LOC-2"}, f"1026 both issues fetched: {list(by_key)}")
    _ok("description" not in by_key["LOC-1"]["adf_fields"], "1026 the deep field is left out")
    _ok(by_key["LOC-2"]["adf_fields"] == ["description"], "1026 the other issue keeps its ADF")
    print("  1026 deep CMS rich text refused per record, not per run OK")


def _rec_key(r):
    return r["key"] if isinstance(r, dict) else r.key


def test_887_bridge_filters_key_parent_path_capped():
    _ran("test_887_bridge_filters_key_parent_path_capped")
    import tracemalloc

    from app.filters.base import InputLimitError
    from app.filters.desktop_filter import DesktopFilter
    from app.filters.js_module_filter import JsModuleFilter
    from app.filters.json5_filter import Json5Filter
    from app.filters.php_array_filter import PhpArrayFilter
    from app.filters.toml_filter import TomlFilter
    from app.filters.yaml_filter import YamlFilter
    from app.services import key_files_bridge
    from app.services.key_files_po_parse_render import KeyFileError

    big, n = "k" * 200_000, 3000

    def leaves(fmt):
        return fmt.join(f"a{i}" for i in range(n))

    # About 230 KB each; every one copied the 200 K parent into 3,000 keys (600 MB).
    cases = {
        "yaml": (YamlFilter, "? " + big + "\n:\n" + "".join(f"  a{i}: v\n" for i in range(n))),
        "json5": (
            Json5Filter,
            '{"' + big + '": {' + ",".join(f"a{i}: 'v'" for i in range(n)) + "}}",
        ),
        "php": (
            PhpArrayFilter,
            "<?php\nreturn ['"
            + big
            + "' => ["
            + ",".join(f"'a{i}' => 'v'" for i in range(n))
            + "]];\n",
        ),
        "toml": (TomlFilter, '["' + big + '"]\n' + "".join(f'a{i} = "v"\n' for i in range(n))),
        "desktop": (
            DesktopFilter,
            "[Desktop Entry]\nName=x\nType=Application\n\n[Desktop Action "
            + big
            + "]\nName=v\nKeywords="
            + leaves(";")
            + ";\n",
        ),
        "js": (
            JsModuleFilter,
            'export default {"' + big + '": {' + ",".join(f"a{i}: 'v'" for i in range(n)) + "}};\n",
        ),
    }
    for name, (flt, text) in cases.items():
        tracemalloc.start()
        try:
            flt().records(text.encode())
            _fail(f"887 {name}: a 200 K parent path was copied into every key")
        except InputLimitError as e:
            _ok("nests too deeply" in str(e), f"887 {name} message: {e}")
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        _ok(peak < 120_000_000, f"887 {name} peak {peak / 1e6:.0f} MB")
    try:
        key_files_bridge.parse_resource_keys(cases["yaml"][1].encode(), "yaml")
        _fail("887 the keys import read the YAML file")
    except KeyFileError as e:
        _ok("nests too deeply" in str(e), f"887 keys import message: {e}")
    # Ordinary nesting still imports, long leaf keys included.
    leaf = "x" * 900  # YAML implicit keys stop at 1,024 characters
    ok_yaml = f"a:\n  b:\n    {leaf}: v\n    c: w\n".encode()
    keys = [_rec_key(r) for r in YamlFilter().records(ok_yaml)]
    _ok(keys == [f"a.b.{leaf}", "a.b.c"], f"887 normal YAML keys: {[k[:10] for k in keys]}")
    keys = [_rec_key(r) for r in TomlFilter().records(b'[a.b]\nc = "v"\n')]
    _ok(keys == ["a.b.c"], f"887 normal TOML keys: {keys}")
    # YAML records() also rescanned the comment block above a line once per value on it:
    # 40,000 comment lines over a 2,000-value flow mapping took about 25 s.
    text = "#c\n" * 40000 + "{" + ", ".join(f"a{i}: v" for i in range(2000)) + "}\n"
    recs, dt = _timed(YamlFilter().records, text.encode())
    _ok(len(recs) == 2000 and dt < 3.0, f"887 YAML comment lookup took {dt:.2f}s")
    print(f"  887 bridge filters refuse a huge parent key path before copying it ({dt:.2f}s) OK")


def main():
    test_856_xcstrings_key_import_is_linear()
    test_857_fence_echo_strip_is_linear()
    test_890_mt_chunk_planner_is_linear()
    test_885_image_fit_to_box_is_bounded()
    test_887_json_key_parent_path_capped()
    test_888_po_nplurals_bounded()
    test_896_tag_repair_dedup_is_linear()
    test_897_strict_tbx_sibling_rules_are_linear()
    test_898_tmx_unit_size_capped()
    test_916_cimd_fetch_has_a_total_deadline()
    test_918_mcp_plan_store_keeps_no_raw_args()
    test_911_tm_import_body_cap_and_csrf()
    test_943_custom_field_link_key_search_bounded()
    test_966_sentence_split_protected_spans_linear()
    test_965_inline_tag_extract_is_linear()
    test_974_srx_languagepattern_bounded()
    test_996_background_calls_fair_share()
    test_1026_deep_rich_text_refused_per_record()
    test_887_bridge_filters_key_parent_path_capped()
    defined = {
        n
        for n, v in globals().items()
        if n.startswith("test_") and isinstance(v, types.FunctionType)
    }
    missing = sorted(defined - set(_RAN))
    _ok(not missing, f"tests defined but not run: {missing}")
    print("SEC LOCOS2 CPU OK")


if __name__ == "__main__":
    main()
