"""Agent tools phase 1: what MCP clients see must not move.

Moving the 89 MCP tools from registry.py's hand-written Tool(...) records onto the
@locos_tool registry and app/tools/manifest.json is a REFACTOR: no client may see
a different tools/list. This suite holds the tree to two goldens captured from
origin/main 7f07b4bde, before any tool moved (tests/capture_mcp_tools_list.py):

  1. tools/list, BYTE FOR BYTE (tests/mcp_tools_list_golden.json): every
     registered tool, unfiltered, serialized as the SDK sends it (name, title,
     description, inputSchema, outputSchema, annotations, in registration order).
  2. registry.TOOLS as data, in order (tests/mcp_registry_tools_golden.json): the
     guards that never import server.py (verify_mcp_parity, verify_mcp_spec_tiers,
     ...) read it, so it must not move either.

GOLDEN PROVENANCE. Re-capture ONLY in a reviewed change that intentionally moves
the tool surface (a new tool, a reworded summary), in the same commit, with the
reason in the commit message. A refactor that needs a re-capture is not a refactor.

Without the MCP SDK this suite cannot run, so it FAILS rather than skips: a green
skip would prove nothing behind a success line (the verify_mcp_tools discipline).
"""

from __future__ import annotations

import json
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_mcpsnap_")

sys.path.insert(0, os.path.join(_ROOT, "tests"))
try:
    import capture_mcp_tools_list as capture
    from mcp.types import ListToolsResult  # noqa: F401  (the SDK must be present)
except ModuleNotFoundError as exc:  # pragma: no cover -- only without the SDK
    if "mcp" in str(exc):
        print(
            "  FATAL: the mcp SDK is not installed, so tools/list cannot be compared. "
            "This suite must not skip. Install the mcp SDK.",
            file=sys.stderr,
        )
        raise SystemExit(1) from exc
    raise


def _first_tool_diff(want: list, got: list) -> str:
    want_names = [t.get("name") for t in want]
    got_names = [t.get("name") for t in got]
    if want_names != got_names:
        only_w = sorted(set(want_names) - set(got_names))
        only_g = sorted(set(got_names) - set(want_names))
        return f"tool names or order differ; only in golden {only_w}, only now {only_g}"
    for w, g in zip(want, got, strict=True):
        if w != g:
            keys = sorted(k for k in set(w) | set(g) if w.get(k) != g.get(k))
            return f"tool {w.get('name')!r} differs in {keys}"
        if list(w) != list(g):
            return f"tool {w.get('name')!r}: field order differs {list(w)} != {list(g)}"
    return "same parsed JSON; the bytes differ in key order or formatting"


def check_wire() -> int:
    with open(capture.WIRE_GOLDEN, "rb") as fh:
        want = fh.read()
    got = capture.wire_bytes()
    if got != want:
        detail = _first_tool_diff(json.loads(want)["tools"], json.loads(got)["tools"])
        raise AssertionError(
            f"tools/list moved ({len(want)} golden bytes, {len(got)} now): {detail}"
        )
    n = len(json.loads(got)["tools"])
    print(f"  tools/list: {n} tools, {len(got)} bytes, identical to the golden")
    return n


def check_registry() -> int:
    with open(capture.REGISTRY_GOLDEN, "rb") as fh:
        want = json.loads(fh.read())
    got = json.loads(json.dumps(capture.registry_records()))
    if got != want:
        raise AssertionError("registry.TOOLS moved: " + _first_tool_diff(want, got))
    for w, g in zip(want, got, strict=True):
        assert list(w) == list(g), f"{w['name']}: Tool field order moved"
    print(f"  registry.TOOLS: {len(got)} records identical to the golden")
    return len(got)


def main() -> None:
    n_wire = check_wire()
    n_reg = check_registry()
    assert n_wire == n_reg, (n_wire, n_reg)
    print("MCP TOOLS LIST SNAPSHOT OK")


if __name__ == "__main__":
    main()
