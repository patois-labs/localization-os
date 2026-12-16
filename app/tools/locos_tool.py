"""@locos_tool: the one way to declare a Localization OS tool in Python.

Shaped like LangChain's `@tool` (copy the pattern, add no dependency):

    LangChain                        Localization OS
    ---------                        ---------------
    @tool                            @locos_tool(family=..., tier=..., scope=...)
    name from the function           the same (or name=...)
    description from the docstring   summary = the docstring's first paragraph,
                                     guidance = the rest (or summary=... / guidance=...)
    schema from the type hints       the same (or input_schema={...}, a JSON Schema dict)
    parse_docstring=True             always on: an `Args:` section describes the inputs
    hidden runtime parameter         a parameter annotated `ToolContext` never reaches
                                     the model's schema

What LangChain has no word for, because it is OUR contract, is passed as decorator
arguments: the safety `tier`, the API-key `scope`, the `/api` `routes` the tool may
call (the MCP accounting law), the `feature_gate` and the summary `pins`.

The decorator only RECORDS: it returns the function unchanged and never wraps a
call (the dispatcher does that, phase 2). Recording is all the manifest builder
(app/tools/build_manifest.py) needs to write app/tools/manifest.json, the single
checked-in catalog the parity checks read.

Standard library only (see app/tools/__init__.py).

Documented in: docs/architecture/tools.md
"""

from __future__ import annotations

import inspect
import os
import re
import types
import typing
from dataclasses import dataclass, field

#: The fields of integrations/mcp-server/registry.py's `Tool`, in its order. A
#: manifest entry carries exactly these first, so the generated registry block and
#: every guard that reads registry.TOOLS see the same records as before.
TOOL_FIELDS: tuple[str, ...] = (
    "name",
    "family",
    "summary",
    "tier",
    "scope",
    "routes",
    "input_schema",
    "feature_gate",
    "pins",
)

#: What the manifest records beyond a registry Tool. Optional everywhere, and not
#: shown to MCP clients in phase 1 (titles, hints and output schemas still come from
#: tool_meta.py); phase 3 folds them into the generated formats.
EXTRA_FIELDS: tuple[str, ...] = ("title", "guidance", "output_schema", "examples")

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class ToolContext:
    """The hidden runtime parameter (LangChain's ToolRuntime / InjectedToolArg).

    A tool parameter annotated `ToolContext` is left out of the model's input
    schema: the caller's org/customer ring, token scope and trace parent are passed
    by the dispatcher, never chosen by the model. Phase 1 only reserves the name and
    keeps it out of schemas; the shared dispatcher (phase 2) fills it in.
    """


@dataclass(frozen=True)
class ToolDef:
    """One declared tool, from a decorator or a JSON tool file."""

    name: str
    family: str
    summary: str
    tier: str
    scope: str
    routes: tuple[tuple[str, str], ...]
    input_schema: dict
    feature_gate: str | None = None
    pins: tuple[str, ...] = ()
    title: str | None = None
    guidance: str | None = None
    output_schema: dict | None = None
    examples: tuple = ()
    #: {"kind": "python", "file": ..., "function": ...} or {"kind": "json", "file": ...},
    #: file paths relative to the repo root with forward slashes
    source: dict = field(default_factory=dict)
    #: JSON tools only: how input fields map onto the one /api request (json_tools.py).
    binding: dict | None = None
    #: The Python handler. Not part of the manifest, never compared.
    fn: object = field(default=None, compare=False, repr=False)

    def tool_record(self) -> dict:
        """The registry.Tool fields, in registry order."""
        return {f: getattr(self, f) for f in TOOL_FIELDS}

    def manifest_entry(self) -> dict:
        """This tool as manifest.json writes it: plain JSON values, fixed key order."""
        entry = {
            "name": self.name,
            "family": self.family,
            "summary": self.summary,
            "tier": self.tier,
            "scope": self.scope,
            "routes": [list(r) for r in self.routes],
            "input_schema": self.input_schema,
            "feature_gate": self.feature_gate,
            "pins": list(self.pins),
            "title": self.title,
            "guidance": self.guidance,
            "output_schema": self.output_schema,
            "examples": list(self.examples),
            "source": dict(self.source),
        }
        if self.binding is not None:
            entry["binding"] = self.binding
        return entry


#: name -> ToolDef, in declaration order. Filled at import time by the decorator.
_REGISTRY: dict[str, ToolDef] = {}


def registered() -> list[ToolDef]:
    """Every tool declared with @locos_tool so far, in declaration order."""
    return list(_REGISTRY.values())


def handlers() -> dict:
    """name -> handler for every decorated tool."""
    return {d.name: d.fn for d in _REGISTRY.values()}


def _clear_for_tests() -> None:
    _REGISTRY.clear()


# --------------------------------------------------------------------------- docstrings
_SECTION_RE = re.compile(r"^(Args|Arguments|Parameters|Returns|Raises|Yields|Examples?):\s*$")
_ARG_RE = re.compile(r"^(\*{0,2}[A-Za-z_][A-Za-z0-9_]*)(?:\s*\([^)]*\))?:\s*(.*)$")


def _collapse(text: str) -> str:
    return " ".join(text.split())


def parse_docstring(doc: str | None) -> tuple[str, str | None, dict[str, str]]:
    """(summary, guidance, {arg: description}) from a Google-style docstring.

    summary  = the first paragraph, whitespace collapsed to single spaces;
    guidance = every later paragraph outside a section, each collapsed, joined by a
               blank line (None when there is none);
    args     = the `Args:` section, one `name: description` per argument, with
               indented continuation lines folded in.
    """
    if not doc or not doc.strip():
        return "", None, {}
    lines = inspect.cleandoc(doc).splitlines()
    paragraphs: list[list[str]] = []
    args: dict[str, str] = {}
    section: str | None = None
    current_arg: str | None = None
    arg_indent = 0
    buf: list[str] = []

    def flush() -> None:
        if buf:
            paragraphs.append(list(buf))
            buf.clear()

    for raw in lines:
        line = raw.rstrip()
        indented = raw[:1] in (" ", "\t")
        if not indented and _SECTION_RE.match(line):
            flush()
            section = _SECTION_RE.match(line).group(1)
            current_arg = None
            continue
        if section is not None:
            if not line:
                continue  # a blank line inside a section keeps the section open
            if not indented:
                section = None  # back at the left margin: prose again
            else:
                if section in ("Args", "Arguments", "Parameters"):
                    indent = len(raw) - len(raw.lstrip())
                    stripped = line.strip()
                    am = _ARG_RE.match(stripped)
                    if am and (current_arg is None or indent <= arg_indent):
                        current_arg = am.group(1).lstrip("*")
                        arg_indent = indent
                        args[current_arg] = am.group(2)
                    elif current_arg is not None:
                        args[current_arg] = args[current_arg] + " " + stripped
                # Returns/Raises/Examples bodies are not summary or guidance.
                continue
        if not line:
            flush()
        else:
            buf.append(line)
    flush()
    if not paragraphs:
        return "", None, {k: _collapse(v) for k, v in args.items()}
    summary = _collapse(" ".join(paragraphs[0]))
    rest = [_collapse(" ".join(p)) for p in paragraphs[1:]]
    guidance = "\n\n".join(rest) if rest else None
    return summary, guidance, {k: _collapse(v) for k, v in args.items()}


# --------------------------------------------------------------------------- schemas
_SCALARS = {str: "string", int: "integer", float: "number", bool: "boolean"}


def _json_type(tp, where: str) -> dict:
    """A JSON Schema fragment for one annotation (no description)."""
    origin = typing.get_origin(tp)
    if origin is typing.Annotated:
        return _json_type(typing.get_args(tp)[0], where)
    if origin in (typing.Union, types.UnionType):
        members = [a for a in typing.get_args(tp) if a is not type(None)]
        if len(members) != 1:
            raise TypeError(f"{where}: a union of several types has no single JSON type")
        return _json_type(members[0], where)
    if origin is typing.Literal:
        values = list(typing.get_args(tp))
        kinds = {type(v) for v in values}
        if len(kinds) != 1 or next(iter(kinds)) not in _SCALARS:
            raise TypeError(f"{where}: Literal values must all be one scalar type")
        return {"type": _SCALARS[next(iter(kinds))], "enum": values}
    if tp in _SCALARS:
        return {"type": _SCALARS[tp]}
    if tp is dict or origin is dict:
        return {"type": "object"}
    if tp in (list, tuple) or origin in (list, tuple):
        args = [a for a in typing.get_args(tp) if a is not Ellipsis]
        out: dict = {"type": "array"}
        if args:
            out["items"] = _json_type(args[0], where)
        return out
    raise TypeError(f"{where}: no JSON Schema type for annotation {tp!r}")


def _annotated_description(tp) -> str | None:
    if typing.get_origin(tp) is typing.Annotated:
        for meta in typing.get_args(tp)[1:]:
            if isinstance(meta, str):
                return meta
    return None


def _is_context(tp) -> bool:
    """True for ToolContext, Annotated[ToolContext, ...] and ToolContext | None."""
    if typing.get_origin(tp) is typing.Annotated:
        tp = typing.get_args(tp)[0]
    if typing.get_origin(tp) in (typing.Union, types.UnionType):
        members = [a for a in typing.get_args(tp) if a is not type(None)]
        return len(members) == 1 and _is_context(members[0])
    return tp is ToolContext


#: The repository root (app/tools/locos_tool.py -> up three), for repo-relative paths.
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _source_file(fn) -> str:
    """The file that declares `fn`, relative to the repo, with forward slashes, so the
    manifest is the same on every machine and whatever name the module was imported
    under."""
    path = inspect.getsourcefile(fn) or ""
    try:
        rel = os.path.relpath(os.path.abspath(path), _REPO_ROOT)
    except ValueError:  # another drive on Windows
        rel = path
    return rel.replace(os.sep, "/")


def schema_from_signature(fn, arg_docs: dict[str, str]) -> dict:
    """The input schema derived from `fn`'s type hints, as LangChain's @tool does.

    Every parameter needs a type and a description (an `Annotated[T, "..."]` string
    or the docstring's `Args:` entry), the registry's rule for every property. A
    parameter without a default is required. `ToolContext` parameters are skipped.
    """
    where = getattr(fn, "__name__", "tool")
    hints = typing.get_type_hints(fn, include_extras=True)
    props: dict = {}
    required: list[str] = []
    for p in inspect.signature(fn).parameters.values():
        if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            raise TypeError(f"{where}: *args/**kwargs cannot be described to a model")
        if p.name not in hints:
            raise TypeError(f"{where}: parameter {p.name!r} has no type annotation")
        tp = hints[p.name]
        if _is_context(tp):
            continue
        prop = _json_type(tp, f"{where}.{p.name}")
        desc = _annotated_description(tp) or arg_docs.get(p.name)
        if not desc:
            raise TypeError(
                f"{where}: parameter {p.name!r} has no description (use Annotated[T, '...'] "
                "or an Args: entry in the docstring)"
            )
        prop["description"] = desc
        props[p.name] = prop
        if p.default is inspect.Parameter.empty:
            required.append(p.name)
    return {"type": "object", "properties": props, "required": required}


# --------------------------------------------------------------------------- decorator
def _check_routes(routes, where: str) -> tuple[tuple[str, str], ...]:
    out = []
    for r in routes:
        if not (
            isinstance(r, (tuple, list)) and len(r) == 2 and all(isinstance(x, str) for x in r)
        ):
            raise TypeError(f"{where}: each route is a (METHOD, path) pair of strings, got {r!r}")
        out.append((r[0], r[1]))
    return tuple(out)


def locos_tool(
    name: str | None = None,
    *,
    family: str,
    tier: str,
    scope: str,
    routes=(),
    summary: str | None = None,
    guidance: str | None = None,
    input_schema: dict | None = None,
    feature_gate: str | None = None,
    pins=(),
    title: str | None = None,
    output_schema: dict | None = None,
    examples=(),
):
    """Declare the decorated function as a tool. Returns the function unchanged.

    Vocabulary (family, tier, scope, gates, route rules) is validated by the parity
    guards against the registry's own tables, not here: this module stays a recorder
    with no copy of those tables to drift.
    """

    def wrap(fn):
        tool_name = name or fn.__name__
        where = f"@locos_tool {tool_name}"
        if not _NAME_RE.match(tool_name):
            raise ValueError(f"{where}: a tool name is lowercase snake_case, at most 64 chars")
        if tool_name in _REGISTRY:
            prev = _REGISTRY[tool_name].source
            if prev.get("kind") != "python" or (prev.get("file"), prev.get("function")) != (
                _source_file(fn),
                fn.__name__,
            ):
                raise ValueError(f"{where}: declared twice")
            # The same function in the same file declared again: the module was imported
            # again (tests load server.py under several names). The newest import wins, so
            # handlers() returns the functions of the module being built.
            del _REGISTRY[tool_name]
        doc_summary, doc_guidance, arg_docs = parse_docstring(fn.__doc__)
        # An explicit summary means the docstring is developer notes: it is not read
        # for the model at all (the migrated MCP tools work this way).
        if summary is not None:
            the_summary, the_guidance = summary, guidance
        else:
            the_summary = doc_summary
            the_guidance = guidance if guidance is not None else doc_guidance
        if not isinstance(the_summary, str) or not the_summary.strip():
            raise ValueError(f"{where}: needs a summary (summary=... or a docstring)")
        schema = input_schema if input_schema is not None else schema_from_signature(fn, arg_docs)
        if not isinstance(schema, dict) or schema.get("type") != "object":
            raise TypeError(f"{where}: input_schema must be a JSON Schema object")
        if not all(isinstance(p, str) for p in pins):
            raise TypeError(f"{where}: pins are strings")
        _REGISTRY[tool_name] = ToolDef(
            name=tool_name,
            family=family,
            summary=the_summary,
            tier=tier,
            scope=scope,
            routes=_check_routes(routes, where),
            input_schema=schema,
            feature_gate=feature_gate,
            pins=tuple(pins),
            title=title,
            guidance=the_guidance,
            output_schema=output_schema,
            examples=tuple(examples),
            source={"kind": "python", "file": _source_file(fn), "function": fn.__name__},
            fn=fn,
        )
        return fn

    return wrap
