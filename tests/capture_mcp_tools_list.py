"""Capture the MCP tool surface as goldens (agent tools phase 1).

Run ONCE on a tree whose tool surface is known good (the first capture was taken
BEFORE any tool moved onto @locos_tool), then never
again unless a reviewed change INTENTIONALLY moves what MCP clients see. In that
case re-capture in the same change and say why in its commit message.

It writes two files, both compared by tests/verify_mcp_tools_list_snapshot.py:

  tests/mcp_tools_list_golden.json
      The tools/list result EXACTLY as the SDK serializes it on the wire: every
      registered tool (unfiltered: MCPServer.list_tools, the list the #751 filter
      narrows per key), as ListToolsResult.model_dump_json(by_alias=True,
      exclude_none=True). One line, compared BYTE FOR BYTE.

  tests/mcp_registry_tools_golden.json
      registry.TOOLS as data, in order (dataclasses.asdict per Tool). The guards
      that never import server.py (verify_mcp_parity, verify_mcp_spec_tiers and
      friends) read registry.TOOLS, so it must not move either. Pretty-printed for
      readable diffs, compared as parsed JSON plus field order.

Usage (from the repo root, with the MCP SDK installed):
    .venv/bin/python tests/capture_mcp_tools_list.py
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
_MCP_DIR = os.path.join(_ROOT, "integrations", "mcp-server")
sys.path.insert(0, _MCP_DIR)

WIRE_GOLDEN = os.path.join(_ROOT, "tests", "mcp_tools_list_golden.json")
REGISTRY_GOLDEN = os.path.join(_ROOT, "tests", "mcp_registry_tools_golden.json")


def wire_bytes() -> bytes:
    """The unfiltered tools/list result, serialized the way the SDK sends it."""
    import server as mcp_server
    from mcp.types import ListToolsResult

    tools = asyncio.run(mcp_server.MCPServer.list_tools(mcp_server.mcp))
    result = ListToolsResult(tools=tools)
    return result.model_dump_json(by_alias=True, exclude_none=True).encode("utf-8")


def registry_records() -> list[dict]:
    """registry.TOOLS as plain, ordered data (tuples become lists in JSON)."""
    import registry

    return [dataclasses.asdict(t) for t in registry.TOOLS]


def registry_bytes() -> bytes:
    text = json.dumps(registry_records(), indent=1, ensure_ascii=True) + "\n"
    return text.encode("ascii")


def main() -> None:
    wire = wire_bytes()
    reg = registry_bytes()
    # write_bytes, never write_text: this repo is LF and write_text turns LF into
    # CRLF on Windows (CLAUDE.md shell traps).
    with open(WIRE_GOLDEN, "wb") as fh:
        fh.write(wire)
    with open(REGISTRY_GOLDEN, "wb") as fh:
        fh.write(reg)
    n = len(json.loads(wire)["tools"])
    print(f"captured {n} tools: {len(wire)} wire bytes, {len(reg)} registry bytes")


if __name__ == "__main__":
    main()
