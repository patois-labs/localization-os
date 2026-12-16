"""AsciiDoc filter (.adoc, .asciidoc, .asc).

A line-grammar walk over the source (no Asciidoctor dependency, nothing is ever
executed or followed). Translatable units:

  - paragraphs (consecutive lines joined into one unit), admonition paragraphs
    (``NOTE:`` .. ``WARNING:`` label kept outside the unit), list items (``*``, ``-``,
    ``.``, ``1.``, ``a.``, ``i)``, callouts ``<1>``, checklist ``[x]``), description
    list terms and descriptions (``::``, ``:::``, ``::::``, ``;;``)
  - section titles (``=`` / ``#`` markers, symmetric trailing markers kept), two-line
    (setext) titles, block titles (``.Title``)
  - table cells of ``|===`` and nested ``!===`` tables (cell specifiers such as ``2+^.^a``
    stay outside the unit; a literal ``l`` cell is skipped)

Never translated, kept byte for byte: listing ``----``, literal ``....``, passthrough
``++++``, comment ``////`` and fenced ```````` blocks; blocks and paragraphs styled
``[source]``, ``[listing]``, ``[literal]``, ``[pass]``, ``[comment]``, ``[stem]`` (and
diagram styles); indented literal paragraphs; line comments ``//``; attribute entries
``:name: value`` (with `` \\`` continuation lines; #733: except the values of the
header's ``:description:`` and ``:keywords:``, which Asciidoctor writes to the HTML
``<meta>`` tags: they are units appended after every body unit, written back on one line)
and the document header's author and revision lines; block attribute lines ``[...]``;
block macros ``image::`` etc.;
preprocessor directives ``include::``, ``ifdef::``, ``ifndef::``, ``ifeval::``,
``endif::`` (an include is never followed: the line is kept as is); breaks; CSV/DSV
tables (``,===``, ``:===``, ``format=csv``).

Inline syntax becomes protected tokens from the shared ``services/segment`` scheme:
attribute references ``{name}``, inline anchors, passthroughs and monospace code are
point tokens ``⟦xN⟧``; formatting marks (``*bold*``, ``__it__``, ``#mark#``, ``^sup^``,
``~sub~``, ``[.role]#x#``) and link/xref/footnote macros with link text are paired
``⟦gN⟧text⟦/gN⟧`` so the text is translated and the markup is not; ``image:``, ``kbd:``,
``btn:``, ``menu:`` and bare URLs are point tokens; a hard line break `` +`` is a point
token. A constrained mark (`` `code` ``, ``*b*``, ``_i_``, ``#m#``, ``+p+``) that a translation
glues to a word character (Japanese, Chinese) is written in its doubled, unconstrained
form on build (#695); a URL link glued to a character Asciidoctor does not accept before
it is written as a ``link:`` macro (#698). parse() and build() walk the same slots in the
same order; build()
re-derives each slot's token map from the original, so nothing but the translated spans
changes.

Encoding: AsciiDoc is UTF-8 (a UTF-8 BOM is kept); the #509 shared decode applies.
``build_localized`` sets the document's ``:lang:`` attribute to the target language.

Spec: https://docs.asciidoctor.org/asciidoc/latest/.
"""

import re
import unicodedata
from bisect import bisect_left

from app.filters.base import (
    EmptyDocumentError,
    Filter,
    ParseResult,
    TextUnit,
    check_segment_cap,
    check_unit_texts,
    decode_text_lossless,
    encode_text_lossless,
    fold_breaks,
    note_source_encoding,
    read_text_upload,
    register,
)
from app.filters.token_lit import code_tokens
from app.services.segment import ph_close, ph_open, ph_point, strip_placeholders

_BOM = b"\xef\xbb\xbf"
_LINE_RE = re.compile(r"([^\r\n]*)(\r\n|\r|\n|$)")
_NEWLINE_RE = re.compile(r"\r\n|\r|\n")

# --- block grammar ------------------------------------------------------------------
_VERBATIM_DELIM = re.compile(r"(-{4,}|\.{4,}|\+{4,}|/{4,})")
_FENCE_OPEN = re.compile(r"```[\w+#.-]*")
_COMPOUND_DELIM = re.compile(r"(={4,}|\*{4,}|_{4,}|--)")
_TABLE_DELIM = re.compile(r"([|!,:])={3,}")
_PREPROC = re.compile(r"\\?(?:include|ifdef|ifndef|ifeval|endif)::")
_ATTR_ENTRY = re.compile(r":!?[A-Za-z0-9_][A-Za-z0-9_-]*!?:(?:[ \t]|$)")
_BLOCK_ATTR = re.compile(r"\[.*\]")
_BLOCK_MACRO = re.compile(r"[a-z][\w-]*::[^\s\[]*\[.*\]")
_BREAK = re.compile(r"'{3,}|<{3,}|(?:-[ \t]*){3}|(?:\*[ \t]*){3}|(?:_[ \t]*){3}")
_LINE_COMMENT = re.compile(r"//(?!/)|//$")
_SECTION = re.compile(r"(={1,6}|#{1,6})[ \t]+(?=\S)")
_BLOCK_TITLE = re.compile(r"\.(?=[^.\s])")
_ADMONITION = re.compile(r"(?:NOTE|TIP|IMPORTANT|CAUTION|WARNING):[ \t]+(?=\S)")
_LIST_ITEM = re.compile(
    r"[ \t]*(?:\*{1,5}|-|\.{1,5}|\d{1,9}\.|[a-zA-Z]\.|[ivxlcdmIVXLCDM]{1,10}\)|<\d{1,3}>|<\.>)"
    r"[ \t]+(?:\[[ xX*]\][ \t]+)?(?=\S)"
)
_DLIST = re.compile(r"([ \t]*)([^\s].*?)(:{2,4}|;;)(?:[ \t]+(?=\S)|$)")
_SETEXT = re.compile(r"(?:=+|-+|~+|\^+|\++)")
_VERBATIM_STYLES = frozenset(
    {
        "source",
        "listing",
        "literal",
        "pass",
        "comment",
        "stem",
        "latexmath",
        "asciimath",
        "plantuml",
        "ditaa",
        "graphviz",
        "mermaid",
        "svgbob",
        "a2s",
        "blockdiag",
    }
)
_TABLE_FMT_SKIP = re.compile(r"\bformat\s*=\s*\"?(?:csv|dsv|tsv)", re.IGNORECASE)
# A table cell specifier: span/duplication, alignment, style, e.g. 2+, 3*, .2+^.^a
_CELL_SPEC = re.compile(
    r"(?:^|(?<=[ \t]))((?:\d+\*)?(?:\d+(?:\.\d+)?\+|\.\d+\+)?[<^>]?(?:\.[<^>])?[adehlmsv]?)$"
)

# --- inline grammar -----------------------------------------------------------------
_PAIRED_MACROS = frozenset(
    {"link", "xref", "mailto", "footnote", "http", "https", "ftp", "ftps", "irc", "file"}
)
_INLINE_RE = re.compile(
    r"(?P<hb>[ \t]\+[ \t]*(?:\r\n|\r|\n)[ \t]*)"
    r"|(?P<attr>\\?\{(?:[A-Za-z0-9_][A-Za-z0-9_-]{0,100}|(?:set|counter2?):[^}\r\n]{1,200})\})"
    r"|(?P<pass3>\+\+\+[^\r\n]{0,500}?\+\+\+)"
    r"|(?P<passm>pass:[a-z,]*\[[^\]\r\n]{0,500}\])"
    r"|(?P<pass2>\+\+[^\r\n]{1,500}?\+\+)"
    r"|(?P<pass1>(?<![\w+])\+[^+\s](?:[^+\r\n]{0,500}?[^+\s])?\+(?![\w+]))"
    r"|(?P<mono2>``[^\r\n]{1,500}?``)"
    r"|(?P<mono1>(?<![\w`])`[^`\s](?:[^`\r\n]{0,500}?[^`\s])?`(?![\w`]))"
    r"|(?P<anchor>\[\[[^\[\]\r\n]{1,200}\]\])"
    r"|(?P<xref><<[^<>\r\n]{1,300}>>)"
    r"|(?P<macro>(?<![\w\\])(?P<mname>link|xref|mailto|footnote|footnoteref|image|kbd|btn|menu"
    r"|icon|stem|latexmath|asciimath|anchor|indexterm2?|https?|ftps?|irc|file)"
    r":(?P<mtarget>[^\s\[\]]{0,500})\[(?P<mtext>[^\]\r\n]{0,500})\])"
    r"|(?P<url>(?<![\w/\\<])(?:https?|ftps?|irc)://[^\s\[\]<>\"]*[^\s\[\]<>\".,;:!?)'])"
    r"|(?P<esc>\\[|!*_`#^~{\[<+])"
    r"|(?P<uf>(?P<ufrole>\[[^\[\]\r\n]{1,100}\])?(?P<ufm>\*\*|__|##)(?P<ufin>[^\r\n]{1,500}?)(?P=ufm))"
    r"|(?P<cf>(?<![\w*_#\\])(?P<cfrole>\[[^\[\]\r\n]{1,100}\])?(?P<cfm>[*_#])"
    r"(?P<cfin>(?!(?P=cfm))\S(?:[^\r\n]{0,500}?\S)?)(?P=cfm)(?![\w*_#]))"
    r"|(?P<ss>(?P<ssm>[\^~])(?P<ssin>[^\s^~]{1,200})(?P=ssm))"
)
# Line-start syntax that would change a translated paragraph's block type (gate fix).
_BLOCK_START = re.compile(
    r"(?:={1,6}|#{1,6})(?:[ \t]|$)"
    r"|\.(?=[^.\s])|\[|//|:!?[A-Za-z0-9_][A-Za-z0-9_-]*!?:"
    r"|(?:NOTE|TIP|IMPORTANT|CAUTION|WARNING):[ \t]"
    r"|(?:\*{1,5}|-|\.{1,5}|\d{1,9}\.|[a-zA-Z]\.|[ivxlcdmIVXLCDM]{1,10}\)|<\d{1,3}>|<\.>)"
    r"(?:[ \t]|$)"
    r"|-{2,}|\.{4,}|\+|_{4,}|\*{4,}|'{3,}|<{3,}|[|!,:]={3,}|```"
    r"|\\?(?:include|ifdef|ifndef|ifeval|endif)::"
)
_MAX_TOKENS = 1000
_MAX_DEPTH = 8


class NotAsciiDocError(EmptyDocumentError):
    """A ``.asc`` upload that is an OpenPGP armored file, not AsciiDoc (HTTP 422)."""


def _lines(text: str):
    """Yield (start, end, content) per line; end excludes the terminator."""
    for m in _LINE_RE.finditer(text):
        if m.start() == len(text) and not m.group(0):
            break
        yield m.start(1), m.end(1), m.group(1)
        if not m.group(2):
            break


def _first_newline(text: str) -> str:
    m = _NEWLINE_RE.search(text)
    return m.group(0) if m else "\n"


def _block_style(attr_line: str) -> str:
    """First positional of a block attribute line: ``[source%linenums,python]`` -> source."""
    inner = attr_line.strip()[1:-1]
    first = inner.split(",", 1)[0].strip()
    return re.split(r"[#.%]", first, maxsplit=1)[0].strip().lower()


# --------------------------------------------------------------------------- tokens


class _Tok:
    def __init__(self):
        self.n = 0
        self.map: dict = {}

    def point(self, raw: str) -> str:
        self.n += 1
        self.map[str(self.n)] = raw
        return ph_point("x", self.n)

    def pair(self, open_: str, inner: str, close: str, depth: int) -> str:
        self.n += 1
        n = self.n
        self.map[str(n)] = [open_, close]
        return ph_open("g", n) + _tokenize(inner, self, depth + 1) + ph_close("g", n)


def _plain(s: str) -> str:
    return fold_breaks(s, " ", "blank")


def _tokenize(s: str, tok: _Tok, depth: int = 0) -> str:
    out: list[str] = []
    pos = 0
    for m in _INLINE_RE.finditer(s):
        if tok.n >= _MAX_TOKENS:
            break
        out.append(_plain(s[pos : m.start()]))
        pos = m.end()
        raw = m.group(0)
        if depth >= _MAX_DEPTH:
            out.append(tok.point(raw))
        elif m.group("macro") is not None:
            name, text = m.group("mname"), m.group("mtext")
            if (
                name in _PAIRED_MACROS
                and any(c.isalpha() for c in text)
                and "=" not in text
                and '"' not in text
            ):
                core = text.rstrip("^")
                lead = len(core) - len(core.lstrip())
                head = raw[: m.start("mtext") - m.start()] + core[:lead]
                out.append(tok.pair(head, core[lead:], text[len(core) :] + "]", depth))
            else:
                out.append(tok.point(raw))
        elif m.group("xref") is not None:
            body = raw[2:-2]
            ref, sep, label = body.partition(",")
            if sep and any(c.isalpha() for c in label):
                lead = len(label) - len(label.lstrip())
                out.append(tok.pair("<<" + ref + "," + label[:lead], label[lead:], ">>", depth))
            else:
                out.append(tok.point(raw))
        elif m.group("uf") is not None:
            role, mark = m.group("ufrole") or "", m.group("ufm")
            out.append(tok.pair(role + mark, m.group("ufin"), mark, depth))
        elif m.group("cf") is not None:
            role, mark = m.group("cfrole") or "", m.group("cfm")
            out.append(tok.pair(role + mark, m.group("cfin"), mark, depth))
        elif m.group("ss") is not None:
            mark = m.group("ssm")
            out.append(tok.pair(mark, m.group("ssin"), mark, depth))
        else:  # hb, attr, pass*, mono*, anchor, url, esc
            out.append(tok.point(raw))
    out.append(_plain(s[pos:]))
    return "".join(out)


def _unit_of(raw: str) -> tuple[str, dict]:
    tok = _Tok()
    text = _tokenize(raw, tok).strip()
    return text, tok.map


_MARK_CHARS = frozenset("*_`#+^~")


def _tok_markup(tok: str | None, imap: dict) -> str:
    """The markup a token is written as (a pair's open or close piece, a point's raw)."""
    if tok is None:
        return ""
    inner = tok[1:-1]
    closing = inner.startswith("/")
    val = imap.get(inner.lstrip("/")[1:])
    if isinstance(val, list):
        return val[1] if closing else val[0]
    return "" if closing or val is None else str(val)


def _src_side(source: str, tok: str, before: bool) -> str:
    """The character the source unit has right before / after `tok` ('' at an edge or
    another token)."""
    at = source.find(tok)
    if at < 0:
        return ""
    c = source[at - 1 : at] if before else source[at + len(tok) : at + len(tok) + 1]
    return "" if c in ("⟦", "⟧") else c


def _mark_refs(piece: str, prev: str | None, nxt: str | None, imap: dict, source: str) -> str:
    """#788 (structure fuzz, as Bilingua render.rs): a translated mark character next to a
    code's own mark of the same character would join its run (`*p*` + `*` reads as
    `*p**`), and a translated `[...]` right before a mark would become the mark's attribute
    list; that character is written as a character reference, which prints the same. What
    the source already had next to the code is kept."""
    if not piece:
        return piece
    m = _tok_markup(prev, imap)
    c = m[-1:]
    if c in _MARK_CHARS and piece.startswith(c) and _src_side(source, prev, False) != c:
        piece = f"&#{ord(c)};" + piece[1:]
    m = _tok_markup(nxt, imap)
    c = m[:1]
    if c and c in _MARK_CHARS:
        last = piece[-1:]
        if (last == c or (last == "]" and "[" in piece)) and _src_side(source, nxt, True) != last:
            piece = piece[:-1] + f"&#{ord(last)};"
    return piece


def _render(
    translation: str,
    imap: dict,
    cell_sep: str | None,
    attrs: dict | None = None,
    nested: bool = False,
    source: str = "",
) -> str:
    """Write a translated unit back as AsciiDoc: tokens back to their markup, any line
    break folded to a space (a blank line would end the block), a table separator in the
    translated words escaped. A constrained mark the translation glued to a word
    character is written in its unconstrained form (#695, see ``_unconstrain``)."""
    t = _inert_split_pass(translation.strip())
    out: list[str] = []
    opens: dict[str, int] = {}  # constrained pair key -> index of its opening piece in out
    marks: list[tuple[int, int, str]] = []  # (open piece, close piece, mark)
    links: list[int] = []  # pieces that start a URL link (#698)
    pos = 0
    toks = code_tokens(t, imap)  # #814.1: a token naming no code of the unit is text
    for k, m in enumerate(toks):
        piece = _text_part(t[pos : m.start()], cell_sep, nested, source)
        prev = toks[k - 1].group(0) if k else None
        out.append(_mark_refs(piece, prev, m.group(0), imap, source))
        pos = m.end()
        inner = m.group(0)[1:-1]
        closing = inner.startswith("/")
        key = inner.lstrip("/")[1:]
        val = imap.get(key)
        if val is None:
            continue  # unknown token: dropped
        if isinstance(val, list):
            mark = _constrained_pair_mark(val)
            if mark:
                if not closing:
                    opens[key] = len(out)
                elif key in opens:
                    marks.append((opens.pop(key), len(out), mark))
            if not closing and _URL_START.match(val[0]):
                links.append(len(out))
            out.append(val[1] if closing else val[0])
        elif not closing:
            if _constrained_point(val):
                marks.append((len(out), len(out), val[0]))
            if _URL_START.match(val) or _ATTR_REF.fullmatch(val):
                links.append(len(out))
            out.append(val)
    last = toks[-1].group(0) if toks else None
    out.append(_mark_refs(_text_part(t[pos:], cell_sep, nested, source), last, None, imap, source))
    _unconstrain(out, marks)
    return _explicit_links(out, links, attrs or {})


# #698: Asciidoctor links a bare URL (also ``https://x[text]``, and an attribute reference
# that holds one, ``{uri-x}[text]``: attributes are substituted first) only after the start
# of the line, a space or one of ``< > ( ) [ ] ; " '`` (InlineLinkRx); a bare URL also runs
# on until whitespace, so a following CJK letter joins it. A translation without spaces
# glues the token to letters, and the reader sees the raw URL. The ``link:`` macro has no
# such rule and renders the same link.
_URL_START = re.compile(r"(?:https?|ftps?|irc|file)://")
_ATTR_REF = re.compile(r"\{[A-Za-z0-9_][A-Za-z0-9_-]*\}")
_LINK_BEFORE_OK = frozenset(" \t<>()[];\"'")
# A bare URL runs on over any of these and only drops a trailing ", . ? ! )" (gate):
# "https://x.org,现在" links "https://x.org,现在".
_BARE_URL_TAIL = re.compile(r"[^\s\[\]<]*")
_DOC_ATTR = re.compile(r"^:([A-Za-z0-9_][A-Za-z0-9_-]*):[ \t]*([^\r\n]*)$", re.MULTILINE)


def _doc_attrs(text: str) -> dict[str, bool]:
    """Attribute name -> whether the document defines it as a URL (gate, #698)."""
    return {
        m.group(1): bool(_URL_START.match(m.group(2).strip())) for m in _DOC_ATTR.finditer(text)
    }


def _explicit_links(out: list[str], links: list[int], attrs: dict[str, bool]) -> str:
    if not links:
        return "".join(out)
    joined = "".join(out)
    starts = []
    n = 0
    for piece in out:
        starts.append(n)
        n += len(piece)
    for i in links:
        start, end = starts[i], starts[i] + len(out[i])
        before = joined[start - 1] if start > 0 else ""
        after = joined[end] if end < len(joined) else ""
        raw = out[i]
        attr = _ATTR_REF.fullmatch(raw) is not None
        if attr:
            # The document's own definition decides; an attribute set elsewhere (CLI,
            # docinfo) counts as a link target only when "[text]" follows it.
            is_url = attrs.get(raw[1:-1])
            if is_url is False or (is_url is None and after != "["):
                continue
        glued = bool(before) and before not in _LINK_BEFORE_OK
        if (attr and after == "[") or "[" in raw:  # {uri}[text], https://x[, https://x[]
            if glued:
                out[i] = "link:" + raw
        else:  # a bare URL (or URL attribute): must not run on into the next letters
            tail = _BARE_URL_TAIL.match(joined, end).group(0).rstrip(",.?!)")
            if glued or tail:
                out[i] = "link:" + raw + "[]"
    return "".join(out)


# #695: AsciiDoc constrained marks (single `` ` ``, ``*``, ``_``, ``#``, ``+``) only format
# when the outside neighbour is not a word character (Asciidoctor's InlineQuote rules:
# "(^|[^\p{Word};:}])*text*(?!\p{Word})", plus a few punctuation exceptions per mark).
# Japanese and Chinese have no spaces, so a translation glues the mark to a letter and
# Asciidoctor shows the literal backticks/asterisks. The unconstrained (doubled) form
# formats anywhere with the same rendering.
_CONSTRAINED_BAD_BEFORE = {"*": ";:}", "_": ";:}", "#": "&;:}", "`": ";:\"'`}", "+": ";:\\"}
_CONSTRAINED_BAD_AFTER = {"`": "\"'`"}


def _constrained_pair_mark(val: list) -> str:
    """The mark of a constrained ``*bold*`` / ``_it_`` / ``#mark#`` pair (optionally
    with a ``[.role]``), else ''."""
    open_ = val[0]
    mark = open_[-1:]
    if mark not in ("*", "_", "#") or val[1] != mark:
        return ""
    if len(open_) > 1 and open_[-2] == mark:
        return ""  # already unconstrained
    return mark


def _constrained_point(raw: str) -> bool:
    """A constrained monospace `` `code` `` or passthrough ``+text+`` point token."""
    return len(raw) >= 3 and raw[0] in "`+" and raw[-1] == raw[0] and raw[1] != raw[0]


def _wordish(c: str) -> bool:
    """Ruby's ``\\p{Word}`` (letters, marks, digits, connector punctuation such as the
    full-width low line ``＿`` a Japanese translation may use)."""
    cat = unicodedata.category(c)
    return c.isalnum() or cat[0] == "M" or cat == "Pc"


def _unconstrain(out: list[str], marks: list[tuple[int, int, str]]) -> str:
    """Rewrite ``out`` in place (the pieces of glued constrained marks doubled)."""
    if not marks:
        return "".join(out)
    ends = []
    n = 0
    for piece in out:
        n += len(piece)
        ends.append(n)
    joined = "".join(out)
    for a, b, mark in marks:
        start, end = ends[a] - len(out[a]), ends[b]
        before = joined[start - 1] if start > 0 else ""
        after = joined[end] if end < len(joined) else ""
        bad = bool(before) and (_wordish(before) or before in _CONSTRAINED_BAD_BEFORE[mark])
        bad = bad or (
            bool(after) and (_wordish(after) or after in _CONSTRAINED_BAD_AFTER.get(mark, ""))
        )
        if a != b:  # a pair: the translated text inside must not start or end with a space
            inner = joined[ends[a] : ends[b] - len(out[b])]
            bad = bad or not inner or inner[0].isspace() or inner[-1].isspace()
        if not bad:
            continue
        if a == b:
            out[a] = mark + out[a] + mark
        else:
            out[a] = out[a] + mark
            out[b] = mark + out[b]
    return "".join(out)


def _guard_kind(text: str, slot: dict, rendered: str) -> str:
    """#788 (structure fuzz, as Bilingua lib.rs merge):
    - a term that ends in `:` or `;` would join the delimiter after it (`w:` + `::` reads as
      the term `w` with a `:::` delimiter): `{empty}` goes before the delimiter;
    - a section title that ends in its own marker (`== w ==`) would lose it (the reader takes
      it as the closing marker): `{empty}` goes after it."""
    kind = slot.get("kind")
    if kind == "term" and rendered.endswith((":", ";")):
        return rendered + "{empty}"
    if kind == "heading":
        line = text[text.rfind("\n", 0, slot["start"]) + 1 : slot["start"]]
        marker = line[: len(line) - len(line.lstrip("="))]
        body = rendered.rstrip(" \t")
        if marker and body.endswith(marker) and body[: -len(marker)].endswith((" ", "\t")):
            return body + "{empty}" + rendered[len(body) :]
    return rendered


# #927: a run is matched from its first character only (the lookbehinds), so a long run
# that no blank follows is not rescanned from every position inside it.
_DLIST_DELIM = re.compile(r"((?<!:):{2,}|(?<!;);{2,})(?=[ \t]|$)")


def _inert_dlist(m: re.Match) -> str:
    """#788 gate: `x:: w` (also `:::`, `::::`, `;;`) would turn a paragraph, admonition or term
    into a description list item; AsciiDoc's built-in {two-colons} / {two-semicolons} print
    the same characters without being a delimiter."""
    run = m.group(1)
    pair = "{two-colons}" if run[0] == ":" else "{two-semicolons}"
    return pair * (len(run) // 2) + run[0] * (len(run) % 2)


# #863: inline constructs Asciidoctor writes as raw HTML in every safe mode (the triple-plus
# and pass: macro passthroughs) or as a live link to a script (a link/xref/image/icon macro
# target, or an image's link= attribute, that is not a web or mail address or a plain path).
# The source's own are tokens; one a translation adds is written inert.
# #1034: no length window (Asciidoctor's own patterns have none). The passthrough patterns
# consume what they match, so finditer never rescans a run; a macro's target is the run up
# to the next stop character, found by bisecting the stop positions (a lookahead from every
# `link:` in one long run would be quadratic, #927).
_RAW_PASS3 = re.compile(r"\+\+\+[^\r\n]*?\+\+\+")
# #1198: in the whole document a passthrough may span lines (not a blank line), so a pair
# split by a hard line break between two code tokens is found too
_RAW_PASS3_DOC = re.compile(r"\+\+\+(?:[^\n]|\n(?![ \t]*\r?\n))*?\+\+\+")
# #1198: Asciidoctor's macro patterns have no rule for the character before the head (only a
# backslash escapes it), and a link or xref target runs on to the "[" (a "]" is part of it)
# #1359: nor does the substitution list (Asciidoctor's [a-z0-9,]*); the class holds no ":"
# or "[", so the lookahead from one head stops before the next one
_PASS_MACRO = re.compile(r"(?<!\\)pass:(?=[a-z0-9,]*\[)")
_PASS_WHOLE = re.compile(r"(?<!\\)pass:[a-z0-9,]*\[(?:[^\]\\\r\n]|\\.)*\]?")
_LINK_HEAD = re.compile(r"(?<!\\)(link|xref|image|icon):")
_LINK_STOP = re.compile(r"[\s\[]")
# #1198: blanks after the quote are dropped by the browser, and so is a tab inside the value
_ATTR_HEAD = re.compile(r"(?<![\w\\-])link([ \t]*)=([ \t]*[\"']?[\x00-\x09\x0b\x0c\x0e-\x20]*)")
_ATTR_STOP = re.compile(r"[\r\n \"',\]]")
# #1199: the <<refid,text>> cross-reference shorthand; a refid with ":", "{" or "&" is not a
# plain section id (Asciidoctor writes its path part into the href)
_XREF_SHORT = re.compile(r"(?<!\\)<<([^,>\r\n]*)")
_XREF_BAD = re.compile(r"[:{&]")
# #1350: MathJax writes \href{url}{text} in stem or latexmath content, and in \(...\) text,
# as a link
_TEX_HREF = re.compile(r"\\+href[ \t]*\{([^{}\r\n]*)")
# #1358: control words that define or alias a macro (so \href can be reached under another
# name), load an extension, or write HTML attributes or raw characters. One a translation
# adds (more of it than the source unit has) is written as its bare name; an \href with a
# web address is the #1350 rule.
_TEX_RISKY = re.compile(
    r"(?<!\\)\\+(href|(?:re)?newcommand|providecommand|(?:re)?newenvironment|[gex]?def|let"
    r"|DeclareMathOperator|require|class|cssId|style|data|mmlToken|unicode)(?![A-Za-z])"
)
# #1357: an attribute list right before a quoted-text mark becomes the span's role or id,
# which Asciidoctor writes into class="..." / id="..." without escaping quotes. #1519: the
# curved-quote marks "` and '` and a $$ passthrough take one too.
_QUOTE_MARKS = frozenset("#*_`^~+\"'$")
# #1033: an attribute reference ({amp}, or one a translation sets with {set:...}) is
# substituted before macros, so a target holding one is not a plain path.
_SET_ATTR = re.compile(r"\{set:[^}\r\n]*\}?", re.IGNORECASE)
_SAFE_SCHEME = re.compile(r"(?:https?|ftps?|irc|mailto|file):", re.IGNORECASE)
_BAD_CHAR = re.compile(r"[:&+{]")  # not a plain path
_BAD_NO_BRACE = re.compile(r"[:&+]")


def _run_end(stops: list[int], i: int, n: int) -> int:
    k = bisect_left(stops, i)
    return stops[k] if k < len(stops) else n


def _link_hits(s: str) -> list[tuple[re.Match, int]]:
    """Every link/xref/image/icon macro head and every ``link=`` attribute head in ``s``, in
    text order, with the end of its target. Targets are not copied: several heads in one
    run share its end, and copying each suffix would be quadratic."""
    hits: list[tuple[re.Match, int]] = []
    n = len(s)
    if ":" in s:
        stops = [m.start() for m in _LINK_STOP.finditer(s)]
        for m in _LINK_HEAD.finditer(s):
            end = _run_end(stops, m.end(), n)
            if end < n and s[end] == "[":
                hits.append((m, end))
    if "=" in s:
        stops = [m.start() for m in _ATTR_STOP.finditer(s)]
        hits += [(m, _run_end(stops, m.end(), n)) for m in _ATTR_HEAD.finditer(s)]
    hits.sort(key=lambda h: h[0].start())
    return hits


def _first_per_run(hits: list[tuple[re.Match, int]]) -> dict[int, re.Match]:
    """Run end -> the run's first head (later heads in a run share its end)."""
    first: dict[int, re.Match] = {}
    for m, end in hits:
        first.setdefault(end, m)
    return first


def _unsafe_hits(
    s: str, source: str = "", url_attrs: frozenset = frozenset()
) -> list[tuple[re.Match, int]]:
    """The heads in ``s`` whose target is not a web or mail address or a plain path. #1033:
    a target with an attribute reference is kept when the source has the same one, or (the
    export check) when it is one attribute the document defines as a web address."""
    hits = _link_hits(s)
    if not hits:
        return []
    n = len(s)
    bad = [m.start() for m in _BAD_CHAR.finditer(s)]
    allowed: dict[int, set[str]] = {}
    if source and "{" in s:
        for end, m in _first_per_run(_link_hits(source)).items():
            t = source[m.end() : end]
            allowed.setdefault(len(t), set()).add(t)
        no_brace = [m.start() for m in _BAD_NO_BRACE.finditer(s)]
    out = []
    for m, end in hits:
        i = m.end()
        if _SAFE_SCHEME.match(s, i, end) or _run_end(bad, i, n) >= end:
            continue
        same = allowed.get(end - i)
        if same and _run_end(no_brace, i, n) >= end and s[i:end] in same:
            continue
        if url_attrs and _ATTR_REF.fullmatch(s, i, end) and s[i + 1 : end - 1] in url_attrs:
            continue  # the explicit link:{uri-x}[...] a build writes (#698)
        out.append((m, end))
    return out


def _unsafe_xrefs(s: str) -> list[re.Match]:
    """#1199: the ``<<refid,...>>`` shorthands whose refid is not a plain id."""
    if "<<" not in s:
        return []
    return [m for m in _XREF_SHORT.finditer(s) if _XREF_BAD.search(m.group(1))]


def _unsafe_tex(s: str, source: str = "") -> list[tuple[re.Match, str]]:
    """#1350 #1358: the MathJax control words in ``s`` to write inert, with a key: an
    ``\\href{...}`` whose address is not a web or mail one (key ""), and every other
    ``_TEX_RISKY`` word (an ``\\href`` without an address in braces too, key = its name)
    when ``s`` has more of it than ``source``."""
    if "\\" not in s:
        return []
    from app.filters.md_safety import unsafe_destination

    out: list[tuple[re.Match, str]] = []
    for m in _TEX_RISKY.finditer(s):
        if m.group(1) == "href":
            h = _TEX_HREF.match(s, m.start())
            if h:
                if unsafe_destination(h.group(1)):
                    out.append((h, ""))
                continue
        out.append((m, m.group(1)))
    if source and out:
        have: dict[str, int] = {}
        for _m, k in _unsafe_tex(source):
            have[k] = have.get(k, 0) + 1
        want: dict[str, int] = {}
        for _m, k in out:
            want[k] = want.get(k, 0) + 1
        out = [(m, k) for m, k in out if not k or want[k] > have.get(k, 0)]
    return out


def _quote_attrlists(s: str) -> list[tuple[int, int]]:
    """The ``[...]`` lists that hold a quote character and that Asciidoctor reads as
    attributes: #1357 #1519 one right before a quoted-text mark (its role or id), #1518 one
    with a named attribute (``role=``, ``title=``: a macro's list, written unescaped). A quote
    in plain link text (``[l'aide]``) is neither. As in Asciidoctor's ``\\[([^\\]]+)\\]``, a
    list starts at the first "[" after the previous "]"; each stretch between two "]" is
    searched once, so the scan is linear."""
    if "[" not in s or ("'" not in s and '"' not in s):
        return []
    out, prev, n = [], 0, len(s)
    i = s.find("]")
    while i != -1:
        j = s.find("[", prev, i)
        if (
            j != -1
            and ('"' in s[j:i] or "'" in s[j:i])
            and ((i + 1 < n and s[i + 1] in _QUOTE_MARKS) or "=" in s[j:i])
        ):
            out.append((j, i + 1))
        prev = i + 1
        i = s.find("]", prev)
    return out


def _live_parts(s: str, url_attrs: frozenset = frozenset()) -> set:
    """The #863 constructs in ``s``: raw passthroughs and script-capable link targets."""
    found = {m.group(0) for m in _RAW_PASS3_DOC.finditer(s)}
    found.update(m.group(0) for m in _PASS_WHOLE.finditer(s))
    found.update(m.group(0) for m in _SET_ATTR.finditer(s))
    found.update(m.group(0) for m in _unsafe_xrefs(s))  # #1199
    seen: dict[str, int] = {}
    for m, k in _unsafe_tex(s):  # #1350 #1358: a control word counts by its number of uses
        seen[k] = seen.get(k, 0) + 1
        found.add(("tex:" + k, seen[k]) if k else m.group(0))
    found.update(s[a:b] for a, b in _quote_attrlists(s))  # #1357
    unsafe = _unsafe_hits(s, url_attrs=url_attrs)
    whole = {end: s[m.start() : end] for end, m in _first_per_run(unsafe).items()}
    for m, end in unsafe:  # a later head in a run: the run's first text and its offset
        w = whole[end]
        found.add(w if len(w) == end - m.start() else (w, end - m.start()))
    return found


def inert_live(s: str, source: str = "") -> str:
    """Translated text with every #863 construct written inert: a passthrough's pluses, a
    macro's colon, the link attribute's equals sign as character references, which
    Asciidoctor prints as the same characters. ``source`` is the unit's source text: a
    target holding an attribute reference is kept only when the source has the same one."""
    if "+++" in s and _RAW_PASS3.search(s):
        s = re.sub(r"\+{3,}", lambda m: "&#43;" * len(m.group(0)), s)
    if "pass:" in s:
        s = _PASS_MACRO.sub("pass&#58;", s)
    if "{" in s:
        s = re.sub(r"\{(?=set:)", "&#123;", s, flags=re.IGNORECASE)
    if "<<" in s:  # #1199: "&#60;<" prints "<<" and is no cross reference
        for m in reversed(_unsafe_xrefs(s)):
            s = s[: m.start()] + "&#60;" + s[m.start() + 1 :]
    if "\\" in s:  # #1350 #1358: the command's name as text, so MathJax runs no command
        out, pos = [], 0
        for m, _k in _unsafe_tex(s, source):
            out.append(s[pos : m.start()])
            pos = m.start() + len(m.group(0)) - len(m.group(0).lstrip("\\"))
        if out:
            s = "".join(out) + s[pos:]
    if "[" in s:  # #1357: a role or id quote as a character reference
        out, pos = [], 0
        for a, b in _quote_attrlists(s):
            out += [s[pos:a], s[a:b].replace('"', "&#34;").replace("'", "&#39;")]
            pos = b
        if out:
            s = "".join(out) + s[pos:]
    if ":" in s or "=" in s:
        out, pos = [], 0
        for m, _end in _unsafe_hits(s, source):
            if m.re is _LINK_HEAD:
                out += [s[pos : m.start()], m.group(1), "&#58;"]
            else:
                out += [s[pos : m.start()], f"link{m.group(1)}&#61;", m.group(2)]
            pos = m.end()
        if out:
            s = "".join(out) + s[pos:]
    return s


def _inert_split_pass(t: str) -> str:
    """#1198: a ``+++`` pair with a code token (a hard line break, say) between its halves is
    one passthrough in the built file: every ``+++`` of the translation is written inert."""
    if "+++" in t and _RAW_PASS3.search(t):
        t = re.sub(r"\+{3,}", lambda m: "&#43;" * len(m.group(0)), t)
    return t


def inert_live_target(t: str, source: str = "") -> str:
    """``inert_live`` on the text between a translation's code tokens (the Bilingua writer
    writes that text as it is)."""
    t = _inert_split_pass(t)
    out, pos = [], 0
    for m in code_tokens(t, lambda n: True):
        out += [inert_live(t[pos : m.start()], source), m.group(0)]
        pos = m.end()
    return "".join(out) + inert_live(t[pos:], source)


def check_live(before: str, after: str) -> None:
    """#863 export check: refuse a build holding a raw passthrough or a script-capable link
    that the build without translations does not have."""
    urls = frozenset(k for k, url in _doc_attrs(before).items() if url)
    if _live_parts(after, urls) - _live_parts(before, urls):
        from app.filters.html_guard import UnsafeMarkupRefused

        raise UnsafeMarkupRefused(
            "This AsciiDoc file cannot be exported safely: a translation adds a raw HTML "
            "passthrough (+++...+++ or pass:[...]), a quoted attribute list, or a link to a "
            "script that the source does not have. Check those segments and export again."
        )


def _text_part(s: str, cell_sep: str | None, nested: bool = False, source: str = "") -> str:
    s = inert_live(fold_breaks(s, " ", "blank"), source)
    s = _DLIST_DELIM.sub(_inert_dlist, s)
    if cell_sep:
        # #788: a nested table sits inside an outer `|` cell, it must not split that cell
        chars = re.escape(cell_sep) + ("|" if nested and cell_sep != "|" else "")
        s = re.sub(r"(?<!\\)([" + chars + r"])", r"\\\1", s)
    return s


# --------------------------------------------------------------------------- block walk


def _slots(text: str) -> list[dict]:
    """Every translatable span in document order: {start, end, sep} where sep is the
    table cell separator for a cell (escaped on build) or None."""
    lines = list(_lines(text))
    slots: list[dict] = []
    para: dict | None = None
    verbatim: str | None = None  # closing delimiter of the verbatim block we are in
    table: dict | None = None  # {"close": "|===", "sep": "|", "style": ""}
    nested: dict | None = None  # a !=== table inside an a| cell
    pending = ""  # last block attribute line, applies to the next block
    skip_para = False  # inside a literal / verbatim-styled paragraph
    header = False  # inside the document header (after the level-0 title)
    seen_block = False
    attr_cont = False  # attribute entry value continues (`` \``)
    i = 0

    def add(
        start: int, end: int, sep: str | None = None, nested_cell: bool = False, kind: str = ""
    ):
        while start < end and text[start].isspace():
            start += 1
        while end > start and text[end - 1].isspace():
            end -= 1
        if start < end:
            slot = {"start": start, "end": end, "sep": sep, "nested": nested_cell}
            if kind:  # #790/#788 structure fuzz: a build-side guard per kind (no unit change)
                slot["kind"] = kind
            slots.append(slot)
            check_segment_cap(len(slots))

    def flush():
        nonlocal para
        if para is not None:
            add(para["start"], para["end"])
            para = None

    while i < len(lines):
        s, e, body = lines[i]
        i += 1
        rs = body.rstrip()
        if verbatim is not None:
            if rs == verbatim:
                verbatim = None
            continue
        if attr_cont:
            attr_cont = rs.endswith(" \\") or rs.endswith("\t\\")
            continue
        if _PREPROC.match(body):
            flush()
            continue  # never followed; kept verbatim
        if not rs:
            flush()
            skip_para = False
            header = False
            continue
        if skip_para:
            continue
        if para is not None and _SETEXT.fullmatch(rs) and _setext(para, text, rs):
            flush()  # the one-line paragraph above is a two-line section title
            continue
        if _ATTR_ENTRY.match(body) and para is None:
            attr_cont = rs.endswith(" \\") or rs.endswith("\t\\")
            continue
        if _VERBATIM_DELIM.fullmatch(rs) or _FENCE_OPEN.fullmatch(rs):
            flush()
            verbatim = "```" if rs.startswith("```") else rs
            pending = ""
            seen_block = True
            continue
        if _LINE_COMMENT.match(body):
            flush()
            continue
        tm = _TABLE_DELIM.fullmatch(rs)
        cur = nested or table
        if cur is not None:
            if rs == cur["close"]:
                if nested is not None:
                    nested = None
                else:
                    table = None
                continue
            if tm and tm.group(1) == "!" and nested is None:
                nested = {"close": rs, "sep": "!", "style": "", "nested": True}
                continue
            _cells(text, s, body, cur, add)
            continue
        if tm:
            flush()
            seen_block = True
            if tm.group(1) in ",:" or _TABLE_FMT_SKIP.search(pending):
                verbatim = rs
            else:
                table = {"close": rs, "sep": tm.group(1), "style": ""}
            pending = ""
            continue
        if _COMPOUND_DELIM.fullmatch(rs):
            flush()
            seen_block = True
            if pending and _block_style(pending) in _VERBATIM_STYLES:
                verbatim = rs
            pending = ""
            continue
        if header:
            continue  # author / revision line of the document header
        if para is None and _BLOCK_ATTR.fullmatch(rs):
            pending = rs
            continue
        if para is None and _BLOCK_MACRO.fullmatch(rs):
            pending = ""
            seen_block = True
            continue
        if para is None and _BREAK.fullmatch(rs):
            continue
        if rs == "+":
            flush()
            continue
        sm = _SECTION.match(body)
        if sm and para is None:
            core_end = e
            marker = sm.group(1)
            if marker[0] == "=":
                tail = re.search(r"[ \t]+" + re.escape(marker) + r"[ \t]*$", body)
                if tail and tail.start() >= sm.end():
                    core_end = s + tail.start()
            add(s + sm.end(), core_end, kind="heading")
            if len(marker) == 1 and not seen_block:
                header = True
            seen_block = True
            pending = ""
            continue
        seen_block = True
        bt = _BLOCK_TITLE.match(body)
        if bt and para is None:
            add(s + 1, e)
            continue
        lm = _LIST_ITEM.match(body)
        if lm:
            flush()
            pending = ""
            para = {"start": s + lm.end(), "end": e}
            continue
        dm = _DLIST.match(rs) if para is not None or not body[:1].isspace() else None
        if dm:  # a description list term (it also ends the previous item's text)
            flush()
            add(s + dm.start(2), s + dm.end(2), kind="term")
            rest = s + dm.end()
            if rest < s + len(rs):
                para = {"start": rest, "end": e}
            pending = ""
            continue
        if para is None:
            style = _block_style(pending) if pending else ""
            pending = ""
            if style in _VERBATIM_STYLES or body[:1] in (" ", "\t"):
                skip_para = True
                continue
            am = _ADMONITION.match(body)
            para = {"start": s + (am.end() if am else 0), "end": e, "lines": 1}
            continue
        para["end"] = e
        para["lines"] = para.get("lines", 1) + 1
    flush()
    return slots


def _setext(para: dict, text: str, underline: str) -> bool:
    """A one-line plain paragraph underlined to within one character of its length is
    a two-line section title (Asciidoctor setext titles); it stays one unit."""
    if para.get("lines") != 1:
        return False
    title = text[para["start"] : para["end"]].rstrip()
    if not title or title[0] in ".[" or not any(c.isalnum() for c in title):
        return False
    return len(underline) >= 2 and abs(len(title) - len(underline)) <= 1


def _cells(text: str, s: int, body: str, table: dict, add) -> None:
    """Split one table line into cell spans (unescaped separators), keeping each cell's
    specifier (span, alignment, style) outside the unit."""
    sep = table["sep"]
    seps = [k for k, c in enumerate(body) if c == sep and (k == 0 or body[k - 1] != "\\")]
    if not seps:
        if table["style"] != "l":
            add(s, s + len(body), sep, table.get("nested", False))
        return
    bounds = [(-1, seps[0])] + [(seps[j], seps[j + 1]) for j in range(len(seps) - 1)]
    bounds.append((seps[-1], len(body)))
    for j, (a, b) in enumerate(bounds):
        start, end = a + 1, b
        nxt_style = None
        if j < len(bounds) - 1:  # text before a separator may end in the next cell's spec
            seg = body[start:end]
            sm = _CELL_SPEC.search(seg)
            if sm and sm.group(1):
                end = start + sm.start(1)
                spec = sm.group(1)
                nxt_style = spec[-1] if spec[-1] in "adehlmsv" else ""
            else:
                nxt_style = ""
        # j == 0: text before the first separator continues the previous cell.
        if table["style"] != "l":
            add(s + start, s + end, sep, table.get("nested", False))
        if nxt_style is not None:
            table["style"] = nxt_style


# --------------------------------------------------------------------------- filter


def _decode(data: bytes) -> tuple[str, str]:
    text, enc = read_text_upload(data, sig=True)  # #509 refusal + #571 line budget
    if text.lstrip().startswith("-----BEGIN PGP"):
        raise NotAsciiDocError(
            "This .asc file is an OpenPGP signature or key, not an AsciiDoc document."
        )
    return text, enc


def _units(text: str) -> list[tuple[dict, str, dict]]:
    out = []
    for slot in _slots(text):
        unit, imap = _unit_of(text[slot["start"] : slot["end"]])
        out.append((slot, unit, imap))
    return out


def _translatable(unit: str) -> bool:
    return any(c.isalpha() for c in strip_placeholders(unit))


@register
class AsciiDocFilter(Filter):
    fmt = "adoc"
    exts = ("asciidoc", "asc")

    def parse(self, data: bytes, provider: str | None = None) -> ParseResult:
        text, enc = _decode(data)
        check_unit_texts(text[s["start"] : s["end"]] for s in _slots(text))
        units: list[TextUnit] = []
        for _slot, unit, imap in _units(text):
            if _translatable(unit):
                units.append(TextUnit(p_index=len(units), text=unit, inline_map=imap))
        for meta in _header_meta(text):  # #733: appended after every body unit
            unit, imap = _meta_unit(meta["value"])
            units.append(
                TextUnit(p_index=len(units), text=unit, style=meta["style"], inline_map=imap)
            )
            check_segment_cap(len(units))
        check_unit_texts(u.text for u in units if u.style)
        skeleton = {
            "format": "adoc",
            "units": [{"p_index": u.p_index, "text": u.text, "style": u.style} for u in units],
        }
        return ParseResult(skeleton=note_source_encoding(skeleton, enc), units=units)

    def build(self, original: bytes, paragraph_texts: dict) -> bytes:
        return self._build(original, paragraph_texts, None)

    def build_localized(
        self, original: bytes, paragraph_texts: dict, target_locale: str | None = None
    ) -> bytes:
        return self._build(original, paragraph_texts, target_locale)

    def _build(self, original: bytes, paragraph_texts: dict, lang: str | None) -> bytes:
        raw = bytes(original)
        text = decode_text_lossless(raw, sig=True)
        out: list[str] = []
        attrs: dict[str, bool] | None = None
        pos = 0
        slots = [(slot, unit, imap) for slot, unit, imap in _units(text) if _translatable(unit)]
        for meta in _header_meta(text):  # #733: numbered after the body units
            unit, imap = _meta_unit(meta["value"])
            slots.append(({"start": meta["start"], "end": meta["end"], "meta": True}, unit, imap))
        order = sorted(range(len(slots)), key=lambda j: slots[j][0]["start"])
        for j in order:
            slot, unit, imap = slots[j]
            new = paragraph_texts.get(str(j))
            out.append(text[pos : slot["start"]])
            if new is None or new == unit:
                out.append(text[slot["start"] : slot["end"]])
            elif slot.get("meta"):
                out.append(_meta_render(str(new), imap) or text[slot["start"] : slot["end"]])
            else:
                if attrs is None:
                    attrs = _doc_attrs(text)
                rendered = _render(new, imap, slot["sep"], attrs, slot.get("nested", False), unit)
                at_line_start = slot["start"] == 0 or text[slot["start"] - 1] in "\r\n"
                if at_line_start and _BLOCK_START.match(rendered):  # #788: cells too
                    # A translation that opens with block syntax (a "== " title, a list
                    # marker, ".Title", "[attr]", "NOTE: ", "//", a delimiter...) would turn
                    # the paragraph into another block; {empty} is AsciiDoc's own guard.
                    rendered = "{empty}" + rendered
                rendered = _guard_kind(text, slot, rendered)
                out.append(rendered)
            pos = slot["end"]
        out.append(text[pos:])
        result = "".join(out)
        check_live(text, result)  # #863: a passthrough split around a code, say
        if lang:
            result = set_lang(result, lang)
        body = encode_text_lossless(result)
        return _BOM + body if raw.startswith(_BOM) else body


# --------------------------------------------------------------------------- #733 metadata
# The header's description / keywords attribute entries (Asciidoctor writes them to
# <meta name="description|keywords">). A value continues on the next line when it ends in
# " \" (Asciidoctor's line continuation); continued lines are joined with one space.
_META_ENTRY = re.compile(r":(description|keywords):(?:[ \t]+|$)")
_CONTINUED = re.compile(r"[ \t]\\$")
_META_ATTR_REF = re.compile(r"\\?\{[A-Za-z0-9_][A-Za-z0-9_-]{0,100}\}")


def _header_meta(text: str) -> list[dict]:
    """{start, end, style} of each description / keywords value in the document header
    (leading comments, then a title or attribute entries, until a blank line: the same
    header set_lang finds). An entry whose value holds a hard line break (" +" before a
    continuation) is left alone."""
    out: list[dict] = []
    lines = list(_lines(text))
    started = False
    i = 0
    while i < len(lines):
        s, e, body = lines[i]
        i += 1
        if not body.strip():
            if started:
                break
            continue
        if not started:
            if _LINE_COMMENT.match(body):
                continue
            sm = _SECTION.match(body)
            if not ((sm and sm.group(1) == "=") or _ATTR_ENTRY.match(body)):
                break
            started = True
        m = _META_ENTRY.match(body)
        if not m:
            while _CONTINUED.search(body) and i < len(lines):  # skip its continuation lines
                _s, _e, body = lines[i]
                i += 1
            continue
        parts = [body[m.end() :]]
        end = e
        while _CONTINUED.search(parts[-1]) and i < len(lines) and lines[i][2].strip():
            parts[-1] = parts[-1][:-1].rstrip()
            _s, end, nxt = lines[i]
            i += 1
            parts.append(nxt.strip())
        if any(p.endswith(" +") or p == "+" for p in parts[:-1]):
            continue  # hard line break inside the value
        value = " ".join(p.strip() for p in parts if p.strip())
        if any(c.isalpha() for c in _META_ATTR_REF.sub("", value)):
            out.append(
                {"start": s + m.end(), "end": end, "style": "meta:" + m.group(1), "value": value}
            )
    return out


def _meta_unit(value: str) -> tuple[str, dict]:
    """The unit text of a header value: attribute references are point tokens."""
    imap: dict = {}

    def point(m):
        imap[str(len(imap) + 1)] = m.group(0)
        return ph_point("x", len(imap))

    return _META_ATTR_REF.sub(point, value), imap


def _meta_render(translation: str, imap: dict) -> str:
    """A translated header value on ONE line: line breaks folded to spaces, tokens back
    to their attribute references, and a trailing backslash written as {backslash} so the
    value can never end in Asciidoctor's " \" line continuation."""
    out: list[str] = []
    pos = 0
    for m in code_tokens(translation, imap):  # #814.1: other tokens are text
        out.append(translation[pos : m.start()])
        pos = m.end()
        inner = m.group(0)[1:-1]
        val = imap.get(inner.lstrip("/")[1:])
        if isinstance(val, str) and not inner.startswith("/"):
            out.append(val)
    out.append(translation[pos:])
    t = " ".join("".join(out).split())
    n = len(t) - len(t.rstrip("\\"))
    if n:
        t = t[: len(t) - n] + "{backslash}" * n
    return t


_LANG_ENTRY = re.compile(r"^:lang:[ \t]*([^\r\n]*)$", re.MULTILINE)
_SAFE_LANG = re.compile(r"[A-Za-z]{2,8}(?:[-_][A-Za-z0-9]{1,8}){0,4}")


def set_lang(text: str, lang: str) -> str:
    """Declare the target language in the document header (``:lang:``, used by
    Asciidoctor for the HTML ``lang`` attribute). An existing header entry is
    rewritten; otherwise one is added at the end of the header, or a header holding
    only that entry is added at the top. A malformed locale changes nothing."""
    if not _SAFE_LANG.fullmatch(lang or ""):
        return text
    nl = _first_newline(text)
    # The header: leading comment lines, then a title or attribute entries, until a blank line.
    pos = 0
    header_start = None
    for s, e, body in _lines(text):
        if not body.strip():
            if header_start is None:
                pos = e
                continue
            break
        if header_start is None:
            if _LINE_COMMENT.match(body):
                continue
            sm = _SECTION.match(body)
            if (sm and sm.group(1) == "=") or _ATTR_ENTRY.match(body):
                header_start = s
            else:
                break
        pos = e
    if header_start is None:
        return f":lang: {lang}{nl}{nl}" + text
    head = text[header_start:pos]
    m = _LANG_ENTRY.search(head)
    if m:
        a, b = header_start + m.start(1), header_start + m.end(1)
        return text[:a] + lang + text[b:]
    return text[:pos] + f"{nl}:lang: {lang}" + text[pos:]


__all__ = ["AsciiDocFilter", "NotAsciiDocError", "set_lang"]
