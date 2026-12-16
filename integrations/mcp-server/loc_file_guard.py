"""Which local files a stdio MCP tool may read and upload (issue #755).

Over stdio the server has the user's real filesystem access and the MODEL writes the
`file_path` argument. Text the model read elsewhere (a web page, a CMS entry, a ticket)
can tell it to "translate ~/.aws/credentials"; without a guard that file is uploaded to
the install and its text may reach a cloud MT engine. So a caller-supplied path is read
only when ALL of these hold:

  * it resolves (symlinks followed) to a regular file INSIDE one of the allowed input
    folders: `LOC_STUDIO_INPUT_DIRS` (os.pathsep-separated absolute folders) when set,
    else the user's Documents and Downloads folders; the output folder
    (`LOC_STUDIO_OUTPUT_DIR`) is always allowed, so a downloaded result can be fed back;
  * no part of the path below that folder is a dotfile or a dot-directory
    (`.ssh`, `.aws`, `.env`, `.git`, ...);
  * its extension is one the receiving API route accepts (the caller passes the set);
  * it is no larger than the cap (`LOC_STUDIO_MAX_INPUT_BYTES`, default 100 MiB = the
    app's default MAX_UPLOAD_BYTES; images are capped lower by their caller), checked
    BEFORE reading and again on the bytes read.

Every refusal is a `FileRefused` whose text says what to do. Like registry.py this
module imports nothing from `app/` or `mcp` (stdlib only), so it is unit-testable alone.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

DEFAULT_MAX_BYTES = 100 * 1024 * 1024
ENV_DIRS = "LOC_STUDIO_INPUT_DIRS"
ENV_MAX = "LOC_STUDIO_MAX_INPUT_BYTES"


class FileRefused(ValueError):
    """A file_path the guard will not read. The message is user-facing."""


def default_roots() -> list[Path]:
    home = Path.home()
    roots = [home / "Documents", home / "Downloads"]
    one = os.environ.get("ONEDRIVE")  # Windows env names are case-insensitive
    if one:
        roots.append(Path(one) / "Documents")
    return roots


#: #1195: the spelling each allowed folder was configured with, when it differs from the
#: resolved folder (a symlinked Documents, /tmp -> /private/tmp). check() lets a path reach a
#: folder through these names; any other path lexically outside every folder is refused
#: before a filesystem call (a stat of /net/<host>/... can automount the host).
_ROOT_ALIASES: dict = {}


def configured_roots(output_dir: Path | None, override: list | None = None) -> list[Path]:
    """The allowed input folders, resolved, existing ones only, de-duplicated."""
    if override is not None:
        raw = [Path(str(p)) for p in override]
    else:
        env = (os.environ.get(ENV_DIRS) or "").strip()
        if env:
            raw = [Path(p.strip()) for p in env.split(os.pathsep) if p.strip()]
        else:
            raw = default_roots()
    if output_dir is not None:
        raw.append(Path(output_dir))
    out: list[Path] = []
    for p in raw:
        p = p.expanduser()
        if not p.is_absolute():
            continue  # a relative root would depend on the server's cwd: ignored
        try:
            r = p.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if r.is_dir() and r not in out:
            out.append(r)
        if r.is_dir():
            lexical = Path(os.path.normpath(str(p)))
            if lexical != r:
                _ROOT_ALIASES.setdefault(r, set()).add(lexical)
    return out


def max_bytes(default: int = DEFAULT_MAX_BYTES) -> int:
    env = (os.environ.get(ENV_MAX) or "").strip()
    if env:
        try:
            v = int(env)
        except ValueError:
            return default
        if v > 0:
            return v
    return default


def _norm_exts(exts) -> frozenset | None:
    if exts is None:
        return None
    return frozenset(str(e).lower().lstrip(".") for e in exts if str(e).strip())


def _network_path(text: str) -> bool:
    """A UNC or device path (``\\\\host\\share``, ``//host/share``, ``\\\\?\\UNC\\...``,
    ``\\\\.\\pipe``). Merely asking Windows whether one is a file connects to the host and
    sends the user's NTLM credentials (#1030), so this is decided from the text alone."""
    return text.replace("/", "\\").startswith("\\\\")


def _under_network_root(text: str, roots: list[Path]) -> bool:
    """Lexically, is the network path `text` inside an allowed root that is itself a network
    path (an input folder on a share the user configured)? No filesystem call."""
    norm = os.path.normcase(os.path.normpath(text.replace("/", "\\")))
    if norm.startswith("\\\\?\\") or norm.startswith("\\\\.\\"):
        return False  # a device or extended path: never an input file
    for r in roots:
        rs = str(r)
        if not _network_path(rs):
            continue
        base = os.path.normcase(os.path.normpath(rs.replace("/", "\\"))).rstrip("\\") + "\\"
        if norm.startswith(base):
            return True
    return False


def check(
    file_path: str,
    *,
    what: str,
    roots: list[Path],
    exts=None,
    cap: int = DEFAULT_MAX_BYTES,
    lexical_only: bool = False,
) -> Path:
    """Validate a caller-supplied path WITHOUT reading it. Returns the resolved path.

    `lexical_only` (#1191) runs only the checks that need no filesystem call (absolute,
    inside an allowed folder by name, no hidden part) and returns the normalized path: a
    plan that cannot apply the install's extension list must not learn whether a file is
    there or how big it is."""
    text = str(file_path or "").strip()
    if not text:
        raise FileRefused(f"No {what} path given.")
    if _network_path(text) and not _under_network_root(text, roots):
        # #1030: refused before any filesystem call (is_file would connect to the host)
        raise FileRefused(
            f"Refusing to read {text}: network and device paths are not read unless they are "
            f"inside a network folder listed in {ENV_DIRS}. Copy the {what} into an allowed "
            "local folder."
        )
    src = Path(text).expanduser()
    if not src.is_absolute():
        raise FileRefused(
            f"Pass an absolute path to the {what} (got {text!r}); relative paths depend on "
            "where the MCP server was started."
        )
    if not roots:
        raise FileRefused(
            f"Reading local files is not configured: none of the allowed input folders "
            f"exists. Set {ENV_DIRS} to the folder(s) holding your files."
        )
    allowed = ", ".join(str(r) for r in roots)
    outside = FileRefused(
        f"Refusing to read {src}: it is outside the allowed input folders ({allowed}). "
        f"Move or copy the {what} into one of them, or add its folder to {ENV_DIRS}."
    )
    # Security (#1020): the root and hidden checks run on the LEXICAL
    # path before the existence check, so a path outside the allowed folders (or a hidden
    # one inside them) gets the same refusal whether or not a file is there: the refusal
    # text is no file-existence oracle for the rest of the host.
    lex = Path(os.path.normpath(str(src)))
    lex_root = next((r for r in roots if lex == r or r in lex.parents), None)
    if lex_root is None:
        # #1195: a folder configured through an alias spelling (symlink, junction, 8.3 name)
        # is reachable through that spelling; #1503: the hidden check below then runs
        # against the alias, so an alias spelling is no existence oracle either.
        lex_root = next(
            (a for r in roots for a in _ROOT_ALIASES.get(r, ()) if lex == a or a in lex.parents),
            None,
        )
    if lex_root is None:
        raise outside  # #1195: refused before any filesystem call
    lex_hidden = [p for p in (*lex.relative_to(lex_root).parts, src.name) if p.startswith(".")]
    if lex_hidden:
        raise FileRefused(
            f"Refusing to read {src}: hidden files and folders ({lex_hidden[0]}) are never "
            "uploaded, because they usually hold credentials or settings."
        )
    if lexical_only:
        return lex
    allowed_exts = _norm_exts(exts)
    if allowed_exts is not None:
        # #1341: the extension list applies to the path as given BEFORE any filesystem call,
        # so a refused extension reads the same whether or not a file is there (and never
        # names a size); the resolved path is checked again below.
        _check_ext(src, src, allowed_exts, what)
    # #1504: resolve (links and '..' the way the kernel does) BEFORE asking whether a file is
    # there, and refuse anything that lands outside the folders or in a hidden part with the
    # same text whether or not it exists ('<dirlink>/..' or '<dirlink>/x' pointing outside).
    try:
        real0 = src.resolve(strict=False)
    except (OSError, RuntimeError):
        raise outside from None
    root0 = next((r for r in roots if real0 == r or r in real0.parents), None)
    if root0 is None:
        raise outside
    hidden0 = [p for p in (*real0.relative_to(root0).parts, src.name) if p.startswith(".")]
    if hidden0:
        raise FileRefused(
            f"Refusing to read {src}: hidden files and folders ({hidden0[0]}) are never "
            "uploaded, because they usually hold credentials or settings."
        )
    if not src.is_file():
        raise FileRefused(
            f"No {what} found at {src}. Pass an absolute path to a file on this machine "
            "(MCP tools cannot read chat attachments)."
        )
    real = src.resolve(strict=True)
    root = next((r for r in roots if real == r or r in real.parents), None)
    if root is None:
        raise outside
    rel_parts = real.relative_to(root).parts
    hidden = [p for p in (*rel_parts, src.name) if p.startswith(".")]
    if hidden:
        raise FileRefused(
            f"Refusing to read {src}: hidden files and folders ({hidden[0]}) are never "
            "uploaded, because they usually hold credentials or settings."
        )
    if allowed_exts is not None:
        _check_ext(real, src, allowed_exts, what)
    size = real.stat().st_size
    if size > cap:
        raise FileRefused(
            f"Refusing to read {src}: it is {size} bytes, over the {cap}-byte limit for a "
            f"{what} (set {ENV_MAX} to change the general limit)."
        )
    return real


def _check_ext(path: Path, shown_path: Path, allowed_exts, what: str) -> None:
    ext = path.suffix.lower().lstrip(".")
    if not ext or ext not in allowed_exts:
        shown = ", ".join("." + e for e in sorted(allowed_exts)[:40])
        more = " ..." if len(allowed_exts) > 40 else ""
        raise FileRefused(
            f"Refusing to read {shown_path}: a {what} must have one of these extensions: "
            f"{shown}{more}."
        )


def read(
    file_path: str,
    *,
    what: str,
    roots: list[Path],
    exts=None,
    cap: int = DEFAULT_MAX_BYTES,
) -> bytes:
    """`check`, then read at most cap + 1 bytes (the file may grow between the two)."""
    with open_checked(file_path, what=what, roots=roots, exts=exts, cap=cap) as fh:
        data = fh.read(cap + 1)
    if len(data) > cap:
        raise FileRefused(f"Refusing to read {file_path}: it grew past the {cap}-byte limit.")
    return data


def open_checked(file_path, *, what, roots, exts=None, cap=DEFAULT_MAX_BYTES):
    """#1624: validate and consume ONE handle, never reopen a checked name."""
    real = check(file_path, what=what, roots=roots, exts=exts, cap=cap)
    fh = None
    try:
        if os.name == "posix":
            # Walk the resolved absolute path without following any replaced component.
            # Starting at / also protects an allowed root's ancestors from link swaps.
            dfd = os.open(real.anchor, os.O_RDONLY | os.O_DIRECTORY)
            try:
                for part in real.parts[1:-1]:
                    child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dfd)
                    os.close(dfd)
                    dfd = child
                fd = os.open(real.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
            finally:
                os.close(dfd)
            fh = os.fdopen(fd, "rb")
        elif os.name == "nt":
            fh = open(real, "rb")  # noqa: SIM115 -- ownership transfers to the caller on success
            final = _windows_handle_path(fh)
            root = next((r for r in roots if r in final.parents), None)
            if root is None or any(p.startswith(".") for p in final.relative_to(root).parts):
                raise FileRefused("The input file moved outside the allowed folders; not read.")
            if exts is not None:
                _check_ext(final, real, _norm_exts(exts), what)
        else:
            raise FileRefused("Safe local file reads are unavailable on this platform.")
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > cap:
            raise FileRefused("The input is not a regular file within the size limit; not read.")
        return fh
    except (OSError, ValueError):
        if fh is not None:
            fh.close()
        raise FileRefused(
            "The input file changed or could not be safely opened; try again."
        ) from None


def _windows_handle_path(fh):
    import ctypes
    import msvcrt
    from ctypes import wintypes

    fn = ctypes.WinDLL("kernel32", use_last_error=True).GetFinalPathNameByHandleW
    fn.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    fn.restype = wintypes.DWORD
    handle = msvcrt.get_osfhandle(fh.fileno())
    size = fn(handle, None, 0, 0)
    if not size:
        raise OSError(ctypes.get_last_error(), "Cannot resolve input handle")
    buf = ctypes.create_unicode_buffer(size + 1)
    written = fn(handle, buf, len(buf), 0)
    if not written or written >= len(buf):
        raise OSError("Cannot resolve input handle")
    path = buf.value
    if path.startswith("\\\\?\\UNC\\"):
        path = "\\\\" + path[8:]
    elif path.startswith("\\\\?\\"):
        path = path[4:]
    return Path(path)
