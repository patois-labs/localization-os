# 0113. Tools are declared once with @locos_tool or a JSON tool file; the manifest is generated

Status: Accepted
Date: 2026-11-29 (phase 1 of the agent tools work)

## Context

The MCP tools were `Tool(...)` records in `integrations/mcp-server/registry.py`, each with a
hand-written handler in `server.py`: two files per tool, and only someone editing Python could
add one. The goal was tools that anyone can extend with a JSON file, built the way LangChain
defines them. The maintainer also asked whether we should copy LangChain's LCEL chaining.

## Decision

- **One declaration per tool,** next to its code: `@locos_tool(family=..., tier=..., scope=...,
  routes=...)` on the handler, shaped like LangChain's `@tool` (name from the function, summary
  and guidance from the docstring, schema from type hints or an explicit JSON Schema, a hidden
  `ToolContext` parameter), or an `app/tools/<name>.tool.json` file for a tool that is one request
  to this install's own `/api` routes. JSON tools are read or write tier only.
- **Generated, checked-in outputs:** `python -m app.tools.build_manifest` writes
  `app/tools/manifest.json` (the catalog for later generated formats) and registry.py's TOOLS
  block as plain data. registry.py keeps its law (imports nothing, reads no file), so every guard
  that loads it is unchanged. `verify_tool_manifest` fails on drift; server.py refuses to start
  on a stale block.
- **tools/list order is append-only** and owned by the manifest.
- **No LCEL-style pipe chaining** (maintainer decision, 2026-11-29). Our chains are customer
  data (workflows), not developer code; we copy LangChain's tool shape, middleware idea and trace
  model instead, and document the mapping in docs/architecture/tools.md.
- **Phase 1 choices (maintainer, 2026-11-29):** the decorated handlers stay in server.py (split
  by family later); every tool stays Python; the JSON format is proven by a test fixture.

## Consequences

- Adding a tool is one decorated function (or one JSON file) plus one builder run.
- The tools moved with no change to what clients see: `tools/list` byte for byte and
  `registry.TOOLS` record by record (`verify_mcp_tools_list_snapshot` and its goldens).
- server.py now imports `app.tools` (standard library only, never app code) and must run from a
  repo checkout, as it already did.
- The same data lives in two generated files until every guard reads the manifest.

## Links

- docs/architecture/tools.md; ADR 0011 (four surfaces).
