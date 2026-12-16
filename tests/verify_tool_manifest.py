"""Agent tools phase 1: the tool registry, the manifest and its drift.

Every Localization OS tool is declared ONCE: @locos_tool on its handler in
integrations/mcp-server/server.py, or an app/tools/<name>.tool.json file.
app/tools/build_manifest.py generates two checked-in files from those
declarations: app/tools/manifest.json (the catalog) and registry.py's TOOLS block
(the same tools as plain data, so registry.py keeps its imports-nothing law).

WHAT IT ASSERTS

  drift        the checked-in manifest and registry block equal what the builder
               would write from today's declarations (the branding-snapshot idea).
  shape        manifest entries carry the registry Tool fields first, in order, then
               the extra fields and the source; names unique; manifest order ==
               registry order == tools/list order; every Python-declared tool's
               handler is the function HANDLERS binds.
  order        a tool keeps its place; a new tool is appended; a removed one closes up.
  decorator    LangChain-shaped declaration: name from the function, summary and
               guidance from the docstring, schema from type hints with descriptions
               from Annotated[...] or the Args: section, ToolContext hidden; refusals
               for a missing description, a duplicate name, *args, no summary.
  json tools   the fixture tool loads; every rule in app/tools/json_tools.py refuses
               its counter-example by name; path arguments are encoded as ONE
               segment; the generic handler sends exactly the bound request.
  startup      server.py's consistency check passes now and refuses a stale block.
  red-proofs   a changed summary, a reordered manifest and a stale registry block are
               each caught by drift() (in memory: no file is written).

Needs the MCP SDK (it imports server.py to read the decorators): without it this
suite FAILS rather than skips, like verify_mcp_tools.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
import os
import sys
from typing import Annotated

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_toolman_")

_MCP_DIR = os.path.join(_ROOT, "integrations", "mcp-server")
sys.path.insert(0, _MCP_DIR)
_FIXTURES = os.path.join(_ROOT, "tests", "fixtures", "tools")

try:
    import server as mcp_server
except ModuleNotFoundError as exc:  # pragma: no cover -- only without the SDK
    if "mcp" in str(exc):
        print(
            "  FATAL: the mcp SDK is not installed, so the tool declarations cannot be "
            "read. This suite must not skip. Install the mcp SDK.",
            file=sys.stderr,
        )
        raise SystemExit(1) from exc
    raise

import registry

from app.tools import build_manifest, json_tools
from app.tools import locos_tool as decls
from app.tools.locos_tool import ToolContext, locos_tool, parse_docstring


def _expect(exc_type, fn, needle: str) -> None:
    try:
        fn()
    except exc_type as exc:
        assert needle in str(exc), f"refused, but the message lacks {needle!r}: {exc}"
        return
    raise AssertionError(f"expected {exc_type.__name__} containing {needle!r}")


# ============================================================================ drift
def check_drift() -> list:
    tools = build_manifest.ordered(build_manifest.collect(), build_manifest._previous_order())
    problems = build_manifest.drift(tools)
    assert not problems, "generated tool files drifted:\n  " + "\n  ".join(problems)
    print(f"  drift: manifest.json and registry.py match the {len(tools)} declarations")
    return tools


def check_shape(tools) -> None:
    with open(build_manifest.MANIFEST_PATH, "rb") as fh:
        doc = json.loads(fh.read())
    assert doc["manifest_version"] == build_manifest.MANIFEST_VERSION, doc["manifest_version"]
    entries = doc["tools"]
    want_keys = [*decls.TOOL_FIELDS, *decls.EXTRA_FIELDS, "source"]
    for e in entries:
        keys = [k for k in e if k != "binding"]
        assert keys == want_keys, (e["name"], keys)
        assert ("binding" in e) == (e["source"]["kind"] == "json"), e["name"]
    names = [e["name"] for e in entries]
    assert len(names) == len(set(names)), "duplicate tool names in the manifest"
    assert names == [t.name for t in registry.TOOLS], "manifest order != registry order"
    listed = asyncio.run(mcp_server.MCPServer.list_tools(mcp_server.mcp))
    assert names == [t.name for t in listed], "manifest order != tools/list order"
    assert set(mcp_server.HANDLERS) == set(names), "HANDLERS != manifest"
    for d in decls.registered():
        assert mcp_server.HANDLERS[d.name] is d.fn, f"{d.name}: HANDLERS binds another function"
        assert d.source == {
            "kind": "python",
            "file": "integrations/mcp-server/server.py",
            "function": d.name,
        }, d.source
    print(
        f"  shape: {len(entries)} entries, registry fields first; manifest == registry == "
        "tools/list order; every handler is its declaration's function"
    )


def check_order_rule() -> None:
    def td(n):
        return decls.ToolDef(
            name=n,
            family="ops",
            summary="s",
            tier="read",
            scope="api",
            routes=(),
            input_schema={"type": "object"},
        )

    b, c, d = td("b"), td("c"), td("d")  # "a" was removed since the previous build
    got = build_manifest.ordered([d, c, b], ["c", "a", "b"])
    assert [t.name for t in got] == ["c", "b", "d"], [t.name for t in got]
    print("  order: kept tools keep their place, a new one is appended, a removed one closes up")


# ============================================================================ decorator
def check_decorator() -> None:
    saved = dict(decls._REGISTRY)
    try:
        decls._clear_for_tests()

        @locos_tool(family="assets", tier="read", scope="docs", routes=[("GET", "/api/x/{x_id}")])
        def find_terms(
            x_id: Annotated[int, "The glossary id."],
            q: str = "",
            limit: int | None = None,
            ctx: ToolContext | None = None,
        ) -> str:
            """Find glossary terms that match a search.

            Use it before translating a term the customer cares about. Do not use it
            for TM matches.

            Args:
                q: The search text; empty
                    lists every term.
                limit: At most this many.
            Returns:
                JSON.
            """
            return ""

        d = decls._REGISTRY["find_terms"]
        assert d.fn is find_terms
        assert d.summary == "Find glossary terms that match a search.", d.summary
        assert d.guidance == (
            "Use it before translating a term the customer cares about. Do not use it for TM "
            "matches."
        ), d.guidance
        assert d.input_schema == {
            "type": "object",
            "properties": {
                "x_id": {"type": "integer", "description": "The glossary id."},
                "q": {"type": "string", "description": "The search text; empty lists every term."},
                "limit": {"type": "integer", "description": "At most this many."},
            },
            "required": ["x_id"],
        }, d.input_schema
        assert "ctx" not in d.input_schema["properties"], "ToolContext reached the schema"
        assert d.routes == (("GET", "/api/x/{x_id}"),), d.routes

        # an explicit summary means the docstring is developer notes, never read
        @locos_tool(
            family="ops",
            tier="read",
            scope="api",
            summary="Exact.",
            input_schema={"type": "object", "properties": {}, "required": []},
        )
        def explicit() -> str:
            """Internal notes that must not reach a model."""
            return ""

        assert decls._REGISTRY["explicit"].summary == "Exact."
        assert decls._REGISTRY["explicit"].guidance is None

        def undescribed(x: int) -> str:
            """Has a summary."""
            return ""

        _expect(
            TypeError,
            lambda: locos_tool(family="ops", tier="read", scope="api")(undescribed),
            "no description",
        )
        # the same function declared again = the module was imported again: accepted
        locos_tool(family="ops", tier="read", scope="api", summary="Again.")(explicit)
        assert decls._REGISTRY["explicit"].summary == "Again."

        def impostor() -> str:
            return ""

        # a DIFFERENT function claiming a declared name is refused
        _expect(
            ValueError,
            lambda: locos_tool("explicit", family="ops", tier="read", scope="api", summary="s")(
                impostor
            ),
            "declared twice",
        )

        def star(*args: int) -> str:
            """S."""
            return ""

        _expect(TypeError, lambda: locos_tool(family="o", tier="read", scope="api")(star), "*args")

        def nodoc() -> str:
            return ""

        _expect(
            ValueError,
            lambda: locos_tool(family="o", tier="read", scope="api")(nodoc),
            "needs a summary",
        )
        _expect(
            ValueError,
            lambda: locos_tool("Bad-Name", family="o", tier="read", scope="api", summary="s")(
                nodoc
            ),
            "snake_case",
        )
        s, g, a = parse_docstring("One line.")
        assert (s, g, a) == ("One line.", None, {}), (s, g, a)
    finally:
        decls._REGISTRY.clear()
        decls._REGISTRY.update(saved)
    print(
        "  decorator: name/summary/guidance/schema derived LangChain-style, ToolContext "
        "hidden; 5 refusals hold"
    )


# ============================================================================ json tools
def _fixture() -> dict:
    with open(os.path.join(_FIXTURES, "fixture_glossary_terms.tool.json"), "rb") as fh:
        return json.loads(fh.read())


def check_json_tools() -> None:
    [tool] = json_tools.load_dir(_FIXTURES, rel_to=_ROOT)
    assert tool.name == "fixture_glossary_terms"
    assert tool.routes == (("GET", "/api/glossaries/{glossary_id}/terms"),), tool.routes
    assert tool.source == {
        "kind": "json",
        "file": "tests/fixtures/tools/fixture_glossary_terms.tool.json",
    }, tool.source
    entry = tool.manifest_entry()
    assert entry["binding"]["path"] == "/api/glossaries/{glossary_id}/terms"
    rec = tool.tool_record()
    assert list(rec) == list(decls.TOOL_FIELDS)

    def bad(mutate, needle):
        data = _fixture()
        mutate(data)
        _expect(json_tools.JsonToolError, lambda: json_tools.tool_from_json(data, "f"), needle)

    def setb(k, v):
        return lambda d: d["binding"].__setitem__(k, v)

    cases = [
        (setb("path", "https://evil.example/api/x"), "must start with /api/"),
        (setb("path", "/api/../admin"), "segment '..'"),
        (setb("path", "/api/glossaries//terms"), "no query, fragment"),
        (setb("path", "/api/glossaries/{glossary_id}/terms?x=1"), "no query, fragment"),
        (setb("path", "/api/glossaries/x{glossary_id}/terms"), "not a plain name"),
        (setb("method", "TRACE"), "binding.method"),
        (setb("kind", "python"), 'binding.kind must be "http"'),
        (setb("query", []), "never sends: ['q']"),
        (setb("query", ["q", "q"]), "more than once"),
        (setb("query", ["q", "nope"]), "does not declare: ['nope']"),
        (setb("body", ["q"]), "carries no body"),
        (lambda d: d["binding"].__setitem__("extra", 1), "unknown binding keys"),
        (lambda d: d.__setitem__("handler", "x"), "unknown keys ['handler']"),
        (lambda d: d.pop("summary"), "missing ['summary']"),
        (lambda d: d.__setitem__("tier", "spend"), "spend and destructive tools are written in"),
        (lambda d: d["input_schema"].__setitem__("required", []), "must be required"),
        (
            lambda d: d["input_schema"]["properties"]["glossary_id"].__setitem__("type", "object"),
            "string or integer property",
        ),
    ]
    for mutate, needle in cases:
        bad(mutate, needle)

    # build_request: one percent-encoded segment per path argument, absent optionals dropped
    b = tool.binding
    assert json_tools.build_request(b, {"glossary_id": 7, "q": None}) == (
        "GET",
        "/api/glossaries/7/terms",
        None,
        None,
    )
    _m, path, params, body = json_tools.build_request(b, {"glossary_id": "../x/y", "q": "k"})
    assert path == "/api/glossaries/..%2Fx%2Fy/terms", path
    assert params == {"q": "k"} and body is None
    _expect(ValueError, lambda: json_tools.build_request(b, {}), "glossary_id")
    # Gate 2026-11-29: quote() leaves dots alone and httpx removes dot segments, so a
    # bare "..", "." or "" would make the request reach a route other than the derived
    # one (/api/glossaries/../terms is sent as /api/terms). Each is refused.
    for dots in ("..", ".", ""):
        _expect(
            ValueError,
            lambda dots=dots: json_tools.build_request(b, {"glossary_id": dots}),
            "glossary_id",
        )

    # the generic handler sends exactly the bound request through the one _call seam
    sent = []

    class _Resp:
        def json(self):
            return {"terms": []}

    async def fake_call(client, method, path, *, params=None, json_body=None, **kw):
        sent.append((method, path, params, json_body))
        return _Resp()

    real = mcp_server._call
    mcp_server._call = fake_call
    try:
        handler = mcp_server._json_tool_handler(entry)
        out = asyncio.run(handler(glossary_id=3, q="cat"))
    finally:
        mcp_server._call = real
    assert json.loads(out) == {"terms": []}, out
    assert sent == [("GET", "/api/glossaries/3/terms", {"q": "cat"}, None)], sent

    # a hand-edited manifest entry is validated again when its handler is built
    forged_route = copy.deepcopy(entry)
    forged_route["routes"] = [["POST", "/api/workflows/{wid}/run"]]
    _expect(
        RuntimeError,
        lambda: mcp_server._json_tool_handler(forged_route),
        "not the ones its binding derives",
    )
    forged_path = copy.deepcopy(entry)
    forged_path["binding"]["path"] = "/api/../admin/{glossary_id}"
    _expect(json_tools.JsonToolError, lambda: mcp_server._json_tool_handler(forged_path), "segment")
    forged_tier = copy.deepcopy(entry)
    forged_tier["tier"] = "spend"
    _expect(
        json_tools.JsonToolError,
        lambda: mcp_server._json_tool_handler(forged_tier),
        "written in Python",
    )

    # the shipped tree holds no JSON tool yet; the format is proven by the fixture
    assert json_tools.load_dir(build_manifest.TOOLS_DIR) == [], "unexpected JSON tool shipped"
    print(f"  json tools: fixture loads; {len(cases)} format refusals hold; one-segment path")
    print("    encoding; the generic handler sends exactly the bound request")


# ============================================================================ startup
def check_startup() -> None:
    mcp_server._check_generated_tools()
    real = registry.TOOLS
    first = real[0]
    registry.TOOLS = (dataclasses.replace(first, summary=first.summary + " (edited)"), *real[1:])
    try:
        _expect(RuntimeError, mcp_server._check_generated_tools, first.name)
    finally:
        registry.TOOLS = real
    print("  startup: server.py's consistency check passes, and refuses a stale block")


# ============================================================================ red-proofs
def check_red_proofs(tools) -> None:
    changed = [dataclasses.replace(tools[0], summary=tools[0].summary + "!"), *tools[1:]]
    probs = build_manifest.drift(changed)
    assert any("manifest.json" in p for p in probs), probs
    assert any(tools[0].name in p for p in probs), probs
    reordered = [tools[1], tools[0], *tools[2:]]
    probs = build_manifest.drift(reordered)
    assert any("order" in p for p in probs) and any("manifest" in p for p in probs), probs
    extra = [*tools, json_tools.load_dir(_FIXTURES)[0]]
    probs = build_manifest.drift(extra)
    assert any("registry.py" in p for p in probs), probs
    print("  red-proofs: a changed summary, a reorder and an extra tool are each caught")


def main() -> None:
    tools = check_drift()
    check_shape(tools)
    check_order_rule()
    check_decorator()
    check_json_tools()
    check_startup()
    check_red_proofs(tools)
    print("TOOL MANIFEST OK")


if __name__ == "__main__":
    main()
