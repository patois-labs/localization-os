"""The upgrade checklist (UPGRADING.md) and every release's `## Upgrade steps` keep one shape.

Self-hosters hand the repository to a coding agent and say "upgrade". The agent needs one
entry point (UPGRADING.md, linked from README.md and the top of llms.txt) and, per release
from 1.4.0 on, a section it can follow mechanically:

  ## Upgrade steps
  ### Before you upgrade / ### Upgrade / ### After you upgrade /
  ### Changes your clients and scripts may notice      (in this order, each once)
  #### U<n>. <title>                                   (numbered 1..N across the section, no gaps)
  Applies to: / Do: / Check: / If skipped:             (exactly these, in order, each non-empty)

`Applies to:` is `all` or groups of known install-type tokens (see UPGRADING.md section 2).
The release table in UPGRADING.md lists every docs/releases/1.*.md (and next.md, the
unreleased notes, when present).
Release notes before 1.4.0 (and pre-1.0 history) keep their free-form "Upgrade notes".

Hermetic: reads files only. Final line "RELEASE UPGRADE NOTES OK".
"""

import os
import re
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)

RELEASES = os.path.join("docs", "releases")
PARTS = (
    "Before you upgrade",
    "Upgrade",
    "After you upgrade",
    "Changes your clients and scripts may notice",
)
LABELS = ("Applies to:", "Do:", "Check:", "If skipped:")
TOKENS = frozenset(
    {
        "compose",
        "host",
        "sqlite",
        "postgres",
        "single-org",
        "multi-org",
        "proxy",
        "direct",
        "tailscale",
        "encrypted-uploads",
        "vendors",
        "oidc",
        "saml",
        "scim",
        "local-changes",
    }
)
FIRST_FORMATTED = (1, 4, 0)
_VERSION_FILE = re.compile(r"^(\d+)\.(\d+)\.(\d+)\.md$")
_STEP = re.compile(r"^#### U(\d+)\. (\S.*)$")
_EM_DASH = "—"


def _fail(msg):
    print("FAIL:", str(msg).encode("ascii", "backslashreplace").decode("ascii"))
    sys.exit(1)


def _read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read().replace("\r\n", "\n")


def formatted_release_files():
    """docs/releases files that must carry `## Upgrade steps`: versions >= 1.4.0, plus next.md."""
    out = []
    for name in sorted(os.listdir(RELEASES)):
        m = _VERSION_FILE.match(name)
        if (m and tuple(int(g) for g in m.groups()) >= FIRST_FORMATTED) or name == "next.md":
            out.append(name)
    return out


def check_applies_to(value):
    """Problems with one `Applies to:` value, [] when it is valid."""
    value = value.strip()
    if value == "all":
        return []
    if not value:
        return ["empty Applies to"]
    problems = []
    for group in value.split(" or "):
        tokens = [t.strip() for t in group.split(" + ")]
        for tok in tokens:
            if tok == "all":
                problems.append("`all` cannot be combined with other tokens")
            elif tok not in TOKENS:
                problems.append(f"unknown Applies to token {tok!r}")
        if len(set(tokens)) != len(tokens):
            problems.append(f"repeated token in group {group!r}")
    return problems


def _strip_fences(lines):
    """The lines with fenced-block contents blanked, so a `#` comment or a label-shaped line
    inside a code block is never read as structure. Returns (structural, original)."""
    out, fence = [], None
    for line in lines:
        stripped = line.lstrip()
        marker = re.match(r"(`{3,}|~{3,})", stripped)
        if fence is None and marker:
            fence = marker.group(1)
            out.append("")
            continue
        if fence is not None:
            if stripped.startswith(fence) and stripped.strip() == fence:
                fence = None
            out.append("")
            continue
        out.append(line)
    if fence is not None:
        raise ValueError("unclosed fenced block")
    return out


def check_upgrade_section(text):
    """Problems with a release file's `## Upgrade steps`, [] when it is valid."""
    lines = text.split("\n")
    try:
        struct = _strip_fences(lines)
    except ValueError as exc:
        return [str(exc)]
    starts = [i for i, ln in enumerate(struct) if ln.rstrip() == "## Upgrade steps"]
    if len(starts) != 1:
        return [f"expected exactly one '## Upgrade steps' heading, found {len(starts)}"]
    start = starts[0]
    end = next(
        (i for i in range(start + 1, len(struct)) if struct[i].startswith("## ")), len(struct)
    )
    body = list(range(start + 1, end))
    problems = []

    parts = [(i, struct[i][4:].strip()) for i in body if struct[i].startswith("### ")]
    if [name for _i, name in parts] != list(PARTS):
        problems.append(f"### parts must be {list(PARTS)} in order, found {[n for _i, n in parts]}")

    steps = [i for i in body if struct[i].startswith("#### ")]
    numbers = []
    for idx, i in enumerate(steps):
        m = _STEP.match(struct[i].rstrip())
        if not m:
            problems.append(f"bad step heading {struct[i]!r} (want '#### U<n>. <title>')")
            continue
        numbers.append(int(m.group(1)))
        stop = steps[idx + 1] if idx + 1 < len(steps) else end
        # a ### part heading also ends the step
        stop = min([p for p, _n in parts if p > i] + [stop])
        problems += [f"U{m.group(1)}: {p}" for p in _check_step(lines, struct, i + 1, stop)]
    if numbers != list(range(1, len(numbers) + 1)):
        problems.append(f"steps must be numbered U1..U{len(numbers)} with no gaps, found {numbers}")
    if not steps:
        problems.append("no steps")
    return problems


def _check_step(lines, struct, first, stop):
    found = []  # (label, line index)
    for i in range(first, stop):
        for label in LABELS:
            if struct[i].startswith(label):
                found.append((label, i))
    labels = [lab for lab, _i in found]
    if labels != list(LABELS):
        return [f"labels must be {list(LABELS)} in order, each once; found {labels}"]
    lead = [ln for ln in struct[first : found[0][1]] if ln.strip()]
    if lead:
        return [f"text before Applies to: {lead[0]!r}"]
    problems = []
    for n, (label, i) in enumerate(found):
        nxt = found[n + 1][1] if n + 1 < len(found) else stop
        value = (lines[i][len(label) :] + "\n" + "\n".join(lines[i + 1 : nxt])).strip()
        if not value:
            problems.append(f"empty {label}")
        if label == "Applies to:":
            if "\n" in lines[i][len(label) :].strip() or not lines[i][len(label) :].strip():
                problems.append("Applies to: must be on one line")
            problems += check_applies_to(lines[i][len(label) :])
    return problems


def release_table_links(upgrading):
    """The docs/releases/<file> names linked from UPGRADING.md's release table."""
    names = set()
    for line in upgrading.split("\n"):
        if line.startswith("|"):
            names.update(re.findall(r"\(docs/releases/([\w.-]+\.md)\)", line))
    return names


def test_entry_point_is_linked():
    if not os.path.isfile("UPGRADING.md"):
        _fail("UPGRADING.md is missing at the repository root")
    readme = _read("README.md")
    if "(UPGRADING.md)" not in readme:
        _fail("README.md does not link UPGRADING.md")
    if readme.index("(UPGRADING.md)") > readme.find("\n## ", readme.find("\n## ") + 1):
        _fail("README.md links UPGRADING.md only after its second section; keep it near the top")
    llms = _read("llms.txt")
    head = [ln for ln in llms.split("\n") if ln.strip()][:4]
    if not any("(UPGRADING.md)" in ln for ln in head):
        _fail("llms.txt does not point at UPGRADING.md at the top")
    print("  UPGRADING.md exists and README.md and the top of llms.txt link it")


def test_upgrading_names_every_token_and_rule():
    text = _read("UPGRADING.md")
    for tok in sorted(TOKENS):
        if f"`{tok}`" not in text:
            _fail(f"UPGRADING.md does not say how to read the install-type token `{tok}`")
    for must in (
        "Never skip a release",
        "Stop and report",
        "alembic stamp",
        "db backup-full",
        "db verify-backup",
        "db migrate",
        "db restore",
        "/health",
        "/ready",
    ):
        if must.lower() not in text.lower():
            _fail(f"UPGRADING.md no longer states {must!r}")
    template = _read(os.path.join(RELEASES, "README.md"))
    if "## Upgrade steps" not in template:
        _fail("docs/releases/README.md lost the upgrade section template")
    for tok in sorted(TOKENS):
        if f"`{tok}`" not in template:
            _fail(f"docs/releases/README.md does not list the token `{tok}`")
    print(f"  UPGRADING.md and the template name all {len(TOKENS)} install-type tokens")


def test_release_table_lists_every_release():
    linked = release_table_links(_read("UPGRADING.md"))
    want = {n for n in os.listdir(RELEASES) if re.match(r"^1\.\d+\.\d+\.md$", n)}
    if os.path.isfile(os.path.join(RELEASES, "next.md")):
        want.add("next.md")
    missing = sorted(want - linked)
    if missing:
        _fail(f"UPGRADING.md's release table does not list {missing}")
    print(f"  release table lists all {len(want)} release file(s)")


def test_formatted_releases_follow_the_shape():
    files = formatted_release_files()
    if not files:
        _fail("no release file at or after 1.4.0 (or next.md) to check")
    for name in files:
        text = _read(os.path.join(RELEASES, name))
        problems = check_upgrade_section(text)
        if problems:
            _fail(f"{name}: " + "; ".join(problems[:8]))
        section = text[text.index("## Upgrade steps") :]
        if _EM_DASH in section:
            _fail(f"{name}: an em dash in the upgrade steps")
        n = len(re.findall(r"^#### U\d+\. ", section, re.M))
        print(f"  {name}: Upgrade steps in shape ({n} steps)")
    if _EM_DASH in _read("UPGRADING.md"):
        _fail("UPGRADING.md has an em dash")


_GOOD = """# R

## Upgrade steps

### Before you upgrade

#### U1. Back up

Applies to: all

Do:

```bash
# compose
Check: this line is inside a block
```

Check: it passes.

If skipped: no way back.

### Upgrade

#### U2. Migrate

Applies to: compose + postgres or host + postgres

Do: run it.

Check: ok.

If skipped: broken.

### After you upgrade

Nothing to do.

### Changes your clients and scripts may notice

#### U3. Tell clients

Applies to: multi-org + encrypted-uploads

Do: tell them.

Check: they know.

If skipped: surprise.

## Known limitations
"""


def test_checker_catches_broken_sections():
    """The checker is a gate only if it fails on the shapes it forbids."""
    if check_upgrade_section(_GOOD):
        _fail(f"the valid sample was refused: {check_upgrade_section(_GOOD)}")
    mutants = {
        "gap in numbering": _GOOD.replace("#### U2. Migrate", "#### U4. Migrate"),
        "missing label": _GOOD.replace("Check: ok.\n", ""),
        "labels out of order": _GOOD.replace(
            "Do: tell them.\n\nCheck: they know.", "Check: they know.\n\nDo: tell them."
        ),
        "empty value": _GOOD.replace("If skipped: broken.", "If skipped:"),
        "unknown token": _GOOD.replace("multi-org + encrypted-uploads", "multiorg"),
        "all combined": _GOOD.replace("Applies to: all", "Applies to: all + sqlite"),
        "parts out of order": _GOOD.replace("### After you upgrade", "### Later"),
        "missing part": _GOOD.replace("### Changes your clients and scripts may notice\n", ""),
        "bad heading": _GOOD.replace("#### U1. Back up", "#### Step 1 Back up"),
        "prose before Applies to": _GOOD.replace(
            "#### U2. Migrate\n", "#### U2. Migrate\n\nSome prose.\n"
        ),
        "no section": _GOOD.replace("## Upgrade steps", "## Upgrade notes"),
        "unclosed fence": _GOOD.replace("Check: this line is inside a block\n```", "x"),
    }
    for name, text in mutants.items():
        if not check_upgrade_section(text):
            _fail(f"mutant not caught: {name}")
    print(f"  {len(mutants)} broken-section mutants all caught")


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
    print("RELEASE UPGRADE NOTES OK")


if __name__ == "__main__":
    main()
