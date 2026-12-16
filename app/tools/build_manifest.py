"""Write app/tools/manifest.json and registry.py's generated TOOLS block.

    .venv\\Scripts\\python.exe -m app.tools.build_manifest          (write both)
    .venv\\Scripts\\python.exe -m app.tools.build_manifest --check  (exit 1 on drift)

Run it after adding or changing a tool. It collects every tool from its two
sources, in this order of authority:

  1. @locos_tool functions: integrations/mcp-server/server.py is imported (that
     needs the MCP SDK and httpx), and its decorators record the tools;
  2. JSON tool files: app/tools/*.tool.json (json_tools.py).

and writes two generated, checked-in files from them:

  * app/tools/manifest.json: the catalog. Phase 3 generates MCP, UTCP, Anthropic
    and OpenAI formats and GET /api/tools from it.
  * the block between the GENERATED markers in integrations/mcp-server/registry.py:
    the same tools as plain `Tool(...)` data, so registry.py keeps its law (it
    imports nothing and reads no file) and every guard that loads registry.TOOLS
    without the MCP SDK keeps working unchanged.

ORDER. tools/list shows tools in manifest order, and clients see that order. A
tool already in the manifest keeps its place; a new tool is added at the end, in
declaration order (Python tools in source order, then JSON tools by file name). A
removed tool leaves its gap closed. So adding a tool never reorders the others.

tests/verify_tool_manifest.py fails when either file drifts from the sources.

Documented in: docs/architecture/tools.md
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import shutil
import subprocess
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TOOLS_DIR = os.path.join(_ROOT, "app", "tools")
MANIFEST_PATH = os.path.join(TOOLS_DIR, "manifest.json")
MCP_DIR = os.path.join(_ROOT, "integrations", "mcp-server")
REGISTRY_PATH = os.path.join(MCP_DIR, "registry.py")

MANIFEST_VERSION = 1
BEGIN = "# >>> GENERATED TOOLS: app/tools/build_manifest.py writes this block; do not edit by hand"
END = "# <<< GENERATED TOOLS"


# --------------------------------------------------------------------------- collect
def collect():
    """Every declared tool, as ToolDefs: decorated Python first, then JSON files."""
    if MCP_DIR not in sys.path:
        sys.path.insert(0, MCP_DIR)
    if _ROOT not in sys.path:
        sys.path.append(_ROOT)
    # server.py skips its startup consistency check and the registration while we
    # read its decorators: the generated files may be stale, which is why we run.
    previous = os.environ.get("LOC_TOOLS_BUILDING_MANIFEST")
    os.environ["LOC_TOOLS_BUILDING_MANIFEST"] = "1"
    try:
        import server  # noqa: F401  (importing it runs the @locos_tool decorators)
    finally:
        # Only for that import: nothing later in this process inherits it.
        if previous is None:
            os.environ.pop("LOC_TOOLS_BUILDING_MANIFEST", None)
        else:
            os.environ["LOC_TOOLS_BUILDING_MANIFEST"] = previous

    from app.tools import json_tools, locos_tool

    python_tools = locos_tool.registered()
    json_list = json_tools.load_dir(TOOLS_DIR, rel_to=_ROOT)
    names = [t.name for t in python_tools] + [t.name for t in json_list]
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        raise SystemExit(f"tools declared twice (Python and JSON): {dupes}")
    return python_tools + json_list


def _previous_order() -> list[str]:
    """The current order: the checked-in manifest, else the registry's TOOLS."""
    if os.path.exists(MANIFEST_PATH):
        with open(MANIFEST_PATH, "rb") as fh:
            return [t["name"] for t in json.loads(fh.read())["tools"]]
    import importlib.util

    spec = importlib.util.spec_from_file_location("_build_manifest_registry", REGISTRY_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return [t.name for t in mod.TOOLS]


def ordered(tools, previous: list[str]):
    by_name = {t.name: t for t in tools}
    kept = [by_name[n] for n in previous if n in by_name]
    seen = {t.name for t in kept}
    return kept + [t for t in tools if t.name not in seen]


# --------------------------------------------------------------------------- manifest
def manifest_bytes(tools) -> bytes:
    doc = {
        "manifest_version": MANIFEST_VERSION,
        "generated_by": "app/tools/build_manifest.py (do not edit by hand)",
        "tools": [t.manifest_entry() for t in tools],
    }
    return (json.dumps(doc, indent=1, ensure_ascii=True) + "\n").encode("ascii")


# --------------------------------------------------------------------------- registry block
_WIDTH = 100


def _str_lit(s: str, indent: int, lead: int = 0) -> str:
    """A string literal, split into implicit concatenation when it does not fit.

    `lead` is how many characters precede the value on its line (`"key": `)."""
    one = json.dumps(s, ensure_ascii=False)
    if indent + lead + len(one) + 1 <= _WIDTH:
        return one
    limit = _WIDTH - (indent + 4) - 1
    tokens = re.findall(r"\S+\s*|\s+", s)
    chunks: list[str] = []
    cur = ""
    for tok in tokens:
        if cur and len(json.dumps(cur + tok, ensure_ascii=False)) > limit:
            chunks.append(cur)
            cur = ""
        while len(json.dumps(tok, ensure_ascii=False)) > limit:
            cut = max(1, limit - 2 - (len(json.dumps(tok, ensure_ascii=False)) - len(tok)))
            chunks.append(tok[:cut])
            tok = tok[cut:]
        cur += tok
    if cur:
        chunks.append(cur)
    pad = " " * (indent + 4)
    body = "\n".join(pad + json.dumps(c, ensure_ascii=False) for c in chunks)
    return "(\n" + body + "\n" + " " * indent + ")"


def _lit(v, indent: int, tuples: bool = False, lead: int = 0) -> str:
    """A ruff-format-friendly Python literal for a JSON value (see _str_lit for `lead`)."""
    if isinstance(v, str):
        return _str_lit(v, indent, lead)
    if v is None or isinstance(v, bool):
        return repr(v)
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, (list, tuple)):
        open_, close = ("(", ")") if tuples else ("[", "]")
        if not v:
            return "()" if tuples else "[]"
        inner = [_lit(x, indent + 4, tuples) for x in v]
        flat = ", ".join(inner)
        if tuples and len(v) == 1:
            flat += ","
        if "\n" not in flat and indent + lead + len(flat) + 2 <= _WIDTH - 2:
            return open_ + flat + close
        pad = " " * (indent + 4)
        return open_ + "\n" + "".join(pad + x + ",\n" for x in inner) + " " * indent + close
    if isinstance(v, dict):
        if not v:
            return "{}"
        items = [
            (json.dumps(k), _lit(x, indent + 4, lead=len(json.dumps(k)) + 2)) for k, x in v.items()
        ]
        flat = ", ".join(f"{k}: {x}" for k, x in items)
        if "\n" not in flat and indent + lead + len(flat) + 2 <= _WIDTH - 2:
            return "{" + flat + "}"
        pad = " " * (indent + 4)
        return "{\n" + "".join(f"{pad}{k}: {x},\n" for k, x in items) + " " * indent + "}"
    raise TypeError(f"not a JSON value: {v!r}")


def registry_block(tools) -> str:
    lines = [BEGIN, "TOOLS: tuple[Tool, ...] = ("]
    for t in tools:
        rec = t.tool_record()
        lines.append("    Tool(")
        for f, v in rec.items():
            tuples = f in ("routes", "pins")
            lines.append(f"        {f}={_lit(v, 8, tuples=tuples, lead=len(f) + 1)},")
        lines.append("    ),")
    lines.append(")")
    lines.append(END)
    return "\n".join(lines) + "\n"


def splice_registry(source: str, block: str) -> str:
    start = source.find(BEGIN)
    end = source.find(END)
    if start < 0 or end < start:
        raise SystemExit(f"{REGISTRY_PATH}: the GENERATED TOOLS markers are missing")
    end = source.index("\n", end) + 1
    return source[:start] + block + source[end:]


def _ruff_format(path: str) -> None:
    ruff = shutil.which("ruff") or os.path.join(os.path.dirname(sys.executable), "ruff")
    if not (os.path.exists(ruff) or os.path.exists(ruff + ".exe") or shutil.which("ruff")):
        print("  note: ruff not found; run `ruff format` on registry.py before committing")
        return
    subprocess.run([ruff, "format", "--quiet", path], check=True)  # noqa: S603 -- dev tool, fixed argv


# --------------------------------------------------------------------------- drift
def registry_records_from_file() -> list[dict]:
    """registry.TOOLS as loaded from disk, for the drift check."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("_build_manifest_registry_chk", REGISTRY_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return [dataclasses.asdict(t) for t in mod.TOOLS]


def drift(tools) -> list[str]:
    """Why the checked-in files do not match the sources (empty = no drift)."""
    problems = []
    want_manifest = manifest_bytes(tools)
    try:
        with open(MANIFEST_PATH, "rb") as fh:
            have = fh.read().replace(b"\r\n", b"\n")
    except FileNotFoundError:
        have = b""
    if have != want_manifest:
        problems.append("app/tools/manifest.json is out of date")
    want_reg = json.loads(json.dumps([t.tool_record() for t in tools]))
    have_reg = json.loads(json.dumps(registry_records_from_file()))
    if want_reg != have_reg:
        names_w = [r["name"] for r in want_reg]
        names_h = [r["name"] for r in have_reg]
        if names_w != names_h:
            problems.append("registry.py TOOLS block: tool names or order differ from the sources")
        else:
            diff = [w["name"] for w, h in zip(want_reg, have_reg, strict=True) if w != h]
            problems.append(f"registry.py TOOLS block is out of date for {diff}")
    return problems


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--check", action="store_true", help="exit 1 if a generated file drifted")
    args = ap.parse_args(argv)
    tools = ordered(collect(), _previous_order())
    if args.check:
        problems = drift(tools)
        for p in problems:
            print("DRIFT: " + p + " (run: python -m app.tools.build_manifest)")
        return 1 if problems else 0
    with open(MANIFEST_PATH, "wb") as fh:
        fh.write(manifest_bytes(tools))
    with open(REGISTRY_PATH, "rb") as fh:
        source = fh.read().decode("utf-8")
    new = splice_registry(source, registry_block(tools))
    with open(REGISTRY_PATH, "wb") as fh:
        fh.write(new.encode("utf-8"))
    _ruff_format(REGISTRY_PATH)
    print(f"wrote {len(tools)} tools to app/tools/manifest.json and registry.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
