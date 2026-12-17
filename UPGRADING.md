# Upgrading Localization OS

This is the one ordered checklist for upgrading an existing self-hosted install. It is written so that a person or
a coding agent can follow it step by step. The details behind each step live in [docs/DEPLOY.md](docs/DEPLOY.md)
(the Compose upgrade, scan gate and rollback procedure) and [docs/BACKUP.md](docs/BACKUP.md) (what a backup holds
and how a restore works); this page links to them rather than repeating them.

## The rule

1. Find the installed version and the target version (section 1).
2. Identify the install type (section 2). Release steps say which install types they apply to.
3. Read the upgrade section of **every** release after the installed version, up to and including the target, in
   version order (section 5). Never skip a release, even one marked "no migration": its steps still apply.
4. Run the universal frame (section 3) once, and inside it the release steps in release order, then in step
   order (`U1`, `U2`, ...). Skip a step only when its `Applies to:` line does not match the install.
5. Run every step's `Check:`. **Stop and report** on any check that fails, any command that exits nonzero, and
   any output that differs from what the step expects. Do not improvise a fix and continue.
6. Never run `alembic stamp` (to `head` or any revision) to hide a gap between the database and the code. A gap is
   a STOP condition (see "Installation schema authority" in [docs/DEPLOY.md](docs/DEPLOY.md)).
7. Keep the pre-upgrade backup until the upgraded install has been accepted.

An install older than 1.0.0 predates the open source release: read "Notes for existing installs" in
[docs/releases/1.0.0.md](docs/releases/1.0.0.md) and "Installation schema authority" in
[docs/DEPLOY.md](docs/DEPLOY.md) before anything else, and stop if the database has no `alembic_version` table.

### Running the CLI

Commands below write `LOCOS` for the command-line tool. Pick the form for the install:

| Install | `LOCOS` means |
|---|---|
| Compose, app running | `docker compose exec app python -m app.cli` |
| Compose, app stopped (maintenance) | `docker compose run --rm --no-deps --entrypoint python app -m app.cli` |
| Host, macOS or Linux | `./loc-tms` (in the checkout) |
| Host, Windows | `loc-tms.cmd` or `.\loc-tms.ps1` (in the checkout) |

Run Compose commands from the deployment checkout with the same project name, `COMPOSE_FILE`, `COMPOSE_PROFILES`
and environment the install runs with. Under multi-org some CLI commands need `--operator` (with
`LOC_TMS_OPERATOR_KEY` set) or `--org <id>`; the CLI says so when it refuses. `PORT` below is the app's port
(8000 unless `.env` sets `PORT`).

## 1. Installed version and target version

Use the first form that works; they should agree.

| Source | Command | What you get |
|---|---|---|
| CLI (authoritative) | `LOCOS version` | The baked release, for example `v1.3.1`, `v1.3.1-4-gabc1234` (commits after a tag) or `1.3.1` (no baked release; falls back to `pyproject.toml`) |
| Release manifest | `LOCOS --json release manifest` | `version`, `tag`, `commit` and `alembic_head` of the running code |
| `/health` | `curl -fsS http://127.0.0.1:${PORT:-8000}/health` | `{"status":"ok","version":"1.3"}`: major.minor only (or `unknown`), never the patch |
| Container | `docker compose exec app cat /app/RELEASE` | The `RELEASE` value baked at build time; empty when the image was built without it. The image carries no version label |
| Checkout (host) | `grep '^version' pyproject.toml` | The version of the checked-out code, which is what runs only after a restart |

`/health` alone is never enough: use `version` or `release manifest`. Find the target version with
`git fetch --tags` and `git tag --list 'v*' --sort=-v:refname`; every tag `v<version>` has
`docs/releases/<version>.md`.

## 2. Identify the install type

Record each answer before you start; the `Applies to:` line of every step is written in these words.

| Token | Meaning | How to read it | Answer |
|---|---|---|---|
| `compose` / `host` | Runs from this repository's `docker-compose.yml`, or from a Python virtualenv on the host | `docker compose ps --services --status running` in the deployment folder | Lists `app`: `compose`. Otherwise `host` (a `.venv` and `run.py`) |
| `sqlite` / `postgres` | Database backend | `LOCOS db verify` | First line `db verify (sqlite):` is `sqlite`; `db verify (postgresql):` is `postgres` |
| `single-org` / `multi-org` | Several organizations isolated from each other on one install | `LOCOS config get multi_org_enabled` | `multi_org_enabled = 1` is `multi-org`; `0` is `single-org` |
| `proxy` / `direct` | A reverse proxy terminates TLS in front of the app | `docker compose ps --services --status running` (Compose) and `LOCOS config get trusted_proxy_ips` | `proxy` when the services include `proxy` (the bundled Caddy) or `trusted_proxy_ips` is not empty (your own proxy); otherwise `direct` |
| `tailscale` | The container's optional Tailscale sidecar runs (engine calls to a tailnet model server) | `docker compose exec app sh -c 'cat /proc/[0-9]*/comm 2>/dev/null \| grep -qx tailscaled && echo tailscale-on \|\| echo tailscale-off'` | `tailscale-on`. Host installs never run the sidecar |
| `encrypted-uploads` | Uploads are encrypted at rest | `LOCOS config get encrypt_uploads` | `encrypt_uploads = 1` |
| `vendors` | The install sends work to external vendors | `LOCOS vendor list` | At least one vendor row |
| `oidc` / `saml` / `scim` | Single sign-on and directory sync in use | `LOCOS config get sso_enabled`, `LOCOS config get saml_enabled`, `LOCOS config get scim_enabled` | The value `1` |
| `local-changes` | The install runs code changes of its own (for example its own MCP tools) | `git log --oneline v<installed>..HEAD` and `git status --short` | Any output |

(In the `tailscale` command, type the pipes without the backslashes; they are escaped only for this table.)

`Applies to:` holds `all`, or one or more groups separated by ` or `; a group is one or more tokens joined by
` + `, and applies only when every token in it matches. `compose + postgres or host + postgres` means "Postgres,
either install type". When a step's command differs by install type, its `Do:` block has one comment line per
type (`# compose`, `# host`) followed by that type's commands.

## 3. The universal frame

Every upgrade, whatever the releases in between, runs these steps in this order. The release steps slot in where
the frame says so.

1. **Read the release steps.** For every release from the one after the installed version up to the target, read
   its `## Upgrade steps` (or, before 1.4.0, its "Upgrade notes"). Write down the steps that apply to this
   install. Do every release's `### Before you upgrade` steps now, in release order.
2. **Stop the app and every other writer.** Block ingress first if the install is public.
   - Compose: `docker compose stop app`
   - Host: stop `run.py` (Ctrl+C in its terminal, or stop the service you run it under) and every
     `python -m app.worker` process.

   Check: `curl -fsS http://127.0.0.1:${PORT:-8000}/health` fails to connect.
3. **Take a full backup with the OLD code** (database, uploads and encryption keyfiles in one archive):

   ```bash
   # compose (the entrypoint is bypassed so nothing migrates before the backup)
   docker compose run --rm --no-deps --entrypoint python app -m app.cli db backup-full /data/checkpoints/pre-upgrade.tar.gz
   # host
   ./loc-tms db backup-full ./pre-upgrade.tar.gz
   ```

   On a release too old to have `backup-full`, use `db backup --full <archive>`. Details: section 0a of
   [docs/BACKUP.md](docs/BACKUP.md).
4. **Verify the backup and copy it off the data volume:**

   ```bash
   # compose
   docker compose run --rm --no-deps --entrypoint python app -m app.cli db verify-backup /data/checkpoints/pre-upgrade.tar.gz
   docker compose cp app:/data/checkpoints/pre-upgrade.tar.gz ./pre-upgrade.tar.gz
   # host
   ./loc-tms db verify-backup ./pre-upgrade.tar.gz
   ```

   Check: the command exits 0 and its last line starts with `PASSED: archive integrity checks passed.` On
   Postgres an `UNVERIFIED` result (for example because `pg_restore` is missing) is not a usable checkpoint: stop.
   Store the copy somewhere the upgrade cannot touch; it holds key material when secrets are keyfile-based
   (see [docs/SECRETS.md](docs/SECRETS.md)).
5. **Get the new code.** The checkout must be clean (`git status --short` prints nothing).

   ```bash
   git fetch --tags
   git checkout --detach v<target>
   # compose: bake the release identity into the image (docs/DEPLOY.md, section 0)
   export RELEASE="$(git describe --tags --always --dirty)"
   export RELEASE_COMMIT="$(git rev-parse HEAD)"
   export IMAGE_TAG="$RELEASE_COMMIT"
   ```

6. **Dependencies or image.**
   - Host: `.venv/bin/python -m pip install -r requirements.lock` (Windows: `.venv\Scripts\python.exe -m pip
     install -r requirements.lock`), plus the extra lock of every optional feature the install uses
     (`requirements-postgres.lock`, `requirements-saml.lock`, `requirements-ldap.lock`,
     `requirements-sqlcipher.lock`). Check: `.venv/bin/python -m pip install --dry-run -r requirements.lock`
     prints no line starting with `Would install`.
   - Compose: run the [Compose image scan gate](docs/DEPLOY.md#compose-image-scan-gate) for the new checkout. It
     builds, scans and pins every image. When a release asks for a rebuild without the layer cache, replace its
     build line with `docker compose build --pull --no-cache app`. Do not run its first-launch start command.

   Then run every release's `### Upgrade` steps, in release order.
7. **Migrations.** Before migrating, the code must have exactly one Alembic head and the database must be at a
   revision in its history:

   ```bash
   # compose
   docker compose run --rm --no-deps --entrypoint alembic app heads
   docker compose run --rm --no-deps --entrypoint alembic app current
   # host
   .venv/bin/python -m alembic heads
   .venv/bin/python -m alembic current
   ```

   `heads` must print exactly one revision. `current` must print one revision; no revision at all (a legacy
   database without `alembic_version`) is a STOP. Then migrate:

   ```bash
   # compose (SQLite or Postgres)
   docker compose run --rm --no-deps --entrypoint python app -m app.cli db migrate
   # host (SQLite or Postgres)
   ./loc-tms db migrate
   ```

   Who else runs them: on SQLite the first start runs `alembic upgrade head` itself (`init_db`), and the
   container entrypoint runs it on Postgres. A **host install on Postgres never migrates on start**, so
   `db migrate` is required there. Check: `LOCOS db verify` prints the row
   `alembic_revision ... OK ... DB is at head (<revision>)`, where `<revision>` equals `alembic_head` in
   `LOCOS --json release manifest` and the "Alembic head" of the target release in the table below.
8. **Start the app.**
   - Compose: run the scan gate's pin check, then `docker compose up -d --no-build --pull never`.
   - Host: start `run.py` (and the worker processes, if the install uses them) the way the install normally does.
9. **Health checks.** All of these must pass:

   | Check | Expected |
   |---|---|
   | `curl -fsS http://127.0.0.1:${PORT:-8000}/health` | `{"status":"ok","version":"<major.minor of the target>"}` |
   | `curl -fsS http://127.0.0.1:${PORT:-8000}/ready` | HTTP 200 and `"status":"ok"` |
   | `LOCOS version` | The target release |
   | `LOCOS db verify` | Last line `PASSED: no integrity failures found.` |
   | Sign in as an administrator and open `/admin/health` | `"status":"ok"`, and no `id_reuse_guard`, `host_pin` or `ingress_config: invalid ...` entry in `detail` |
   | Open a project, a document and a translation memory saved before the upgrade | They open and show their content |

10. **After-upgrade steps.** Run every release's `### After you upgrade` steps, in release order, then pass every
    release's `### Changes your clients and scripts may notice` to the people who run API scripts, CLI jobs, MCP
    agents and vendor integrations against this install.

### Rolling back

- **No migration ran** (every release in the range has "Migrations: no" in the table below, or the new code never
  started and `db migrate` never ran: `LOCOS db verify` still shows the old release's head): going back is safe by
  selecting the old code or image again. On Compose, the old image must pass the scan gate again before it serves.
- **A migration ran:** restore the backup. **Never run an old image or old code against a newer schema**, and
  never use an Alembic downgrade in place of a restore. With every writer stopped, restore with the new code's CLI,
  then select the old code or image:

  ```bash
  # compose
  docker compose stop app
  docker compose run --rm --no-deps --entrypoint python app -m app.cli db restore /data/checkpoints/pre-upgrade.tar.gz --yes
  # host
  ./loc-tms db restore ./pre-upgrade.tar.gz --yes
  ```

  On Postgres, `db restore` restores uploads and keyfiles, reports `PARTIAL` and exits 1: finish with the
  `pg_restore` command it prints before anything starts. The full procedure, including the scan gate for the old
  image, is "Upgrade" in [docs/DEPLOY.md](docs/DEPLOY.md); restore details are in [docs/BACKUP.md](docs/BACKUP.md).

## 4. How release upgrade sections are written

From 1.4.0 on, every release's notes end their upgrade section with `## Upgrade steps`, in four parts:
`### Before you upgrade`, `### Upgrade`, `### After you upgrade` and `### Changes your clients and scripts may
notice`. Each step is a `#### U<n>. <title>` with exactly four labelled lines: `Applies to:`, `Do:`, `Check:` and
`If skipped:`. The template is in [docs/releases/README.md](docs/releases/README.md), and
`tests/verify_release_upgrade_notes.py` holds every release to it. Releases before 1.4.0 use free-form
"Upgrade notes"; read them as written.

## 5. Releases

| Version | Migrations | Alembic head | Before or after steps | Breaking for API, CLI or MCP clients | Notes |
|---|---|---|---|---|---|
| 1.4.0 | yes (4, additive) | `e3b7c5a9d2f4` | yes | yes | [docs/releases/1.4.0.md](docs/releases/1.4.0.md) |
| 1.3.1 | no | `a6d2e9b4c1f7` | no | no | [docs/releases/1.3.1.md](docs/releases/1.3.1.md) |
| 1.3.0 | yes (1, additive) | `a6d2e9b4c1f7` | no | no | [docs/releases/1.3.0.md](docs/releases/1.3.0.md) |
| 1.2.0 | no | `e5a1c9d3b7f2` | yes | no | [docs/releases/1.2.0.md](docs/releases/1.2.0.md) |
| 1.1.0 | yes (7) | `e5a1c9d3b7f2` | yes | yes | [docs/releases/1.1.0.md](docs/releases/1.1.0.md) |
| 1.0.0 | first open source release | `f2c8a6d4b1e7` | yes | yes | [docs/releases/1.0.0.md](docs/releases/1.0.0.md) |

"Before or after steps" means steps beyond the universal frame (backup, dependencies or image, migrations, start,
health checks). Every release still needs the frame.
