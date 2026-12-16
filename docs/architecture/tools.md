# Tools and the tool manifest - Architecture (L1)

## 1. Role

This subsystem is **how a Localization OS tool is declared**: the one place a developer or an
open-source contributor writes what a tool is called, what the model is told about it, what it
may call and how risky it is. A tool is declared ONCE, next to its code, in one of two ways:

- **In Python**, with `app/tools/locos_tool.py::locos_tool` on its handler. The decorator is
  shaped like LangChain's `@tool`: the name comes from the function, the summary and usage
  guidance from the docstring, the input schema from the type hints (descriptions from
  `Annotated[...]` or the docstring's `Args:` section), or from an explicit JSON Schema dict.
  What LangChain has no word for is our own contract and is passed as arguments: the safety
  `tier`, the API-key `scope`, the `/api` `routes` the tool may call, the `feature_gate` and the
  summary `pins`.
- **As a JSON tool file**, `app/tools/<name>.tool.json`, for a tool with no logic of its own: ONE
  request to this install's own `/api` routes, described by an HTTP binding
  (`app/tools/json_tools.py::tool_from_json`). No Python. Format: `app/tools/tool.schema.json`.

`app/tools/build_manifest.py::main` reads both and writes two generated, checked-in files: the
catalog `app/tools/manifest.json` and the TOOLS block of `integrations/mcp-server/registry.py`
(the same tools as plain `Tool(...)` data). The MCP server builds tools/list from that block, as
it always has, so the move onto the registry changed nothing a client sees.

The subsystem **does not run tools**. The decorator only records; calls still go through the MCP
server's dispatcher (`integrations/mcp-server/server.py::_dispatch`). One shared dispatcher,
generated formats (`GET /api/tools`, Anthropic and OpenAI tool formats, UTCP) and tracing are
later phases.

**No pipe-style chaining.** LangChain's LCEL composes Python steps with `|`. Localization OS does
not copy that on purpose: our chains are customer data, not developer code. Classic workflows are
stored step graphs (workflow-engine). What we copy from LangChain is the shape of a tool, the middleware
idea and (later) the trace model.

**If you know LangChain:**

| LangChain | Localization OS | Where |
|---|---|---|
| `@tool` | `@locos_tool(family=..., tier=..., scope=...)` | `app/tools/locos_tool.py::locos_tool` |
| description from the docstring | summary = first paragraph, guidance = the rest | `app/tools/locos_tool.py::parse_docstring` |
| `args_schema` / schema from hints | `input_schema={...}` or derived from hints | `app/tools/locos_tool.py::schema_from_signature` |
| injected runtime argument | a parameter annotated `ToolContext` (never in the schema) | `app/tools/locos_tool.py::ToolContext` |
| a tool with no code (OpenAPI tool) | a JSON tool file, one `/api` request | `app/tools/json_tools.py::tool_from_json` |
| human-in-the-loop middleware | the spend contract: plan, then confirm with `plan_id` | `integrations/mcp-server/server.py::_dispatch` |
| loading our tools into LangChain | MCP: LangChain loads an MCP server's tools directly | `integrations/mcp-server/README.md` |

## 2. Invariants

- **A tool is declared once; the generated files never drift.** The manifest and the registry
  block are rebuilt from the declarations, and a stale one fails the build. Enforced by
  `verify_tool_manifest` (drift plus red-proofs) and at MCP server start by
  `integrations/mcp-server/server.py::_check_generated_tools`, which refuses to start and names
  the fix.
- **Moving tools onto the registry changed nothing clients see.** tools/list is compared byte
  for byte, and `registry.TOOLS` record by record, against goldens captured before the move.
  Enforced by `verify_mcp_tools_list_snapshot`.
- **registry.py still imports nothing and reads no file.** Its TOOLS block is plain generated
  data, so the accounting guard runs with no MCP SDK and no app import. Enforced by
  `verify_mcp_parity` (the import-free checks).
- **tools/list order is append-only.** A tool keeps its place; a new tool is added at the end; a
  removed one closes the gap (`app/tools/build_manifest.py::ordered`). Enforced by
  `verify_tool_manifest`.
- **A JSON tool reaches this install only, and sends exactly what the model gave.** The path is a
  relative `/api/...` template (no scheme, host, `..`, `//`, query or fragment); each placeholder
  is a required string or integer sent percent-encoded as ONE segment
  (`app/tools/json_tools.py::build_request`); every input property is used exactly once; the
  tool's routes are derived from its binding, so the MCP accounting judges the real request. A
  JSON tool is `read` or `write` tier only: spend and destructive tools stay in Python, where the
  plan and confirm contract lives. Enforced by `verify_tool_manifest`.

## 3. Where the work happens

| Concern | Pin | One line |
|---|---|---|
| Declaring a Python tool | `app/tools/locos_tool.py::locos_tool` | Records a ToolDef for the decorated function and returns it unchanged. |
| One declared tool | `app/tools/locos_tool.py::ToolDef` | The registry Tool fields plus guidance, output schema, examples, source and binding. |
| JSON tool files | `app/tools/json_tools.py::load_dir` | Loads and validates every `*.tool.json`; refusals name the file and the field. |
| Building and checking | `app/tools/build_manifest.py::drift` | Compares the checked-in manifest and registry block with the declarations. |
| The registry block | `app/tools/build_manifest.py::registry_block` | Renders the tools as plain `Tool(...)` data for registry.py. |
| Serving JSON tools over MCP | `integrations/mcp-server/server.py::_json_tool_handler` | The generic handler: one request through the same `_call` seam as every tool. |

## 4. Data & settings

- **Files:** `app/tools/manifest.json` (generated catalog, `manifest_version` 1),
  `app/tools/tool.schema.json` (the JSON tool format), `app/tools/<name>.tool.json` (none ship yet;
  the format is proven by `tests/fixtures/tools/fixture_glossary_terms.tool.json`).
- **Settings:** none. Each tool's `feature_gate` names an existing settings key.
- **Environment:** `LOC_TOOLS_BUILDING_MANIFEST` is set only by the builder while it imports
  server.py to read the decorators.

## 5. Enforced by

- `verify_tool_manifest` - drift, manifest shape and order, the decorator's derivations and
  refusals, every JSON format refusal, one-segment path encoding, the generic handler, the
  startup check, and red-proofs for each drift kind.
- `verify_mcp_tools_list_snapshot` - tools/list byte for byte and `registry.TOOLS` record by
  record against the pre-move goldens.
- `verify_mcp_parity` - the registry's imports-nothing law and the MCP accounting, unchanged.

## 6. Battle scars

- **registry.py cannot read the manifest.** The first plan had registry.py load
  `manifest.json`, but the parity guard allows registry.py no `open()`, no import beyond
  `__future__`, `dataclasses` and `typing`, and no module-level calls. So the builder writes the
  TOOLS block as data instead.
- **tools/list order is a client-visible contract.** Source order in server.py differs from the
  old TOOLS order, so the manifest owns the order (append-only) rather than the decorators.

## 7. Limits & accepted risks

- **Two generated copies of the same data** (manifest.json and the registry block), kept equal by
  the drift suite. The registry block can go once every guard reads the manifest.
- **The builder imports server.py,** so building needs the MCP SDK and httpx (both in the dev
  environment).
- **A JSON tool makes one request** and returns the route's JSON answer as it is; multi-request
  tools and output shaping are written in Python.
