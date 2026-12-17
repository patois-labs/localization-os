# Releases

One file per release. 1.0.0 is the first open source release; 0.10.0 and 0.11.0 are kept as pre-open-source history.

| File | Audience | Content |
|---|---|---|
| `<version>.md` | Customers and evaluators | Plain-language release notes: highlights, what's new by area, security, changed or removed, upgrade notes for self-hosted installs, known limitations. No issue numbers, internal names or file paths. Also the body of the GitHub release. |

Rules:

- A release is an annotated tag `v<version>` on main. `pyproject.toml` `version` matches the tag; the running
  app reports `git describe` from the image build (`/app/RELEASE`, ADR 0007).
- Every claim is checked against the code or the merge record. No em dashes.
- A printable HTML copy of the notes can be attached to the GitHub release.

## The upgrade section (from 1.4.0 on)

Every `<version>.md` from 1.4.0 on ends its upgrade content with the section below, so that a person or a coding
agent can apply it mechanically from [UPGRADING.md](../../UPGRADING.md). Keep the other sections (Highlights,
Security, New limits and refusals, For developers, Known limitations) as prose. `tests/verify_release_upgrade_notes.py`
checks the shape.

Rules:

- The four `###` parts appear in this order, each exactly once. A part with nothing to do says so in one line of
  prose and has no steps.
- Steps are `#### U<n>. <imperative title>`, numbered 1, 2, 3 ... across the whole section, in the order they
  must be done.
- Each step has exactly the four labelled lines below, in this order, each with a value. `Do:` and `Check:` may
  continue in a fenced block. When a command differs by install type, the block has one comment line per type
  (`# compose`, `# host`) followed by that type's commands.
- `Applies to:` is `all`, or groups separated by ` or `, each group one or more of these tokens joined by ` + `:
  `compose`, `host`, `sqlite`, `postgres`, `single-org`, `multi-org`, `proxy`, `direct`, `tailscale`,
  `encrypted-uploads`, `vendors`, `oidc`, `saml`, `scim`, `local-changes`. UPGRADING.md says how to read each one.
- `Check:` names an exact command, URL or page and the expected result. `If skipped:` says what breaks.
- Every command, setting, route, CLI verb and UI label is checked against the code of the release.
- Add the release to the table in UPGRADING.md (migrations, Alembic head, before or after steps, breaking for
  clients).

Template:

````markdown
## Upgrade steps

Follow [UPGRADING.md](../../UPGRADING.md) for the order of work, the install-type words used in `Applies to:` and
the rollback procedure.

### Before you upgrade

#### U1. Back up the install with the app stopped

Applies to: all

Do:

```bash
# compose
docker compose run --rm --no-deps --entrypoint python app -m app.cli db backup-full /data/checkpoints/pre-upgrade.tar.gz
# host
./loc-tms db backup-full ./pre-upgrade.tar.gz
```

Check: `db verify-backup <archive>` exits 0 and its last line starts with `PASSED: archive integrity checks passed.`

If skipped: <what breaks, for example: no way back once the migrations ran>.

### Upgrade

#### U2. <imperative title>

Applies to: <tokens>

Do: <exact commands in a fenced block, or the exact UI path>

Check: <exact command, URL or page> shows <expected result>.

If skipped: <what breaks>.

### After you upgrade

#### U3. <imperative title>

Applies to: <tokens>

Do: <...>

Check: <...>

If skipped: <...>

### Changes your clients and scripts may notice

#### U4. <imperative title>

Applies to: <tokens>

Do: <what API, CLI, MCP or vendor integrations change; no server action>

Check: <...>

If skipped: <...>
````
