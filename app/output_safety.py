"""Output boundaries for untrusted text; no database or network dependencies."""

import re
from urllib.parse import urlsplit


class InvalidOutputURL(ValueError):
    """A stored URL is not safe to expose as an external link."""


class _GuardedCSVText(str):
    """Remember an in-process guard until the final writer; serialized text is ordinary."""


def csv_safe_cell(value):
    """Keep spreadsheet applications from interpreting exported text as a formula."""
    if isinstance(value, _GuardedCSVText):
        return value
    if not isinstance(value, str):
        return value
    # #1629: quoting a later column is not enough when a reader uses another
    # delimiter. Protect the potential new cell's formula trigger too.
    value = _split_guard(value, add=True)
    if _lead_guarded(value):
        return _GuardedCSVText("'" + value)
    return _GuardedCSVText(value)


def csv_guard_splits(value):
    """#1554: only the #1629 guard after internal list separators (for a writer that already
    guards the cell's start, as the Bilingua engine does)."""
    if isinstance(value, _GuardedCSVText) or not isinstance(value, str):
        return value
    return _GuardedCSVText(_split_guard(value, add=True))


def _lead_guarded(value: str) -> bool:
    return value.startswith(("'", "\t", "\r", "\n")) or value.lstrip().startswith(
        ("=", "+", "-", "@", "\uff1d", "\uff0b", "\uff0d", "\uff20")
    )


# #1421: a spreadsheet whose regional list separator is not the file's delimiter splits an
# unquoted field at it, and the piece after it starts a formula
_SPLIT_FORMULA = re.compile(r"[;,\t|][ \t]*")
_FORMULA_TRIGGERS = frozenset("=+-@\uff1d\uff0b\uff0d\uff20")


def _split_points(value: str):
    """(start, apostrophes) after each list separator run whose next text is a formula
    trigger, after any apostrophes. Linear: separator runs are consumed whole."""
    n = len(value)
    for m in _SPLIT_FORMULA.finditer(value):
        e = k = m.end()
        while k < n and value[k] == "'":
            k += 1
        if k < n and value[k] in _FORMULA_TRIGGERS:
            yield e, k - e


def _split_guard(value: str, add: bool) -> str:
    """#1629: one apostrophe more (``add``) or less at each split point, so a literal
    apostrophe there survives csv_original_cell, as at the start of a cell."""
    out, pos = [], 0
    for at, quotes in _split_points(value):
        if add:
            out += [value[pos:at], "'"]
            pos = at
        elif quotes:
            out.append(value[pos:at])
            pos = at + 1
    return "".join(out) + value[pos:] if out else value


def csv_needs_quotes(value) -> bool:
    """#1421: a field to write quoted whatever the delimiter: it holds a list separator
    (``;`` ``,`` tab ``|``) followed by a formula trigger (``Hallo;=1+1``), also behind the
    #1629 apostrophe guard."""
    return isinstance(value, str) and next(_split_points(value), None) is not None


def csv_original_cell(value):
    """Strip exactly one export guard at the start and at each #1629 split point, including
    the guard on a literal apostrophe."""
    if not isinstance(value, str):
        return value
    if value.startswith("'") and _lead_guarded(value[1:]):
        value = value[1:]
    return _split_guard(value, add=False)


def xlsx_text_cell(cell, value):
    """Preserve literal text, including leading equals, without changing its content."""
    cell.value = value
    if isinstance(value, str):
        cell.data_type = "s"
    return cell


def safe_http_url(value):
    """Return only absolute HTTP(S) URLs, or an empty string for unsafe stored values."""
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if any(ord(c) < 32 for c in value):
        return ""
    if not value.lower().startswith(("http://", "https://")):
        return ""
    try:
        parsed = urlsplit(value)
        if parsed.hostname and not any(c.isspace() for c in parsed.netloc):
            _port = parsed.port  # reject malformed ports as well as malformed hosts
            return value
    except ValueError:
        pass
    return ""
