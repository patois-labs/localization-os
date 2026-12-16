"""Neutral home for the hardened lxml parser used on untrusted XML uploads.

Lives in app/filters (always-on core) so a core file filter (TTML, ...) can share the SAME
parser posture as the feature-gated vendor XLIFF path without importing a `vendors` service
module (verify_features check 11, cross-feature reach). services/vendor_xliff delegates to
this factory, so the two parse paths cannot drift.
"""

from __future__ import annotations

import re

from lxml import etree


def make_hardened_parser() -> etree.XMLParser:
    """The hardened lxml parser for untrusted XML: NO external entity resolution, NO
    network, NO DTD load, NO huge-tree. Combined with a DOCTYPE prescan + post-parse
    docinfo assert, an XXE / billion-laughs payload cannot fetch a file, expand an entity,
    or exhaust memory."""
    return etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        dtd_validation=False,
        huge_tree=False,
    )


# #792: libxml2 takes quadratic time in the number of attributes (and namespace
# declarations) of ONE start tag: 40,000 `xmlns:pN` + `pN:a` pairs held a worker for 27 s
# in a 1.4 MB file, inside etree.fromstring, which no tree cap can interrupt. The budget is
# checked on the raw bytes before the parse (plain attributes are quadratic too: 40,000 in
# 0.4 MB took 9 s). Real tags carry a few dozen attributes (the widest in 5,000 real XML
# documents: 285). Only a run of 5 x MAX_TAG_ATTRIBUTES characters
# without a '<' can hold such a tag (an attribute is at least ` a=""`, and '<' cannot occur
# in an attribute value); in each, the attributes of the start tag itself are counted, so
# text that merely looks like attributes (escaped HTML in a value) is never counted.
MAX_TAG_ATTRIBUTES = 2048
_RUN = 5 * MAX_TAG_ATTRIBUTES
_ATTRS = r"""<[^\s/>!?<]+((?:\s+[^\s=/>]+\s*=\s*(?:"[^"]*"|'[^']*'))*)"""
_ONE = r"""\s+[^\s=/>]+\s*=\s*(?:"[^"]*"|'[^']*')"""
_LONG = "<[^<]{" + str(_RUN) + ",}"
_LONG_STR, _LONG_BYTES = re.compile(_LONG), re.compile(_LONG.encode())
_ATTRS_STR, _ATTRS_BYTES = re.compile(_ATTRS), re.compile(_ATTRS.encode())
_ONE_STR, _ONE_BYTES = re.compile(_ONE), re.compile(_ONE.encode())


def _wide_text(raw: bytes) -> str | None:
    """A UTF-16 or UTF-32 document as text (its ASCII markup is invisible to a byte scan).
    UTF-32 first (#1382): its little-endian forms also start like UTF-16-LE."""
    if raw[:4] in (b"\xff\xfe\x00\x00", b"<\x00\x00\x00"):
        return raw.decode("utf-32-le", "replace")
    if raw[:4] in (b"\x00\x00\xfe\xff", b"\x00\x00\x00<"):
        return raw.decode("utf-32-be", "replace")
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", "replace")
    if raw[:4] == b"<\x00?\x00" or raw[:2] == b"<\x00":
        return raw.decode("utf-16-le", "replace")
    if raw[:4] == b"\x00<\x00?" or raw[:2] == b"\x00<":
        return raw.decode("utf-16-be", "replace")
    return None


# #1209/#1213: every pre-parse budget counts markup on the bytes as they are ('<', run
# tags, attributes). libxml2 honours the declared encoding, so a part declared UTF-7 (where
# '<' is '+ADw-') or EBCDIC passes every count at about zero and is then parsed whole. An
# XML document is therefore refused unless its declared encoding writes ASCII markup as
# ASCII bytes (UTF-8, ASCII, ISO-8859-x, windows-125x, Shift_JIS, ...) or is a UTF-16 /
# UTF-32 form, which the budgets decode before counting. libxml2 reads the declaration
# however much blank space pads it and even when it is malformed, so the whole declaration
# is read leniently; one longer than MAX_XML_DECL_BYTES is refused (real ones are < 100).
MAX_XML_DECL_BYTES = 1024
_EBCDIC_XML = b"\x4c\x6f\xa7\x94"  # '<?xm' in EBCDIC, which libxml2 detects by itself
_WIDE_ENCODINGS = re.compile(
    r"(?:utf-?(?:16|32)|ucs-?[24]|iso-10646-ucs-[24]|unicode)(?:[-_]?[lb]e)?"
)
_DECL_ENCODING = re.compile(rb"""encoding\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s?>]*))""")
_ASCII_PROBE = (
    "<?xml version=\"1.0\"?><a:b c='d'>&#38;</a:b>\t\r\n!#%()*+,-./0123456789;=@[]_{|}ABCXYZabcxyz"
)


def _ascii_compatible(name: str) -> bool:
    import codecs

    low = name.strip().lower()
    if _WIDE_ENCODINGS.fullmatch(low):
        return True
    try:
        codec = codecs.lookup(low)
        return _ASCII_PROBE.encode(codec.name) == _ASCII_PROBE.encode("ascii")
    except (LookupError, UnicodeError, ValueError, TypeError):
        return False  # a codec Python does not know cannot be counted: refuse it


def _known_codec(name: str) -> bool:
    import codecs

    try:
        codecs.lookup(name.strip().lower())
        return True
    except (LookupError, ValueError, TypeError):
        return False


def _head_text(raw: bytes) -> bytes:
    """The first bytes of a document as ASCII-compatible bytes (UTF-16/32 decoded)."""
    head = bytes(raw[: 4 * (MAX_XML_DECL_BYTES + 8)])
    for bom, codec in (
        (b"\xff\xfe\x00\x00", "utf-32-le"),
        (b"\x00\x00\xfe\xff", "utf-32-be"),
        (b"<\x00\x00\x00", "utf-32-le"),
        (b"\x00\x00\x00<", "utf-32-be"),
        (b"\xff\xfe", "utf-16-le"),
        (b"\xfe\xff", "utf-16-be"),
        (b"<\x00", "utf-16-le"),
        (b"\x00<", "utf-16-be"),
    ):
        if head.startswith(bom):
            return head.decode(codec, "replace").encode("utf-8", "replace")
    return head


def unsafe_declared_encoding(raw: bytes | str) -> str | None:
    """Why a document's declared encoding defeats the byte-level markup budgets, or None
    when it is safe to count (#1209, #1213). Reads only the head of the document.

    Text is checked too (#1362, #1372): a caller that counted the text and then hands
    lxml text.encode("utf-8") has the declaration honoured unless its parser forces
    UTF-8 (the filters' text parsers do), so a declared UTF-7 hid every tag from the
    count. Unknown labels are refused too (#1561): iconv may know a label Python does
    not, and decode the delivered file differently. On bytes, a declared UTF-16/32 is accepted
    only when the bytes are written in it (#1418)."""
    text = isinstance(raw, str)
    if text:
        head = raw[: MAX_XML_DECL_BYTES + 8].encode("utf-8", "replace")
        wide = True
    else:
        wide = bool(sniff_codec(bytes(raw[:4])))
        head = _head_text(raw)
    if head.startswith(b"\xef\xbb\xbf"):
        head = head[3:]
    if head.startswith(_EBCDIC_XML):
        return "an EBCDIC encoding"
    head = head.lstrip(b" \t\r\n")
    if not (head.startswith(b"<?xml") and head[5:6] in (b" ", b"\t", b"\r", b"\n", b"?")):
        return None
    end = head.find(b"?>", 0, MAX_XML_DECL_BYTES)
    if end < 0:
        if len(head) >= MAX_XML_DECL_BYTES:
            return f"an XML declaration longer than {MAX_XML_DECL_BYTES} bytes"
        end = len(head)
    for m in _DECL_ENCODING.finditer(head, 0, end):
        name = (m.group(1) or m.group(2) or m.group(3) or b"").decode("latin-1")
        if not _ascii_compatible(name):
            return f'the encoding "{name[:40]}"'
        if not wide and _WIDE_ENCODINGS.fullmatch(name.strip().lower()):
            # #1418: an ASCII head naming UTF-16/32: libxml2 reads the rest as declared,
            # while every byte count above read it as ASCII (no run tag ever matched).
            return f'the encoding "{name[:40]}" but is not written in it'
    return None


def check_declared_encoding(raw: bytes | str, *, what: str = "This XML file") -> None:
    """Refuse a document whose declared encoding the markup budgets cannot count (UTF-7,
    EBCDIC, an unknown codec), before any parse. Raises InputLimitError (a ValueError)."""
    from app.filters.base import InputLimitError

    reason = unsafe_declared_encoding(raw)
    if reason:
        raise InputLimitError(
            f"{what} declares {reason}, which is not supported. Save it as UTF-8 and try again."
        )


def tag_budget_exceeded(raw: bytes | str) -> bool:
    """True when one start tag has more than MAX_TAG_ATTRIBUTES attributes (namespace
    declarations included), or when the declared encoding hides the tags from this count
    (#1213: fail closed)."""
    if isinstance(raw, str):
        return bool(unsafe_declared_encoding(raw)) or tags_exceed(raw)  # #1372
    if isinstance(raw, (bytes, bytearray, memoryview)):
        raw = bytes(raw)
        if unsafe_declared_encoding(raw):
            return True
        wide = _wide_text(raw)
        if wide is not None:
            raw = wide
    return tags_exceed(raw)


def tags_exceed(raw: bytes | str) -> bool:
    """The attribute count of tag_budget_exceeded on text that is already decoded (or
    ASCII-compatible bytes). Every start tag must lie whole in `raw`: zip_guard feeds it
    stretches that end just before a '<' (#1266)."""
    if isinstance(raw, str):
        long_re, attrs_re, one_re = _LONG_STR, _ATTRS_STR, _ONE_STR
    else:
        long_re, attrs_re, one_re = _LONG_BYTES, _ATTRS_BYTES, _ONE_BYTES
    if len(raw) < _RUN:
        return False
    for m in long_re.finditer(raw):
        tag = attrs_re.match(raw, m.start())
        if tag is None:
            continue
        for count, _a in enumerate(one_re.finditer(raw, tag.start(1), tag.end(1)), 1):
            if count > MAX_TAG_ATTRIBUTES:
                return True
    return False


def check_tag_budget(raw: bytes | str, *, what: str = "This XML file") -> None:
    """Refuse a file with more than MAX_TAG_ATTRIBUTES attributes (namespace declarations
    included) in one start tag, before any parse. Raises InputLimitError (a ValueError)."""
    from app.filters.base import InputLimitError

    check_declared_encoding(raw, what=what)  # #1209: the count below reads raw bytes
    if tag_budget_exceeded(raw):
        raise InputLimitError(
            f"{what} has a start tag with more than {MAX_TAG_ATTRIBUTES} attributes or "
            "namespace declarations; refused (it would take far too long to read)."
        )


#: What a streaming reader takes from the head of a document before it decides whether it
#: is XML and checks its declared encoding (the whole XML declaration, UTF-32 included).
XML_HEAD_BYTES = 4 * (MAX_XML_DECL_BYTES + 8)
_SNIFF = (
    (b"\xff\xfe\x00\x00", "utf-32-le"),
    (b"\x00\x00\xfe\xff", "utf-32-be"),
    (b"<\x00\x00\x00", "utf-32-le"),
    (b"\x00\x00\x00<", "utf-32-be"),
    (b"\xff\xfe", "utf-16-le"),
    (b"\xfe\xff", "utf-16-be"),
    (b"<\x00", "utf-16-le"),
    (b"\x00<", "utf-16-be"),
)


def sniff_codec(head: bytes) -> str | None:
    """How libxml2 / expat would read a document, from its first bytes: a UTF-16/32 codec
    name, "" for ASCII-compatible XML ('<' after an optional UTF-8 BOM and blanks), or
    None when it is not XML."""
    for bom, codec in _SNIFF:
        if head.startswith(bom):
            return codec
    body = head[3:] if head.startswith(b"\xef\xbb\xbf") else head
    body = body.lstrip(b" \t\r\n")
    if body.startswith(b"<") or (not body and head):
        return ""
    return None


class AttributeStream:
    """The #792 attribute budget over a document fed in chunks (#1266, #1238), so no
    whole copy is kept. A start tag cannot hold a '<', so every stretch that ends just
    before a '<' holds only whole tags; the tail from the last '<' is carried (as a list
    of pieces, joined once). An open tag that grows past _RUN characters is counted as
    far as it goes, each time its length doubles, so a tag of millions of attributes is
    refused before its '>' reaches a parser that is fed the same chunks."""

    def __init__(self, codec: str):
        import codecs

        self._dec = codecs.getincrementaldecoder(codec)("replace") if codec else None
        self._lt = "<" if codec else b"<"
        self._empty = "" if codec else b""
        self._carry: list = []
        self._carried = 0
        self._next = _RUN

    def feed(self, piece: bytes, final: bool = False) -> bool:
        """Take the next chunk; True when a start tag has too many attributes."""
        data = self._dec.decode(piece, final) if self._dec else piece
        if final:
            buf = self._empty.join([*self._carry, data])
            self._carry = []
            return bool(buf) and tags_exceed(buf)
        last = data.rfind(self._lt)
        if last < 0:
            if not self._carry:
                return False
            self._carry.append(data)
            self._carried += len(data)
            if self._carried < self._next:
                return False
            open_tag = self._empty.join(self._carry)
            self._carry = [open_tag]
            self._next = 2 * self._carried
            return tags_exceed(open_tag)
        buf = self._empty.join([*self._carry, data[:last]])
        self._carry = [data[last:]]
        self._carried = len(data) - last
        self._next = _RUN
        return bool(buf) and tags_exceed(buf)
