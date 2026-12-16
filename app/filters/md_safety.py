"""Translated Markdown and MDX must not gain live markup (security run 2, #930 #931).

A Markdown or MDX unit is the source line's own text: links, images, autolinks and inline
HTML are written by the translation itself. A translator (or steered MT) could add raw HTML
(``<img onerror=...>``) or a ``javascript:`` link or image destination, and the customer's
docs site would render it. ``inert_added`` writes, in the translated text and outside code
spans:

  * an HTML tag, comment or declaration the source line does not have with its ``<``
    backslash-escaped (``\\<img ...>`` prints as text). A tag counts as the source's when its
    text is the same, or when it has the same name and attribute names as a source tag and no
    event handler or script address (a translated ``title=`` keeps its tag); an active-content
    tag (script, iframe, base, form...) or a submit address only as the source has it (#1365);
  * a link, image or reference destination whose scheme is not http, https or mailto and that
    the source line does not have, with the ``(`` (or the definition's ``[``) escaped, so it is
    text and not a link;
  * likewise an autolink (``<javascript:...>``) with such a scheme.

What the source line already has is kept. ``check_build`` is the export check for the
Bilingua writers: no such construct the untranslated build lacks. Every scan is linear.
"""

from __future__ import annotations

import html
import re
from bisect import bisect_right
from collections import Counter
from urllib.parse import unquote

_SAFE_SCHEMES = frozenset({"http", "https", "mailto"})
_SCHEME = re.compile(r"([a-z][a-z0-9+.\-]*):")
_CONTROL = re.compile(r"[\x00-\x20\x7f-\x9f]")
_TICKS = re.compile(r"`+")
_TAG_START = re.compile(r"<[A-Za-z/!?]")
_AUTOLINK = re.compile(r"<([A-Za-z][A-Za-z0-9+.\-]{1,31}):[^<>\x00-\x20]*>")
_REF_DEF_ANY = re.compile(r"\[(?:[^\[\]\\]|\\.){1,999}\]:[ \t]*", re.S)
_MAX_DEST = 2000
_PARA_BREAK = re.compile(r"\r?\n(?:[ \t]*\r?\n)+")
_TAG_NAME = re.compile(r"</?([A-Za-z][A-Za-z0-9:-]*)")
_ATTR = re.compile(r"""([^\s"'<>/=]+)(?:\s*=\s*("[^"]*"|'[^']*'|[^\s"'=<>`]+))?""")
_URL_ATTRS = frozenset(
    {"href", "src", "action", "formaction", "srcset", "poster", "data", "xlink:href", "background"}
)
# #1365: tags that load or run code, rebase or submit the page; a translation keeps them as
# the source has them. A link or image address may change (its scheme is still checked).
_ACTIVE_TAGS = frozenset(
    {
        "script",
        "base",
        "iframe",
        "frame",
        "frameset",
        "object",
        "embed",
        "applet",
        "form",
        "link",
        "meta",
        "style",
    }
)
_SUBMIT_ATTRS = frozenset({"action", "formaction"})


def _inline_end(s: str, at: int) -> int:
    """#1203: the end of the autolink or complete HTML tag at ``s[at]`` (a ``<``), or -1."""
    limit = len(s)
    a = _AUTOLINK.match(s, at, limit)
    if a:
        return a.end()
    if not _TAG_START.match(s, at):
        return -1
    # #1522: use the construct reader's quote-aware scan, without a length window.
    # On failure ignore ticks in the rest of this leaf, avoiding repeated suffix scans.
    end = _tag_end(s, at, limit)
    return end if end >= 0 else limit


_LEAF_START = re.compile(r" {0,3}(?:#{1,6}(?:[ \t]|$)|(?:[-+*]|\d{1,9}[.)])[ \t]|`{3}|~{3})")
_LEAF_LINE = re.compile(r" {0,3}(?:#{1,6}(?:[ \t]|$)|(?:[=*_-][ \t]*){3,}$|[-=]+[ \t]*$)")
_QUOTE_PREFIX = re.compile(r"(?:[ \t]*>)*[ \t]*")


def _leaf_parts(s: str):
    """#1523 #1557: conservative leaf-block bounds; never join ticks across blocks.
    Plain paragraph continuation lines still share their code spans. Tables are read
    row by row, and a change of block-quote depth ends the previous leaf.
    """
    start = pos = 0
    previous_single, previous_depth = False, 0
    for line in s.splitlines(keepends=True):
        prefix = _QUOTE_PREFIX.match(line)
        depth = prefix.group(0).count(">")
        body = line[prefix.end() :]
        single = not body.strip() or bool(_LEAF_LINE.match(body)) or "|" in body
        if pos > start and (
            single or previous_single or depth != previous_depth or _LEAF_START.match(body)
        ):
            yield start, pos
            start = pos
        previous_single, previous_depth = single, depth
        pos += len(line)
    if pos > start:
        yield start, pos


def _code_spans(s: str) -> list[tuple[int, int]]:
    return [
        (a + start, b + start)
        for start, end in _leaf_parts(s)
        for a, b in _leaf_code_spans(s[start:end])
    ]


def _leaf_code_spans(s: str) -> list[tuple[int, int]]:
    """(start, end) of each code span: a backtick run closed by the next run of the same
    length (CommonMark 6.1). #1203: an autolink or HTML tag that starts first wins, so a
    backtick inside it opens no span. Linear: runs are indexed by length once, and each
    ``<`` is read once (a tag at most _MAX_TAG long). #1363: a backslash-escaped backtick
    opens nothing (the rest of its run may); in a closing run a backslash is code text."""
    runs = [(m.start(), m.end()) for m in _TICKS.finditer(s)]
    if not runs:
        return []
    by_len: dict[int, list[int]] = {}
    for k, (a, b) in enumerate(runs):
        by_len.setdefault(b - a, []).append(k)
    lts = [m.start() for m in re.finditer("<", s)] if "<" in s else []
    spans, k, li, pos = [], 0, 0, 0  # pos: the text before it is read
    while k < len(runs):
        a = runs[k][0]
        while li < len(lts) and lts[li] < a:
            at = lts[li]
            li += 1
            if at < pos or _escaped(s, at):
                continue
            end = _inline_end(s, at)
            if end >= 0:
                pos = max(pos, end)
                if end > a:
                    break
        if a < pos:
            k += 1  # inside an autolink or a tag
            continue
        width = runs[k][1] - a - _escaped(s, a)
        idx = by_len.get(width) if width else None
        j = bisect_right(idx, k) if idx else 0
        if not idx or j == len(idx):
            k += 1
            continue
        q = idx[j]  # the next run of the opener's length
        spans.append((runs[k][1] - width, runs[q][1]))
        pos = runs[q][1]
        k = q + 1
    return spans


def _outside(spans: list[tuple[int, int]]):
    """A predicate: is a position outside every span (spans are sorted, disjoint)."""
    starts = [a for a, _b in spans]

    def check(pos: int) -> bool:
        i = bisect_right(starts, pos) - 1
        return i < 0 or pos >= spans[i][1]

    return check


def _destination(s: str, i: int) -> str:
    """The link destination starting at ``s[i]`` (just after ``(`` and its blanks): ``<...>``
    or a run without blanks whose parentheses balance."""
    limit = min(len(s), i + _MAX_DEST)
    if i < len(s) and s[i] == "<":
        j = i + 1
        while j < limit and s[j] not in "<>\n":
            j += 1
        return s[i + 1 : j] if j < limit and s[j] == ">" else ""
    depth, j = 0, i
    while j < limit:
        c = s[j]
        if c == "\\" and j + 1 < limit:
            j += 2
            continue
        # a bracket ends the scan too (rare in a real address), so a run of "](" stays linear
        if c.isspace() or c in "[]" or (c == ")" and depth == 0):
            break
        depth += c == "("
        depth -= c == ")"
        j += 1
    return s[i:j]


def unsafe_destination(dest: str) -> bool:
    """A destination with a scheme other than http, https or mailto, checked after entity and
    percent decoding with blanks and control characters removed (``java&#9;script:``)."""
    d = dest
    for _ in range(3):  # nested encodings
        d2 = unquote(html.unescape(d))
        if d2 == d:
            break
        d = d2
    d = _CONTROL.sub("", d).replace("\\", "").lower()
    m = _SCHEME.match(d)
    return bool(m) and m.group(1) not in _SAFE_SCHEMES


_MAX_TAG = 1000
# #1040: the attribute text of a complete open or closing tag (CommonMark 6.6)
_ATTRS_WHOLE = re.compile(
    r"""(?:\s++[^\s"'<>/=]++(?:\s*+=\s*+(?:"[^"]*+"|'[^']*+'|[^\s"'=<>`]++))?+)*+\s*+/?>"""
)


def _escaped(s: str, pos: int) -> bool:
    """#1038: is ``s[pos]`` backslash-escaped: an odd run of backslashes before it (``\\\\``
    is an escaped backslash, and what follows it is live)."""
    j = pos
    while j > 0 and s[j - 1] == "\\":
        j -= 1
    return (pos - j) % 2 == 1


def _tag_end(s: str, at: int, nl: int) -> int:
    """#1040: the end of the tag at ``s[at]`` (just after its ``>``), or -1 when it has none
    before the line end ``nl``. In an open tag a ``>`` inside a quoted attribute value does not
    end it."""
    if s[at + 1] in "!?/":
        k = s.find(">", at, nl)
        return k + 1 if k >= 0 else -1
    j, after_eq = at + 1, False
    while j < nl:
        c = s[j]
        if c == ">":
            return j + 1
        if after_eq and c in "\"'":
            k = s.find(c, j + 1, nl)
            if k < 0:
                return -1
            j, after_eq = k + 1, False
            continue
        if c == "=":
            after_eq = True
        elif not c.isspace():
            after_eq = False
        j += 1
    return -1


def _tag_key(text: str):
    """((name, attribute names, pinned values) of a complete tag or None, risky): risky when
    the tag is not complete, its attributes are not whole name[=value] pairs, it has an on*
    handler, or a URL attribute with a script address. #1365: the pinned values are every
    attribute's of an active-content tag (it must match a source tag exactly) and a form's
    submit address on any tag, so a translation cannot repoint them."""
    m = _TAG_NAME.match(text)
    if not m or not text.endswith(">") or not _ATTRS_WHOLE.fullmatch(text, m.end()):
        return None, True
    tag = m.group(1).lower()
    active = tag in _ACTIVE_TAGS
    names, pinned, risky = [], [], False
    for a in _ATTR.finditer(text, m.end(), len(text) - 1):
        name = a.group(1).lower()
        value = (a.group(2) or "").strip("\"'")
        names.append(name)
        if active or name in _SUBMIT_ATTRS:
            pinned.append((name, value))
        if name.startswith("on") or (name in _URL_ATTRS and unsafe_destination(value)):
            risky = True
    return (tag, tuple(sorted(names)), tuple(sorted(pinned))), risky


def _constructs(
    s: str, html_too: bool, raw: bool = False, multiline: bool = False
) -> list[tuple[int, str, str]]:
    """(position to escape, kind, text) of each construct of ``s`` outside code spans: kind
    "tag" (raw HTML), "dest" (a link or image destination), "def" (a reference definition's
    destination), "auto" (an autolink). #1204 ``raw``: ``s`` is inside a CommonMark HTML
    block, where backticks and backslashes are text, so every ``<`` tag counts. #1261
    ``multiline``: a tag may continue past a line end (the export check reads a paragraph)."""
    out: list[tuple[int, str, str]] = []
    outside = _outside([] if raw else _code_spans(s))
    # #1039 #1205: a reference definition may start any line, also inside a list item or a
    # block quote, and its label may span lines; any "[label]:" counts (an escaped "\[" is
    # the same text in Markdown)
    if "]:" in s:
        for m in _REF_DEF_ANY.finditer(s):
            if not _escaped(s, m.start()):
                out.append((m.start(), "def", _destination(s, _skip_blanks(s, m.end()))))
    pos = s.find("](")
    while pos >= 0:
        if outside(pos) and not _escaped(s, pos):
            out.append((pos + 1, "dest", _destination(s, _skip_blanks(s, pos + 2))))
        pos = s.find("](", pos + 2)
    if html_too:
        done = nl = -1  # the end of the last tag, and the line end at or after the current one
        multiline_failed = False
        for t in _TAG_START.finditer(s):
            at = t.start()
            if at < done or not outside(at) or (not raw and _escaped(s, at)):
                continue  # inside a tag already found (a quoted value), code, or escaped
            a = None if raw else _AUTOLINK.match(s, at, at + _MAX_TAG)
            if a:
                out.append((at, "auto", a.group(0)))
                continue
            if nl < at:
                nl = s.find("\n", at)
                nl = len(s) if nl < 0 else nl
            # the tag up to its ">", or to the line end when it has none (an unclosed tag still
            # opens raw HTML); compared whole (#1040)
            end = _tag_end(s, at, len(s)) if multiline and not multiline_failed else -1
            if multiline and end < 0:
                # One failed scan to the end is enough; subsequent starts still get
                # their line-local check. Never rescan the same unclosed suffix.
                multiline_failed = True
            if end < 0:
                end = _tag_end(s, at, nl)
            done = end if end >= 0 else nl
            out.append((at, "tag", s[at:done]))
    return out


def _skip_blanks(s: str, i: int) -> int:
    """#1039: past spaces and tabs and at most one line ending, as CommonMark allows before a
    link or definition destination."""
    n = len(s)
    while i < n and s[i] in " \t":
        i += 1
    if s.startswith("\r\n", i):
        i += 2
    elif i < n and s[i] in "\r\n":
        i += 1
    while i < n and s[i] in " \t":
        i += 1
    return i


def _live(kind: str, text: str) -> bool:
    if kind == "tag":
        return True
    if kind == "auto":
        return unsafe_destination(text[1:-1])
    return unsafe_destination(text)


def inert_added(src: str, new: str, html_too: bool = True, raw: bool = False) -> str:
    """``new`` with every live construct the source line ``src`` does not have made text
    (see the module docstring). ``html_too``: raw HTML and autolinks as well (Markdown; MDX
    escapes ``<`` itself). #1204 ``raw``: the line is inside a CommonMark HTML block, where a
    backslash escapes nothing: an added tag's ``<`` is written ``&lt;``."""
    if not new or ("<" not in new and "](" not in new and "]:" not in new):
        return new
    have = Counter(
        (kind, text)
        for _p, kind, text in _constructs(src or "", html_too, raw)
        if _live(kind, text)
    )
    sigs = Counter()
    for (kind, text), n in have.items():
        if kind == "tag":
            sigs[_tag_key(text)[0]] += n
    edits = []
    for at, kind, text in _constructs(new, html_too, raw):
        if not _live(kind, text):
            continue
        if have[(kind, text)] > 0:
            have[(kind, text)] -= 1  # the source line's own
            continue
        if kind == "tag":
            key, risky = _tag_key(text)
            if key is not None and not risky and sigs[key] > 0:
                sigs[key] -= 1  # the source's tag with a translated attribute value
                continue
        edits.append((at, raw and kind == "tag"))
    for at, entity in sorted(edits, reverse=True):
        new = new[:at] + "&lt;" + new[at + 1 :] if entity else new[:at] + "\\" + new[at:]
    return new


# #1204: CommonMark 4.6 HTML block starts (after any block quote or list marker): types 1-5
# run to their end marker, types 6 and 7 to the next blank line. Type 7 (a complete tag
# alone on its line) is taken even where it could not interrupt a paragraph (a guard that
# reads one line too many as raw HTML only checks more).
_CONTAINER = re.compile(r"(?:[ \t]*(?:>|[-+*](?=[ \t])|\d{1,9}[.)](?=[ \t])))*[ \t]*")
_BLOCK_END = (
    (
        re.compile(r"<(?:script|pre|style|textarea)(?:[\s>]|$)", re.I),
        "</(?:script|pre|style|textarea)>",
    ),
    (re.compile(r"<!--"), "-->"),
    (re.compile(r"<\?"), r"\?>"),
    (re.compile(r"<![A-Za-z]"), ">"),
    (re.compile(r"<!\[CDATA\["), r"\]\]>"),
)
_BLOCK_TAGS = (
    "address|article|aside|base|basefont|blockquote|body|caption|center|col|colgroup|dd|"
    "details|dialog|dir|div|dl|dt|fieldset|figcaption|figure|footer|form|frame|frameset|"
    "h[1-6]|head|header|hr|html|iframe|legend|li|link|main|menu|menuitem|nav|noframes|ol|"
    "optgroup|option|p|param|search|section|summary|table|tbody|td|tfoot|th|thead|title|tr|"
    "track|ul"
)
_BLOCK6 = re.compile(r"</?(?:" + _BLOCK_TAGS + r")(?:[\s/>]|$)", re.I)


def _html_block_start(line: str):
    """None, "para" (the block runs to a blank line) or the end-marker pattern of a type 1-5
    block that ``line`` starts."""
    at = _CONTAINER.match(line).end()
    if not line.startswith("<", at):
        return None
    for start, end in _BLOCK_END:
        if start.match(line, at):
            return re.compile(end, re.I)
    if _BLOCK6.match(line, at):
        return "para"
    if _TAG_START.match(line, at) and line[at + 1] not in "!?":
        end = _tag_end(line, at, min(len(line), at + _MAX_TAG))
        if end >= 0 and not line[end:].strip():
            return "para"
    return None


_LINE_ENDS = "\r\n\x0b\x0c\x1c\x1d\x1e\x85  "


def html_block_lines(lines: list[str], fenced: set | None = None) -> list[bool]:
    """#1204: for each line, whether it is inside (or starts) a CommonMark HTML block.
    #1364: fenced code is where the Markdown walk that reads the units sees it (``fenced``,
    the line indexes ``markdown_filter._iter_md`` collects; read here when not given), so a
    fence after a list marker, one closed by its container's end, or a run with an info
    string is not misread and a later HTML block's lines are not taken for code."""
    if fenced is None:
        from app.filters.markdown_filter import _iter_md

        fenced = set()
        for _unit in _iter_md([ln.rstrip(_LINE_ENDS) for ln in lines], 0, fenced=fenced):
            pass
    flags: list[bool] = []
    state = None  # None, "para", or the end marker of an open type 1-5 block
    for i, line in enumerate(lines):
        if state is None:
            if i in fenced:
                flags.append(False)  # code is text, never an HTML block
                continue
            if not line.strip():
                flags.append(False)
                continue
            kind = _html_block_start(line)
            flags.append(kind is not None)
            if kind == "para" or kind is None:
                state = kind
            else:
                at = _CONTAINER.match(line).end()
                state = None if kind.search(line, at + 2) else kind
        elif state == "para":
            blank = not line.strip()
            flags.append(not blank)
            state = None if blank else state
        else:
            flags.append(True)
            if state.search(line):
                state = None
    return flags


def _live_doc(doc: str, html_too: bool) -> set:
    """The live constructs of a whole document, paragraph by paragraph (#1039), lines inside an
    HTML block read as raw HTML (#1204) and tags read across line ends (#1261)."""
    lines = doc.splitlines(keepends=True)
    raw = html_block_lines(lines) if html_too else [False] * len(lines)
    found: set = set()
    k = 0
    while k < len(lines):
        if not lines[k].strip():
            k += 1
            continue
        j = k + 1  # one run of lines with the same raw flag and no blank line
        while j < len(lines) and raw[j] == raw[k] and lines[j].strip():
            j += 1
        part = "".join(lines[k:j])
        found.update(
            (kind, text)
            for _p, kind, text in _constructs(part, html_too, raw[k], multiline=True)
            if _live(kind, text)
        )
        k = j
    return found


_CODE_OPEN = re.compile(r"<(script|style)(?=[\s/>]|$)", re.I)
_CODE_CLOSE = re.compile(r"</(script|style)\s*>", re.I)


def _code_elements(doc: str) -> Counter:
    """#1365 hardening: the text of every script and style element in ``doc``, from its
    opening tag to its closing one (or the end of the document, where an unclosed one runs),
    over line ends. Linear: each opening tag finds its closing tag by bisecting the closing
    positions."""
    if "<" not in doc:
        return Counter()
    closes: dict[str, list[tuple[int, int]]] = {"script": [], "style": []}
    for m in _CODE_CLOSE.finditer(doc):
        closes[m.group(1).lower()].append((m.start(), m.end()))
    out: Counter = Counter()
    pos = 0
    for m in _CODE_OPEN.finditer(doc):
        if m.start() < pos:
            continue  # inside the element found last
        ends = closes[m.group(1).lower()]
        i = bisect_right(ends, (m.end(), -1))
        end = ends[i][1] if i < len(ends) else len(doc)
        out[doc[m.start() : end]] += 1
        pos = end
    return out


def check_build(before: str, after: str, html_too: bool = True) -> None:
    """Refuse a build with a live construct (raw HTML, a script link) that the build without
    translations does not have, paragraph by paragraph (#1039: a destination or a reference
    definition may follow a line break). #1365 hardening: nor a script or style element whose
    content (a multi-line block's body too) the source does not have."""
    if html_too and _code_elements(after) - _code_elements(before):
        from app.filters.html_guard import UnsafeMarkupRefused

        raise UnsafeMarkupRefused(
            "This file cannot be exported safely: a translation changes the content of a "
            "script or style element (that content is code, never text to translate). "
            "Restore the source text of those segments and export again."
        )
    have = _live_doc(before, html_too)
    sigs = {_tag_key(text)[0] for kind, text in have if kind == "tag"}
    for kind, text in _live_doc(after, html_too) - have:
        if kind == "tag":
            key, risky = _tag_key(text)
            if key is not None and not risky and key in sigs:
                continue
        from app.filters.html_guard import UnsafeMarkupRefused

        raise UnsafeMarkupRefused(
            "This file cannot be exported safely: a translation adds raw HTML or a link to a "
            "script (a javascript: or data: address) that the source does not have. Check the "
            "segments that contain '<' or links and export again."
        )


_SCRIPT_SCHEMES = frozenset({"javascript", "vbscript", "livescript"})
_DATA_URL = re.compile(r"data:[^\s,]*,", re.I)
_URL_EDGE = "".join(chr(c) for c in range(0x21))


def _script_url(value: str) -> bool:
    """#1260: a whole value a browser would follow as a script address (javascript:,
    vbscript:, data:...,), after entity and percent decoding, the blanks and control
    characters a URL parser drops at the ends, and tabs and line breaks inside."""
    d = value
    for _ in range(3):
        d2 = unquote(html.unescape(d))
        if d2 == d:
            break
        d = d2
    d = d.strip(_URL_EDGE).replace("\t", "").replace("\n", "").replace("\r", "")
    m = _SCHEME.match(d.lower())
    if not m:
        return False
    return m.group(1) in _SCRIPT_SCHEMES or bool(_DATA_URL.match(d))


def inert_field(src: str, new, markdown: bool) -> str:
    """A whole CMS field value a connector writes back (#938): markup the source value lacks
    is written as text (``escape_added_markup``), and in a markdown field a link or image
    destination the source lacks whose scheme is not http, https or mailto is escaped. #1260:
    a value that is itself a script address the source value is not keeps the source value."""
    from app.filters.html_filter import escape_added_markup

    if _script_url(str(new)) and not _script_url(src or ""):
        return src or ""
    val = escape_added_markup(src or "", str(new))
    return inert_added(src or "", val, html_too=False) if markdown else val
