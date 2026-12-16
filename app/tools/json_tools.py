"""JSON tool files: a tool with no logic of its own, declared without Python.

A JSON tool is a file `app/tools/<name>.tool.json` that calls ONE of this install's
own `/api` routes. Per decision D1 these files ship in the repo and are reviewed
like code; nothing is uploaded on an install. The format is documented by
app/tools/tool.schema.json and enforced here, field by field, with the standard
library only (no jsonschema dependency, decision D3):

    {
      "name": "glossary_term",
      "family": "assets",
      "summary": "...", "guidance": "...",          (guidance optional)
      "tier": "read", "scope": "docs",
      "feature_gate": null, "pins": [],             (optional)
      "input_schema": {"type": "object", "properties": {...}, "required": [...]},
      "binding": {
        "kind": "http",
        "method": "GET",
        "path": "/api/glossaries/{glossary_id}/terms",
        "query": ["q"],                             (GET/DELETE: query only)
        "body": []                                  (POST/PUT/PATCH: body fields)
      }
    }

Rules, each a refusal with the file and field named:
  * the path is a relative `/api/...` template: never a scheme, a host, `..`, `//`,
    a query string or a fragment, so a JSON tool can reach this install only;
  * every `{placeholder}` is an input property typed string or integer, and is
    sent percent-encoded as ONE path segment (build_request), so an argument can
    never add a segment;
  * every input property is used exactly once (path, query or body): nothing the
    model sends is silently dropped, nothing is sent twice;
  * the tool's `routes` are DERIVED from the binding, never written by hand, so the
    MCP accounting (verify_mcp_parity: NEVER_COVER, SPEND_ROUTES, tier rules) judges
    exactly the request the tool makes;
  * the tier is read or write: spend and destructive tools stay in Python.

Documented in: docs/architecture/tools.md
"""

from __future__ import annotations

import json
import os
import re
from urllib.parse import quote

from app.tools.locos_tool import ToolDef

SUFFIX = ".tool.json"

_TOP_KEYS_REQUIRED = {"name", "family", "summary", "tier", "scope", "input_schema", "binding"}
_TOP_KEYS_OPTIONAL = {
    "$schema",
    "guidance",
    "feature_gate",
    "pins",
    "title",
    "output_schema",
    "examples",
}
#: Every key a tool file may carry (server.py re-validates manifest entries with them).
FILE_KEYS: frozenset = frozenset(_TOP_KEYS_REQUIRED | _TOP_KEYS_OPTIONAL)
_BINDING_KEYS = {"kind", "method", "path", "query", "body"}
#: Phase 1 fence: a JSON tool has no code, so it cannot carry the two-phase spend
#: contract or a destructive tool's review; those stay in Python.
JSON_TIERS: tuple[str, ...] = ("read", "write")
_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
_NO_BODY = ("GET", "DELETE")
_SEGMENT_RE = re.compile(r"^(?:[A-Za-z0-9_.-]+|\{[a-z_][a-z0-9_]*\})$")
_PLACEHOLDER_RE = re.compile(r"\{([a-z_][a-z0-9_]*)\}")


class JsonToolError(ValueError):
    """A JSON tool file that breaks the format. The message names file and field."""


def _fail(where: str, msg: str):
    raise JsonToolError(f"{where}: {msg}")


def _check_path(where: str, path) -> list[str]:
    if not isinstance(path, str) or not path.startswith("/api/"):
        _fail(where, "binding.path must start with /api/ (this install's own routes only)")
    if any(c in path for c in "?#\\ %") or "//" in path or "://" in path:
        _fail(where, "binding.path is a bare path template: no query, fragment, %, space or //")
    segments = path.split("/")[1:]
    for seg in segments:
        if seg in ("", ".", "..") or not _SEGMENT_RE.match(seg):
            _fail(where, f"binding.path segment {seg!r} is not a plain name or one {{placeholder}}")
    return _PLACEHOLDER_RE.findall(path)


def tool_from_json(data, where: str) -> ToolDef:
    """Validate one parsed JSON tool and return its ToolDef."""
    if not isinstance(data, dict):
        _fail(where, "a tool file holds one JSON object")
    missing = sorted(_TOP_KEYS_REQUIRED - set(data))
    unknown = sorted(set(data) - _TOP_KEYS_REQUIRED - _TOP_KEYS_OPTIONAL)
    if missing:
        _fail(where, f"missing {missing}")
    if unknown:
        _fail(where, f"unknown keys {unknown}")
    for key in ("name", "family", "summary", "tier", "scope"):
        if not isinstance(data[key], str) or not data[key].strip():
            _fail(where, f"{key} must be a non-empty string")
    if data["tier"] not in JSON_TIERS:
        _fail(
            where,
            f"tier {data['tier']!r}: a JSON tool is {' or '.join(JSON_TIERS)} only; spend and "
            "destructive tools are written in Python, where the plan/confirm contract lives",
        )
    if data.get("guidance") is not None and not isinstance(data["guidance"], str):
        _fail(where, "guidance must be a string")
    gate = data.get("feature_gate")
    if gate is not None and not isinstance(gate, str):
        _fail(where, "feature_gate must be a string or null")
    pins = data.get("pins", [])
    if not isinstance(pins, list) or not all(isinstance(p, str) for p in pins):
        _fail(where, "pins must be a list of strings")

    schema = data["input_schema"]
    if not isinstance(schema, dict) or schema.get("type") != "object":
        _fail(where, "input_schema must be a JSON Schema object")
    props = schema.get("properties", {})
    if not isinstance(props, dict):
        _fail(where, "input_schema.properties must be an object")
    required = schema.get("required", [])
    if not isinstance(required, list) or not set(required) <= set(props):
        _fail(where, "input_schema.required must list declared properties")

    binding = data["binding"]
    if not isinstance(binding, dict):
        _fail(where, "binding must be an object")
    if sorted(set(binding) - _BINDING_KEYS):
        _fail(where, f"unknown binding keys {sorted(set(binding) - _BINDING_KEYS)}")
    if binding.get("kind") != "http":
        _fail(where, 'binding.kind must be "http" (the only kind in phase 1)')
    method = binding.get("method")
    if method not in _METHODS:
        _fail(where, f"binding.method must be one of {list(_METHODS)}")
    placeholders = _check_path(where, binding.get("path"))
    query = binding.get("query", [])
    body = binding.get("body", [])
    for label, names in (("query", query), ("body", body)):
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            _fail(where, f"binding.{label} must be a list of input property names")
    if method in _NO_BODY and body:
        _fail(where, f"a {method} request carries no body")

    used = placeholders + query + body
    dupes = sorted({n for n in used if used.count(n) > 1})
    if dupes:
        _fail(where, f"input properties used more than once: {dupes}")
    unknown_used = sorted(set(used) - set(props))
    if unknown_used:
        _fail(where, f"binding names properties the schema does not declare: {unknown_used}")
    unused = sorted(set(props) - set(used))
    if unused:
        _fail(where, f"input properties the request never sends: {unused}")
    for ph in placeholders:
        if props[ph].get("type") not in ("string", "integer"):
            _fail(where, f"path placeholder {ph!r} must be a string or integer property")
        if ph not in required:
            _fail(where, f"path placeholder {ph!r} must be required")

    clean_binding = {
        "kind": "http",
        "method": method,
        "path": binding["path"],
        "query": list(query),
        "body": list(body),
    }
    return ToolDef(
        name=data["name"],
        family=data["family"],
        summary=data["summary"],
        tier=data["tier"],
        scope=data["scope"],
        routes=((method, binding["path"]),),
        input_schema=schema,
        feature_gate=gate,
        pins=tuple(pins),
        title=data.get("title"),
        guidance=data.get("guidance"),
        output_schema=data.get("output_schema"),
        examples=tuple(data.get("examples", [])),
        source={"kind": "json", "file": where},
        binding=clean_binding,
    )


def load_dir(directory: str, rel_to: str | None = None) -> list[ToolDef]:
    """Every `*.tool.json` in `directory`, sorted by file name.

    `rel_to` makes each tool's source path relative (the manifest records repo
    paths with forward slashes, the same on every machine)."""
    out = []
    if not os.path.isdir(directory):
        return out
    for fname in sorted(os.listdir(directory)):
        if not fname.endswith(SUFFIX):
            continue
        full = os.path.join(directory, fname)
        where = os.path.relpath(full, rel_to).replace(os.sep, "/") if rel_to else fname
        with open(full, "rb") as fh:
            try:
                data = json.loads(fh.read().decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise JsonToolError(f"{where}: not valid UTF-8 JSON ({exc})") from exc
        tool = tool_from_json(data, where)
        if fname != tool.name + SUFFIX:
            _fail(where, f"the file must be named {tool.name}{SUFFIX}")
        out.append(tool)
    return out


def build_request(binding: dict, args: dict) -> tuple[str, str, dict | None, dict | None]:
    """(method, path, query params, JSON body) for one call of a JSON tool.

    Path values are percent-encoded with NO safe characters, so `../x` or `a/b`
    becomes one literal segment. Absent optional arguments are left out."""
    path = binding["path"]
    for ph in _PLACEHOLDER_RE.findall(path):
        if args.get(ph) is None:
            raise ValueError(f"missing path argument {ph!r}")
        value = str(args[ph])
        # quote() leaves dots alone and httpx removes dot segments, so "..", "." or ""
        # would send the request to a route other than the one the accounting judged.
        if value in ("", ".", ".."):
            raise ValueError(f"path argument {ph!r} must not be empty, '.' or '..'")
        path = path.replace("{" + ph + "}", quote(value, safe=""), 1)
    params = {n: args[n] for n in binding.get("query", []) if args.get(n) is not None}
    body = {n: args[n] for n in binding.get("body", []) if n in args and args[n] is not None}
    method = binding["method"]
    return (
        method,
        path,
        params or None,
        (body if method not in _NO_BODY else None),
    )
