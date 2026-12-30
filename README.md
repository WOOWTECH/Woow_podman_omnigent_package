# Woow Podman Omnigent

[![Podman](https://img.shields.io/badge/Podman-%E2%89%A54.9%20rootless-892CA0)](https://podman.io)
[![Quadlet](https://img.shields.io/badge/units-Quadlet%20%2B%20systemd-orange)](https://docs.podman.io/en/latest/markdown/podman-systemd.unit.5.html)
[![Omnigent](https://img.shields.io/badge/omnigent-0.23.0-blueviolet)](https://github.com/omnigent-ai/omnigent)
[![pi-coding-agent](https://img.shields.io/badge/pi--coding--agent-0.85.1-blue)](https://www.npmjs.com/package/@earendil-works/pi-coding-agent)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**English** · [繁體中文](README_zh-TW.md)

[Omnigent](https://github.com/omnigent-ai/omnigent), the open-source meta-harness, packaged
for rootless Podman as three cooperating containers supervised by systemd: **Postgres**, the
upstream **server**, and an **always-on runner** that offers the `pi` harness to every
session started from the web UI.

> ### Rotate the credentials that were committed
>
> Until this change, `quadlet/omnigent-postgres.container`, `-server.container` and
> `-runner.container` carried a database password and an admin username/password in plain
> text, and `install.sh` claimed that admin on first boot. **Those values are in the git
> history of a public repository and cannot be removed from it.** Any host that ran them
> must rotate both, now:
>
> ```bash
> scripts/rotate-secrets.sh --all      # rotate database, admin and operator passwords
> ```
>
> Treat any other system that used the same strings as exposed too. New installs generate
> their own credentials as podman secrets and never write them to disk in the clear.

---

## What you get

| | |
|---|---|
| **Web UI** | `http://127.0.0.1:8000/` by default; the front door is a tailnet or tunnel on the same host |
| **Server** | WOOW native MCP build of upstream `ghcr.io/omnigent-ai/omnigent-server:v0.23.0`, pinned by tag and image digest; no local build |
| **Database** | Its own `postgres:16.15-alpine3.24` container (digest-pinned) and volume, never published |
| **Runner** | Always-on sidecar with pi 0.85.1 and the `pi-code` wrapper, wired to `/data/pi-agent`; keeps its own login fresh and restarts its host daemon if it dies |
| **Secrets** | podman secrets generated at install: database password (file-mounted), `DATABASE_URL`, admin password (server only), operator password (runner only) |
| **Supervision** | `systemd --user` Quadlet units, a real readiness gate on Postgres, a 30 s health-refresh timer |

---

## Install

Rootless podman >= 4.9 (tested on 4.9.3) with systemd 255 and linger, plus `curl` and `jq`.

```bash
git clone https://github.com/WOOWTECH/Woow_podman_omnigent_package.git
cd Woow_podman_omnigent_package
scripts/install.sh                       # or: scripts/install.sh --port 18000
```

`scripts/install.sh` is idempotent. It:

1. checks the host (not root, podman >= 4.9, the Quadlet generator, a reachable
   `systemctl --user`) and enables linger;
2. creates `~/.config/omnigent/omnigent.env` (mode 0600) from
   [`config/omnigent.env.example`](config/omnigent.env.example) on the first run;
   `--port N`, `--bind ADDR`, `--pi-state MODE` and `--set KEY=VALUE` change a setting and
   save it there;
3. refuses to continue when a container named `omnigent-postgres`, `omnigent-server` or
   `omnigent-runner` exists that Quadlet does not manage (Quadlet starts containers with
   `podman run --replace`), when the chosen port is taken, or when an
   `omnigent-postgres-data` volume exists without the matching password secret;
4. renders [`quadlet/`](quadlet/) and [`systemd/`](systemd/) with the env file (`@@VAR@@`
   tokens, whitelist in `quadlet/render-vars`) and checks the result with the podman 4.9.3
   generator and `systemd-analyze --user verify` **before** anything is installed;
5. builds `localhost/woow-omnigent-runner:<VERSION>` when that tag is missing (`--rebuild`
   forces it, `--no-build` forbids it) and pre-pulls the pinned server and Postgres images;
6. creates the podman secrets if they are missing and always re-derives `DATABASE_URL` from
   the database password, so the two cannot drift;
7. installs only the files that changed and restarts only the units whose files changed;
8. lets the server pre-seed the admin from `OMNIGENT_ACCOUNTS_INIT_ADMIN_*` before serving
   requests, then invites and registers a non-admin operator on first boot; waits for both
   containers to be healthy and runs [`tests/smoke.sh`](tests/smoke.sh).

`scripts/install.sh --dry-run` renders and validates everything and reports what it would
change, without changing anything.

### First login

```bash
podman secret inspect --showsecret --format '{{.SecretData}}' omnigent-runner-password
```

Open the web UI (over your tailnet/tunnel, or `ssh -L 8000:127.0.0.1:8000 <host>` and
<http://localhost:8000>) and log in as the `OMNIGENT_RUNNER_USERNAME` from the env file.
This is the daily non-admin account; the runner uses it too, so its host is visible to you.
Keep `omnigent-admin-password` for account administration.
In private pi mode, give the runner its own pi login once. Open Pi's
interactive UI, type `/login`, and follow the provider's authorization flow:

```bash
podman exec -it omnigent-runner pi
```

### How the runner signs in

The runner is an ordinary Omnigent *host*. It logs in the way `omnigent login` does:
`POST /auth/login` with `issue_refresh`, stored with the CLI's own `store_token`, so the host
daemon renews its access token from a refresh grant instead of dropping offline when the
8 hour session token lapses. `omnigent-runner-loop` then watches over it every
`OMNIGENT_RUNNER_CHECK_INTERVAL` seconds (60 by default): it logs in again with the account's
password secret once the refresh grant has reached its absolute lifetime (the server's
`OMNIGENT_GRANT_MAX_LIFETIME_DAYS`: 365 days here, as on the WOOW PaaS server; upstream's
default is 30), and starts the host daemon again
if its process died. The password reaches the runner only as an environment variable and is
never printed or put on a command line.

**A host belongs to the account that registered it.** `GET /v1/hosts` lists only the caller's
own hosts, and launching on another account's host is a 403 (checked on 0.19.1 and 0.21.0).
Whoever the runner logs in as is the only account that sees this runner in the Host picker;
today that is the account named by `OMNIGENT_RUNNER_USERNAME`. A container that is recreated
(every `systemctl --user restart omnigent-runner` does that) registers a new host and leaves
the old one behind as *offline*.

### Settings

Edit `~/.config/omnigent/omnigent.env` and re-run `scripts/install.sh`, or use the settings page
(below) for the admin account, the URLs and the feature flags.

| Key | Default | Notes |
|-----|---------|-------|
| `OMNIGENT_BIND` | `127.0.0.1` | Publish address; a LAN IP is allowed, `0.0.0.0` is refused. |
| `OMNIGENT_PORT` | `8000` | Host port of the web UI. |
| `OMNIGENT_ACCOUNTS_BASE_URL` | *(empty)* | Public/tailnet URL for invite links and OAuth redirects. Empty lets upstream derive it. |
| `OMNIGENT_MCP_PUBLIC_BASE_URL` | *(empty)* | Complete external MCP base URL, see *Public MCP URL*. |
| `OMNIGENT_FEATURES` | `usage_page,harness_install` | Feature flags of the server, comma separated; `-name` turns a default off. An unknown name stops the server. |
| `OMNIGENT_ADMIN_USERNAME` | `admin` | Administrator, with the password in `omnigent-admin-password`; created (and made an admin) at install if missing. The runner never receives its password. |
| `OMNIGENT_RUNNER_USERNAME` | `operator` | Daily non-admin account; the runner logs in as this user. |
| `OMNIGENT_PI_STATE` | `private` | `private` (own volume) or `shared` (pi-web's `pi-agent-data`). |

#### Settings page: Cockpit, or `scripts/settings.py`

WOOWTECH Cockpit shows the options the WOOW Home Assistant add-on keeps on its Configuration tab
under **Tools → Applications → Omnigent → Settings**: admin username, admin password, base URL,
MCP public base URL and features (the add-on's `env_vars` has no counterpart). The page runs
this package's `scripts/settings.py`, from the checkout `install.sh` recorded in
`~/.config/omnigent/package-dir`; it works from a shell as well:

```bash
scripts/settings.py get                                   # settings, admin password state, last apply
echo '{"base_url": "https://omni.example.com"}' | scripts/settings.py apply
scripts/settings.py show-password                         # only while it is the account's password
```

`apply` checks every value first, stores a new admin password in `omnigent-admin-password`, then
runs `scripts/install.sh --set …` in a transient user unit (`omnigent-settings-apply`), so closing
the browser does not stop it. Progress and result are in
`~/.local/state/omnigent/settings-apply.json` (log: `settings-apply.log`), never with a password.
`scripts/backup.sh` keeps that state in the backup and `scripts/restore.sh` brings it back, so
after a restore the page shows the last apply as it was at the backup, never one made after it.
An empty or otherwise unchanged `apply` is refused; retry and admin synchronization use the bound actions below.

The admin account follows the settings at every `install.sh` (and so every upgrade), and the
later change wins, as in the add-on (0.1.29):

- A missing account is created as an admin with the stored password; the earlier admin account is
  left as it is. An existing member named there becomes an admin and gets the stored password.
- A password set here is applied, and everything signed in with the account's old password stops
  working: browser sessions, runner login grants and its MCP connection URLs.
- A password changed inside Omnigent (Account → Change password) after the stored one was
  applied is kept, and nothing is signed out. The page says so and cannot show it (Omnigent
  keeps only a hash). To set the password from the page again, type one, even the earlier one.
- To know what it applied last, `scripts/admin-sync.sh` keeps a record in `/data/admin-sync.json`
  on the server volume (an Omnigent password hash, never the password; it is in backups). The
  first `install.sh` after updating from 0.21.0-3 has no record: a different password is then
  kept and the stored one recorded as applied.
- Before it reads or changes the account, `scripts/admin-sync.sh sync` waits until a new process
  in omnigent-server resolves the database host and reaches its port, at most
  `OMNIGENT_ADMIN_SYNC_DB_WAIT` seconds (default 120; 0 skips the wait). On a first install,
  lookups of omnigent-postgres can fail for a while right after the runner container joins the
  network, although `/health` already answers. Each failed try is logged; after the bound it
  stops with `database-unreachable` and changes nothing.

**Settings → Sharing** in the web UI (admins only) overrides the server's sharing defaults
while it runs: the sharing mode, public access, the most a public link may do, and which new
sessions start public. Each override is a small file in `/data`, the directory of
`OMNIGENT_ADMIN_CREDENTIALS_PATH` (an old upstream name; no credentials file is written), so
it is on the `omnigent-server-data` volume, survives restarts and upgrades, and is in the
backup. An override wins over the unit's default: public access turned on there stays on
(despite `OMNIGENT_PUBLIC_SHARING=0`) until it is turned off there again.

### pi state: private or shared

- **private** (default): the runner gets `omnigent-pi-data`, a volume this package owns. It
  needs one interactive `pi` → `/login` inside the runner, it is backed up by `scripts/backup.sh`, and
  `uninstall.sh --purge` deletes it. Nothing is shared with pi-web, so there is no pi
  version skew.
- **shared** (`--pi-state shared`): the runner mounts **`pi-agent-data`**, the volume owned
  by [`Woow_podman_pi_agent_package`](https://github.com/WOOWTECH/Woow_podman_pi_agent_package),
  and sees pi-web's provider logins, sessions and skills. The runner unit then *references*
  that package's `pi-agent-data.volume` unit, so it gets a real
  `Requires=pi-agent-data-volume.service` and install.sh refuses the mode unless that unit is
  installed (a dangling reference would silently become an empty `systemd-pi-agent-data`
  volume on podman 4.9.3). This package never installs, labels, backs up or deletes
  `pi-agent-data`: **`--purge` cannot reach it.** Keep the pi versions of both deployments in
  step; the on-disk format is not versioned.

### Startup order

`omnigent-network` and the volume units come first, then `omnigent-postgres`, which only
becomes *active* once its `ExecStartPost=` gate sees Postgres accept TCP connections (podman
4.9.3 ignores `Notify=healthy`, so this gate is what makes `Requires=`/`After=` mean
anything), then `omnigent-server`, then `omnigent-runner`.

---

## Secrets

| podman secret | Carries | How the container gets it |
|---|---|---|
| `omnigent-postgres-password` | the database role password | `type=mount` + `POSTGRES_PASSWORD_FILE`, so it is not in `podman inspect` |
| `omnigent-database-url` | `postgresql+psycopg://omnigent:<password>@omnigent-postgres:5432/omnigent` | `type=env DATABASE_URL` on the server |
| `omnigent-admin-password` | the admin account password | `type=env OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD` on the server |
| `omnigent-runner-password` | the non-admin operator password | `type=env OMNIGENT_RUNNER_PASSWORD` on the runner |

All four are generated from `/dev/urandom` at install time, created through a pipe (never in
argv, logs or xtrace) and never overwritten by `install.sh`. The env file holds no passwords.

**Caveat (podman 4.9.3, verified):** a `type=env` secret *is* visible in `podman inspect` of
the running container, so `DATABASE_URL` and the account passwords can be read by anything that
can use this user's podman socket — including a podman MCP server, if one runs here. They
stay out of git, the unit files, `systemctl --user cat`, the create command and the journal.
The database password itself is file-mounted and not exposed that way.

Rotation:

```bash
scripts/rotate-secrets.sh --db       # ALTER ROLE + both database secrets + restart the server
scripts/rotate-secrets.sh --admin    # change admin password through the accounts API
scripts/rotate-secrets.sh --runner   # change operator password and restart the runner
scripts/rotate-secrets.sh --all      # db + admin + runner; two input lines without a TTY
```

---

## Tailnet HTTPS

The web UI is a plain React SPA, but a browser-trusted origin is still the right front door.
On whichever tailscale node this host runs (the WOOWTECH one is the `woow-tailscale`
container):

```bash
podman exec woow-tailscale tailscale serve --bg --https=9444 http://127.0.0.1:8000
```

Then set `OMNIGENT_ACCOUNTS_BASE_URL=https://<node>.<tailnet>.ts.net:9444` in the env file and
re-run `scripts/install.sh`, so invite links and redirects point at the name people use.

---

## Upgrade

```bash
git pull
scripts/upgrade.sh
```

Upgrading to `0.23.0-1` changes three things at once: the server image (Omnigent 0.21.0 to the
0.23.0 WOOW native MCP build), the database (one-way migrations on the server's first start)
and the runner image (rebuilt on the host for the new tag with `omnigent==0.23.0`; Pi stays
`0.85.1`). **Take the full backup first**: `scripts/upgrade.sh` takes it
(`backup.sh --stop --include-secrets`) before it installs anything, and that backup is the only
way back. During the upgrade omnigent-server and omnigent-runner are stopped and restarted
(more than once): sessions running on this host's runner are interrupted and agents connected to
this server reconnect. Building the runner image takes several minutes on a small host.

From **0.21.0-3 to 0.21.0-7**, `git pull` and `scripts/upgrade.sh` are the whole procedure; see
[From 0.21.0 to 0.23.0](#from-0210-to-0230) for the details. From **0.21.0-4 or earlier**,
install WOOWTECH Cockpit `2026.12.12.1` or later on the host first (`scripts/manage.py install`
from its checkout) and reload its settings page: an older Cockpit cannot retry or synchronize
saved administrator credentials with this package. From **0.21.0-2 or earlier** (before native
MCP), use the [upgrade and full rollback procedure](docs/mcp-upgrade-rollback.md).

The package pins the WOOW generic server `tag@digest` built from WOOWTECH/omnigent `164c61f` and
records that build in `config/server-image.json`: the image's embedded `WOOW_BUILD_RECEIPT.json`
joined with the registry index (source commit, wheel/UI hashes, supported architectures and build
run). `tests/dryrun.sh` checks that contract; `tests/smoke-container.sh` also checks the running
image and its embedded receipt. The server's WOOW build tag need not equal the upstream version.
The upgrades from `0.21.0-5` and `0.21.0-7` with data and the full rollback were run on
disposable amd64 CI runners in private Pi state; the rootless acceptance upgrades from
`0.21.0-2`. Not yet run on a production host, on arm64 or in shared Pi state.

`upgrade.sh` snapshots installed units and takes `backup.sh --stop --include-secrets` before
installing. A failed upgrade restores the old units and **leaves application writers stopped**.
It prints the matching `restore.sh --with-secrets` command. Restore the database, artifacts,
configuration and cookie secret together before starting the previous image; switching units
alone cannot undo an Alembic migration.

### Public MCP URL

Set `OMNIGENT_MCP_PUBLIC_BASE_URL` in `~/.config/omnigent/omnigent.env` to the **complete
external deployment base**, for example `https://agents.example.com/omnigent`. Include any
proxy prefix once; the package passes it unchanged and the core never appends
`OMNIGENT_WEB_BASE_PATH` to an explicit value. Do not append `/mcp` or a profile token.
The core requires HTTPS (HTTP only for localhost, 127.0.0.1 or ::1 development), and rejects
credentials, query strings, fragments and HA ingress paths. An empty or missing key uses the
trusted accounts base URL; the core adds the web base path only if that URL has no path.

After the approved upgrade, open **Settings → Admin → Omnigent MCP**, verify the linked
account with its password and copy the generated link. The UI uses the profile API's canonical
`connection_url`, including when the MCP origin differs from the Web UI origin. Profile URLs
are credentials: keep them out of access logs, screenshots and public test reports. The reverse
proxy must preserve MCP paths and support POST/GET/DELETE and streaming without requiring a
browser login cookie. This uses the existing server port, network and persistent data volumes.

### From 0.21.0 to 0.23.0

Package `0.23.0-1` brings the server to the Omnigent version the Home Assistant add-on ships
(0.23.0, the same WOOW native MCP wheel and web UI). On its first start the server runs 18 upstream
revisions plus one merge revision (19 new migration files): the upstream 0.22 and 0.23 migrations (workflows, session
journal, inbox items, memories, scheduled-task sources, kinds, shares and MCP services,
conversation family and sidebar state, comment anchors; two of the 18 are upstream merge points)
and the WOOW merge revision `zb4c5d6e7f80`. They are one-way:
`scripts/upgrade.sh` takes the checkpoint first, and the way back is the
[full rollback](docs/mcp-upgrade-rollback.md#full-rollback) with that checkpoint.

- The upgrade stops omnigent-server and omnigent-runner for the backup, pulls the new server
  image, rebuilds the runner image for the new tag on the host and restarts both: sessions that
  run on this host's runner are interrupted and the web UI is unavailable meanwhile.
- `OMNIGENT_FEATURES` stays `usage_page,harness_install`. 0.23.0 turns more features on by
  default; `custom_agents_settings_ui` is retired (ignored with a warning) and any other unknown
  name stops the server.
- Agents on native harnesses now use the harness's own shell and file tools instead of
  Omnigent's `sys_os_*` tools.
- `.github/workflows/omnigent-023.yml` runs a clean install, the upgrade from `0.21.0-5` and from
  `0.21.0-7` in a git checkout with real data (two accounts, sessions with items and grants, an
  agent, a paused automation, artifacts, the features setting and the Settings > Sharing
  choices), checks every record afterwards, has the runner do a trivial task through the server
  without any model, and then runs the full rollback back to the released package. Disposable
  amd64 runners in private Pi state only.

### From 0.19.1 to 0.21.0

The server migrates its schema on the first start: five additive revisions (new scheduled-task
columns and an index, a pull-request field on session metadata) that rewrite no existing row.
The migration is one-way, so take the dump first (`scripts/upgrade.sh` does). It was rehearsed
on two throwaway stacks:

- A copy of a live 0.19.1 database (3 users, 16 sessions, 97 session items, 4 hosts,
  16 agents) came up on 0.21.0 with every count unchanged and no errors in the server log.
- A 0.19.1 stack seeded with the admin, the operator, a second member, a paused automation and
  a registered runner: on 0.21.0 all three accounts log in with their old passwords, the
  automation keeps every field, stays paused and never ran, and gets `session_mode` "new"
  (each run starts a new session, as before). The 0.21.0 runner registers its host for the
  operator.

`OMNIGENT_FEATURES` stays `usage_page,harness_install`, both still valid names. pi 0.85.1 still
meets the 0.84.2 minimum. The 0.21.0 breaking changes (OpenCode 2.0, the desktop app on
macOS 13+) do not reach this package: the runner offers only pi.

### From 0.12.0 to 0.19.1

The server migrates its schema when it first starts on the old database, and the migration is
one-way, so take the dump first (`scripts/upgrade.sh` does). It was rehearsed on a throwaway
stack: a 0.12.0 database with an admin, a second account and a session came up on 0.19.1 with
all of them intact (the built-in agents went from 15 to 17) and no errors in the server log.
The runner image is rebuilt for omnigent 0.19.1; managed terminals need tmux >= 3.3, the image
has 3.5a. `OMNIGENT_FEATURES` stays `usage_page,harness_install`, both still valid names.

## Backup and restore

```bash
scripts/backup.sh                     # -> ~/backups/omnigent/<timestamp>/
scripts/backup.sh --include-secrets   # also database, admin and operator passwords (secrets.json, 0600)
scripts/backup.sh --stop              # stop writers before BOTH the database dump and volume exports
scripts/restore.sh ~/backups/omnigent/<timestamp> [--with-secrets]
```

The backup is a `pg_dump -Fc` of the database, an export of `omnigent-server-data`, an export
of `omnigent-pi-data` in private mode, and a checkpoint of the env and installed unit files.
`--stop` synchronously stops both writers even when activating or waiting to auto-restart,
verifies their processes/jobs/containers are stopped, and resumes only previously running
or starting units. Secrets use checksummed JSON so spaces, ` #`, quotes and newlines survive.

Before any service stop or data replacement, `restore.sh` validates every required password,
dump/archive checksums and formats, and requires the installed units and env to match the
checkpoint exactly, including image pins and Pi mode. Follow the [full rollback procedure](docs/mcp-upgrade-rollback.md#full-rollback)
to restore matching old units/config first. It then restores the database and volumes,
restarts the old services and health timer, and runs smoke. Restore refuses to start while a
settings apply is queued or running; afterwards the settings page shows the apply state saved in
the backup (none for a backup made by `0.21.0-6` or earlier). Legacy raw `secrets.env` can be
read losslessly, but backups without checkpoint unit metadata are refused. Unit drop-ins
require a separately verified procedure; automatic checkpoint capture refuses them.
`pi-agent-data` (shared mode) belongs to the pi-web package and is never backed up or restored here.

## Uninstall

```bash
scripts/uninstall.sh                   # stop and remove the units; keep volumes, secrets, images, env file
scripts/uninstall.sh --purge           # also delete the omnigent volumes, network and secrets
scripts/uninstall.sh --purge-images    # also remove the localhost/woow-omnigent-runner:* images
```

`--purge` is the only way these scripts delete data. It takes a final backup first and asks
you to type the app name (`--yes` skips the question). It never touches `pi-agent-data`.

## Converging a hand-edited install

The reference machine already runs omnigent as Quadlet - but from units that were written by hand
and then edited in place. The container names, the volumes (`omnigent-postgres-data`,
`omnigent-server-data`) and the network (`omnigent`) are already the ones this repo declares,
so there is **nothing to migrate**: no legacy container to rename or capture, no data to adopt
by any other name. This repo therefore ships no `migrate-legacy.sh`. What that host needs is a
**converge**, and the converge is `scripts/install.sh`: `ql_install_files` keeps a copy of every
foreign file with our name before writing ours, and `ql_apply_units` restarts only the units
whose file actually changed. It is the same path `Woow_podman_pi_agent_package` took on
the second host, where repointing a hand-edited `pi-web.container` at `%h`/`%t` cost 1.5 s.

```bash
scripts/converge.sh --check      # pre-flight + drift report + install.sh --dry-run
scripts/converge.sh              # backup, adopt the secrets, install.sh, verify, report
scripts/converge.sh              # again: "files changed : none", no downtime
scripts/converge.sh --status
scripts/converge.sh --rollback   # the previous unit files back, restarted on the old images
```

`scripts/converge.sh` never installs anything itself. It wraps that one `install.sh` call with
the evidence an operator needs around a live service:

**A pre-flight that refuses instead of guessing.** All three containers must exist, be running
and carry `PODMAN_SYSTEMD_UNIT=<name>.service`; anything else is a migration and is refused.
Both volumes must exist. The publish address, the port, the base URL, the admin username and
the pi-state mode are read off the running containers, never defaulted from this repo.

**A drift report, per file, before anything restarts.** It names what the hand-written units
carry that this repo does not. A file with none of those markers is reported as *no named
drift*, never as identical: `install.sh` compares bytes and will still rewrite it for a
difference the report has no name for (a missing `Label=`, a reordered key). The authoritative
list is the `[dry-run] would write` output of `--check`. On the reference machine the report names: floating tags (`postgres:16-alpine`,
`omnigent-server:latest`, `woow-omnigent-runner:latest`), `AutoUpdate=local`,
`Environment=POSTGRES_PASSWORD=…` and a `DATABASE_URL` with the password in it, no
`SuccessExitStatus=143`, and `Volume=pi-agent-data` as a bare name instead of a `.volume` unit.

**Secret adoption, which is the one thing that cannot be skipped.** The Postgres role's password
was set by `initdb` on the volume being adopted: only a secret holding *that* password opens it.
`converge.sh` reads it out of the running container and pipes it into `podman secret create` -
it never reaches argv, the journal or `set -x`. `install.sh` refuses to run when the volume
exists and the secret does not, on purpose; `converge.sh` is what satisfies that refusal.
`OMNIGENT_ADMIN_PASSWORD` is adopted the same way, so the server can verify the existing admin. `--check`
creates those two secrets as well - they are additive podman secrets derived from what is
already running, and without them `install.sh --dry-run` refuses to render anything, so a
`--check` that skipped them would validate nothing. It still touches no unit file, no
container and no service.

**A backup first, with checksums.** `~/backups/omnigent/converge-<timestamp>/` holds a real
`pg_dump -Fc` (a volume export of a live PGDATA is a torn copy), `pg_dumpall --roles-only`, an
export of both volumes, a copy of every unit file that is about to be overwritten, the
`podman inspect` and a `precheck.txt` - all in `SHA256SUMS`, `0700`/`0600`.

**Proof that the data was adopted.** A `.volume` adopts by *name*; that is only worth trusting
if the name still resolves to the same directory. Each volume's `CreatedAt` and mountpoint inode
are recorded before and asserted after. A mismatch fails the converge and rolls it back.

**A measured downtime.** A prober samples `/health` every 100 ms from outside; the gap between
the last success before the restart and the first one after it is what gets reported.

### `pi-agent-data` is not ours

In `OMNIGENT_PI_STATE=shared` the runner mounts `pi-agent-data`, the volume of
[Woow_podman_pi_agent_package](https://github.com/WOOWTECH/Woow_podman_pi_agent_package), which
`pi-web` - a live service on both hosts - also mounts. This package **references** that volume
unit and never owns it: it ships no `pi-agent-data.volume`, `install.sh` never stages one, and
nothing here starts, restarts, stops or removes `pi-agent-data-volume.service` or
`pi-web.service`. `converge.sh` records `pi-web`'s container id and `StartedAt` and the volume's
identity before and after, and fails the converge if either moved - so "pi-web was not
disturbed" is a measurement in the log, not an assumption. `tests/converge-model.local.sh` pins
all of that.

### Rollback

`scripts/converge.sh --rollback` restores **unit files only** and restarts the services.
It does not restore PostgreSQL, artifacts, configuration or the cookie secret. Do not use it
to downgrade a database migrated by the MCP release. Follow the
[full rollback procedure](docs/mcp-upgrade-rollback.md#full-rollback) with the matching backup
and old image digests. Keep previous images locally; a mutable tag alone is not a rollback pin.

### Re-running is safe, and it does not move the rollback point

A converge that changed nothing still takes a fresh backup (a `pg_dump` and a volume export
are worth having either way), but only a run that actually replaced a unit file becomes the
`--rollback` target. Otherwise the second, no-op run - the one you are told to make - would
silently replace the saved pre-converge units with the already-converged ones and destroy the
only way back.

### Afterwards

The adopted passwords were in the old unit files - plain text on disk, and in every backup of
them. Rotate with `scripts/rotate-secrets.sh --all`, then run `tests/smoke.sh`.

---

## Layout

```
Containerfile.runner    python 3.12.14 + Node 22 + pi + omnigent + pi-code (pinned bases)
VERSION                 <omnigent version>-<package revision>, the runner image tag
quadlet/                omnigent.network, omnigent-{postgres,server,pi}.volume,
                        omnigent-{postgres,server,runner}.container, render-vars
systemd/                omnigent-server-health.{service,timer}: 30 s health refresh
config/                 omnigent.env.example
rootfs/usr/local/bin/   pi-code (HOME-rescoping wrapper), omnigent-runner-loop (boot and
                        watchdog), omnigent-runner-login (login with a refresh grant)
scripts/                install, upgrade, uninstall, backup, restore, rotate-secrets,
                        render-args.sh; lib/quadlet-lib.sh (vendored, checksum-pinned)
scripts/converge.sh     a hand-installed Quadlet host -> these units: pre-flight, backup,
                        secret adoption, adoption proof, measured downtime, --rollback
scripts/converge-lib.sh the drift, backup, restore and downtime helpers it shares with tests/
tests/                  dryrun.sh (+ dryrun.local.sh, fixtures/), smoke.sh,
                        smoke-{container,pi-integration,runner-dialin}.sh, e2e/ (Playwright)
tests/runner-login.sh   the runner's login helper and watchdog against a fake auth server and
                        stub CLI commands (no container, no omnigent install)
tests/converge-model.sh shim-driven: drift, backup round trip, downtime, and the property
                        that defines a finished converge - the second run changes nothing
tests/shims/            podman and systemctl doubles (no container is created)
```

## Verifying a deployment

```bash
tests/dryrun.sh                    # renders the units and checks them; no containers
tests/runner-login.sh              # the runner's login and watchdog against doubles; no containers
tests/smoke.sh                     # units, health, loopback, admin login, runner registration
bash tests/smoke-container.sh      # three containers up, /health, pg_isready
bash tests/smoke-pi-integration.sh # pi version, pi-code wrapper, /data/pi-agent, OMNIGENT_PI_PATH
bash tests/smoke-runner-dialin.sh  # the runner reaches the server over the private network
```

`tests/e2e/` is a Playwright suite for the web UI; it needs `OMNIGENT_BASE_URL` and
`OMNIGENT_ADMIN_PASSWORD` from the environment and carries no credentials of its own.

## Operating

```bash
podman ps --format '{{.Names}}\t{{.Status}}'
journalctl --user -u omnigent-server -f
podman logs -f omnigent-runner                 # login, host registration, harness activity
systemctl --user restart omnigent-server       # the runner follows through Requires=
```

## Security posture

- **Loopback publish** by default; the outward door is a tailnet or tunnel on this host.
- **Postgres is never published** and only reachable on the private omnigent network.
- **Pinned images**: the server and Postgres are referenced by tag and digest, the runner base
  image by tag.
- **No plaintext credentials** in the repo, the units or the journal (see Secrets).
- **`OMNIGENT_AUTH_ENABLED=1`**: the built-in accounts flow. Do not set it to `0` on anything
  reachable beyond this host.
- **First boot**: the server pre-seeds the admin before it accepts requests, closing the
  unauthenticated `/auth/setup` window. The runner receives only the non-admin operator secret.
- **Capabilities**: the server and runner drop all Linux capabilities; Postgres keeps only
  `CHOWN`, `DAC_OVERRIDE`, `FOWNER`, `SETGID` and `SETUID` for its entrypoint.
- **Sharing and grants**: public sharing is off unless an admin turns it on in Settings →
  Sharing; refresh grants expire 365 days after approval, as on the WOOW PaaS server.
- **UserNS keep-id** on the runner, so pi's files on the volume stay owned by the host user.

## Related packages

- [`Woow_podman_pi_agent_package`](https://github.com/WOOWTECH/Woow_podman_pi_agent_package) — pi-web; owns the `pi-agent-data` volume used by shared mode
- [`Woow_podman_code_server_package`](https://github.com/WOOWTECH/Woow_podman_code_server_package) — code-server + the same `pi-code` wrapper
- [`Woow_podman_opendesign`](https://github.com/WOOWTECH/Woow_podman_opendesign) — OpenDesign
- [Omnigent (upstream)](https://github.com/omnigent-ai/omnigent) — Apache 2.0 meta-harness

## License

MIT

#### Bound settings actions (0.21.0-5)

`get` advertises `bound_actions: 1` when this package supports explicit actions. Invoke
`scripts/settings.py action` with JSON on stdin:

- `{"operation":"retry","id":"<observed failed or interrupted run id>"}` retries only that run.
- `{"operation":"sync-admin","id":null,"state":"idle","admin":"missing","username":"admin"}`
  applies the saved admin settings explicitly; use the observed run id and state when there is a last run,
  and `admin` must match the observed `pending` or `missing` state. The username is the observed admin username.

The settings lock serializes requests; the last-run identity and, for admin sync, account state are checked again
while holding it. An old package does not implement `action` and must be treated as unsupported, never retried via
`{}`. The new package refuses unbound `apply {}` with `bound-action-required`, including when an old UI or helper
sends one; the old UI displays the accompanying upgrade guidance. A request that names settings whose values are
already stored is answered with `no-change`. Normal apply requests with actual changes continue to work. Old Cockpit
versions therefore cannot retry a failed run or synchronize saved admin credentials with this package: upgrade
Cockpit to `2026.12.12.1` or later (the bound-action UI and helper), reload the settings page, then explicitly
select the observed action.
With an old package, update the package as well; the new UI refuses to fall back to the ambiguous old behavior.
An old UI paired with an old package still has that unsafe legacy behavior until both are upgraded. The capability
is a version contract, not an integrity attestation of account-controlled package code. The account may also
change independently after its state is checked. The admin action runs the full installer, which can pull images,
change units, restart services and provision accounts and services.
