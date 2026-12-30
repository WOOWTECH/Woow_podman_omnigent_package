# Changelog

Versions are `<omnigent version>-<package revision>`, the same string as `VERSION` and the tag
of the runner image.

## 0.23.0-1 — unreleased

**Take a full checkpoint before updating** (`scripts/upgrade.sh` takes it). The server runs 18
upstream revisions plus one merge revision on its first start (19 new migration files): the upstream 0.22 and 0.23
database migrations and the WOOW merge revision `zb4c5d6e7f80`. They are one-way: the way back is the
[full rollback](docs/mcp-upgrade-rollback.md#full-rollback) with the pre-upgrade backup.

- **Omnigent 0.21.0 → 0.23.0, the version the Home Assistant add-on ships** (add-on 0.1.25 and
  later). The server is the generic WOOW native MCP build `0.23.0-mcp.1` from WOOWTECH/omnigent
  `164c61f` (run 45106559096, attempt 2): the same wheel (`2ab28336…`) and web UI as the add-on,
  in the `server` variant on `ghcr.io/omnigent-ai/omnigent-server:v0.23.0`, pinned by tag and
  multi-arch digest `sha256:70d22fed…`. `config/server-image.json` is that build's receipt: the
  image's own `WOOW_BUILD_RECEIPT.json` joined with the registry index, as the producer's
  manifest step writes it. The runner installs `omnigent==0.23.0`; Pi stays `0.85.1`.
- Existing MCP profile URLs and revocations are kept (the MCP table is not changed).
- Upstream highlights: automations from schedules, Jira, Slack, GitHub, Linear or PagerDuty,
  shareable read-only; `@` tags sessions and files in the composer; session grids and workspace
  content search are on by default; `/rewind` in Claude chats; better pull request review.
- 0.23.0 turns on more features by default (automations, the user inbox, session grids, sidebar
  grouping, workspace content search and others). `OMNIGENT_FEATURES` stays
  `usage_page,harness_install`; write `-<name>` to turn a default off. `custom_agents_settings_ui`
  is retired: the server ignores it with a warning. Any other unknown name stops the server.
- Agents on native harnesses use the harness's own shell and file tools instead of Omnigent's
  `sys_os_*` tools (upstream breaking change). A runner on omnigent 0.20.0 or 0.21.0 still
  connects to this server.
- Tests: `tests/rootless-legacy-fixtures.py` knows the three package heads and accepts fields a
  newer version adds to a record, never a changed or dropped one; the rootless acceptance
  upgrades 0.21.0-2 to this version. New `.github/workflows/omnigent-023.yml`: a clean install,
  the README upgrade from 0.21.0-5 and from 0.21.0-7 with real data and the full rollback back
  (`tests/release-upgrade-ci.sh`), and a trivial task the runner does through the server without
  any model (`tests/runner-task.py`).
- Fix: the runner image no longer depends on the umask of the checkout it is built from.
  `scripts/install.sh` builds with the checkout as the build context; a checkout made under
  umask 077 gave a 0700 `/usr` in the image and the runner could not start (`exec /usr/bin/tini:
  Permission denied`). `COPY --chmod=0755 rootfs/ /`; a normal checkout gives the same file list
  and modes as before (`tests/runner-build-modes.sh`, `.github/workflows/runner-build-modes.yml`).
  The errexit lint of `tests/release-upgrade-ci.sh` also catches `x && stage ...` and continued
  lines, and runs in `scripts-ci.yml`.

## Unreleased (0.21.0 line, carried into 0.23.0-1)

- **The health refresh no longer fails right after a restart of omnigent-server.**
  `omnigent-server-health.service` (run every 30 s by its timer) failed when it ran while
  omnigent-server was still in its 30 s start period, as after `scripts/backup.sh --stop`, which
  `scripts/upgrade.sh` runs first: the user manager showed a failed unit ("degraded") for up to
  30 s after every upgrade, until the next run. A failing check whose container health is still
  `starting` now passes the refresh; after the start period a failing check still fails the unit.
  `tests/health-refresh.sh` (workflow `health-refresh`) runs the unit on a real rootless podman
  against stand-in containers, with the earlier unit as a control that must fail.

- **First installs no longer fail at the admin settings when the database name does not resolve
  yet.** `scripts/admin-sync.sh sync` (run by `install.sh`) first waits until a new process in
  omnigent-server resolves the database host and reaches its port, at most
  `OMNIGENT_ADMIN_SYNC_DB_WAIT` seconds (default 120), and logs each failed try; after that it
  stops with code `database-unreachable` before reading or writing anything. On clean GitHub
  runners 3 of 4 first installs had failed with `could not apply the admin settings
  (OperationalError)`: lookups of omnigent-postgres from new processes in omnigent-server failed for
  20 to 50 s after the runner container joined the network, while `/health` already answered.
  `status` never waits.

## 0.21.0-7 — 2026-12-28

- **A restore brings back the settings apply state of its backup.** After `scripts/restore.sh`
  (also as step 5 of the full rollback), `scripts/settings.py get` and the Cockpit settings page
  reported an apply made after the backup as the last apply. `backup.sh` now keeps the apply state
  (`settings-apply.json`, never a password) in the backup directory. `restore.sh` refuses to start
  while an apply is queued or running, shows no last apply while it replaces the data, and when
  it has completed shows the saved state: an apply that had failed before the backup can still be
  retried, a saved apply that was queued or running shows as interrupted, and an apply made after
  the backup can no longer be retried. A failed restore shows no last apply. A backup made by
  0.21.0-6 or earlier has no saved state; after restoring one the page shows no last apply. The
  restore has to run from a checkout with this change (the candidate checkout in a rollback).
  The README upgrade from 0.21.0-6 to this change and the full rollback back to 0.21.0-6 were run
  once on a disposable amd64 VM in private Pi state, not on a production host or arm64.
- Upgrading from 0.21.0-6 or 0.21.0-5 with `git pull` and `scripts/upgrade.sh` keeps the pinned
  server image, the database schema (no migration), data volumes and secrets. `Containerfile.runner`
  and `rootfs/` are unchanged, so the new runner tag `0.21.0-7` has the same content as `0.21.0-6`;
  it is built on the host during the upgrade if absent (mostly from the build cache), and services
  may restart.
- Verification wording: the README upgrade from 0.21.0-5 to 0.21.0-6 (`git pull`,
  `scripts/upgrade.sh`), the full rollback back to 0.21.0-5 by docs/mcp-upgrade-rollback.md
  (`restore.sh --with-secrets` of the pre-upgrade backup) and the upgrade forward again were run
  once on a disposable amd64 VM in private Pi state. This replaces the 0.21.0-5 note that a
  rollback on a real host had not been verified; none of it has been run on a production host,
  on arm64 or in shared Pi state.

## 0.21.0-6 — 2026-12-28

- **Features follow the PaaS feature list rule.** The settings page accepts the feature names the
  PaaS service settings accept: lowercase letters, digits and `_`, at most 64 characters each
  (`-name` turns a default feature off), separated by ASCII or full-width commas（，）. Upper case
  ASCII is lowered, repeated names are dropped, and a list of more than 32 names is refused
  (`features-too-many`). The stored value is
  always written with ASCII commas. `install.sh` checks the same 64-character limit (Omnigent
  refuses to start with a name it does not know, so a longer stored name never ran).
- A settings request that names settings whose values are already stored (for example the same
  feature flags, in the same order, written with full-width commas or in upper case) is now
  answered with `no-change`
  （「設定沒有變更。」）instead of `bound-action-required` and its "update Cockpit" guidance. Only the
  empty request `apply {}` is still refused with `bound-action-required`. Nothing is written in
  either case.
- Upgrading from 0.21.0-5 with `git pull` and `scripts/upgrade.sh` keeps the pinned server image,
  the database schema (no migration), data volumes and secrets. `Containerfile.runner` and
  `rootfs/` are unchanged, so the new runner tag `0.21.0-6` has the same content as `0.21.0-5`; it
  is built on the host during the upgrade if absent (mostly from the build cache), and services
  may restart. From 0.21.0-4, the Cockpit note of 0.21.0-5 below still applies.

## 0.21.0-5 — 2026-12-12

- **Install WOOWTECH Cockpit 2026.12.12.1 or later on the host first.** Its settings page
  (WOOWTECH/Woow_cockpit#35) sends the bound actions below. This package refuses the empty
  request that older Cockpit pages send to retry a failed or interrupted apply or to synchronize
  the saved admin credentials, so with an older Cockpit those two actions fail with upgrade
  guidance (normal changes still apply). On each host an administrator runs
  `scripts/manage.py install` from the Cockpit checkout and reloads the settings page, then
  upgrades this package.
- **Bound settings actions.** Settings retry and admin synchronization use explicit actions
  (`scripts/settings.py action`) tied to the observed operation and account state, checked again
  under the settings lock; `get` advertises `bound_actions: 1`. Requests without an effective
  change, including legacy `apply {}`, are refused with `bound-action-required`. Direct clients
  must move to the explicit action protocol. Packages before 0.21.0-5 keep their ambiguous empty
  request behavior until upgraded.
- Fix the first settings apply when its transient unit does not yet exist. The unit must be
  explicitly absent or idle; an unreachable user manager or a unit in transition is refused.
- Upgrading from 0.21.0-4 with `git pull` and `scripts/upgrade.sh` keeps the pinned server image,
  the database schema (no migration), data volumes and secrets. The new runner tag `0.21.0-5` is
  built on the host during the upgrade if absent, and services may restart. The existing backup
  and rollback procedure still applies.
- The rootless acceptance (amd64/arm64 × private/shared Pi state: 0.21.0-2 to 0.21.0-5 with the
  forced-failure and checkpoint restores) and the amd64 guest cold boot passed on disposable CI
  runners at `4a10597`, whose code this release ships unchanged. An upgrade from 0.21.0-4 and a
  rollback on a real host have not been verified.

## 0.21.0-4 — 2026-12-09

- **Settings page.** `scripts/settings.py` (get, apply, show-password) gives the options the
  WOOW Home Assistant add-on keeps on its Configuration tab: admin username and password,
  base URL, MCP public base URL and features (new `OMNIGENT_FEATURES`, same default as before).
  WOOWTECH Cockpit's application page uses it; `install.sh` records the checkout in
  `~/.config/omnigent/package-dir` for that. An apply runs `install.sh --set …` in a transient
  user unit and reports progress; a failed or interrupted apply can be run again.
- **The admin account follows the settings at every install and upgrade**
  (`scripts/admin-sync.sh`, run in the server container): a missing account is created as an
  admin, a changed password is applied, and a password changed inside Omnigent later is kept
  (the later change wins, as in the add-on 0.1.29). Before, `OMNIGENT_ADMIN_USERNAME` and the
  secret were read only on the first start, and a password changed in Omnigent failed the
  smoke test of the next upgrade. `tests/smoke.sh` accepts that state.
- Upgrading from 0.21.0-3 with `git pull` and `scripts/upgrade.sh` keeps the pinned server
  image and the database schema (no migration). The new runner tag `0.21.0-4` is built on the
  host during the upgrade (about 5 minutes on a small host) and the runner restarts on it. For
  existing env files the server unit renders as before (the feature flags render to the value
  that was fixed in the unit).
- The real rootless acceptance (amd64/arm64 × private/shared Pi state) now upgrades 0.21.0-2 to
  0.21.0-4, which includes the 0.21.0-3 migration and rollback exercises; its new
  `settings-page` stage applies a typed password through `scripts/settings.py`, waits for the
  background apply and logs in with the new password.

## 0.21.0-3 — 2026-11-21

- Package native MCP on upstream core/host 0.21.0 with the verified WOOW generic server
  image from source `459340b`, CI run `44896274348` attempt `1`, and its unchanged receipt.
- Pass the complete `OMNIGENT_MCP_PUBLIC_BASE_URL` through to the server, including its proxy
  prefix. Existing env files default to empty. Profile creation returns the canonical URL.
- Check package revision separately from core version, and verify source commit, wheel/UI
  hashes, OCI revision and pinned digest against the actual runtime in CI/container smoke.
- Stop both writers unconditionally before the database dump and volume exports, verify
  unit/process/job/container state, and resume only previously running or starting units.
  Failed upgrades restore units and leave writers stopped for full checkpoint restoration.
- Store secrets losslessly in checksummed private JSON. Validate all required secrets and
  dump/archive checksums/formats before stopping services or replacing data.
- Capture installed units/config and refuse restore unless they match the checkpoint,
  preserving old image pins and private/shared Pi mode. Start the health timer before smoke.
- Add URL rendering, provenance and lifecycle regression tests, plus an MCP UI/connection/
  revocation E2E spec with traces/screenshots disabled. Document full migration rollback.
- Pi remains 0.85.1; host remains 0.21.0 and the existing runner base is retained. Shared Pi
  state and its owner service remain outside this package's backup/restore operations.

## 0.21.0-2 - 2026-11-14

### Fixed

- **Settings → Sharing now survives a restart.** The server gets
  `OMNIGENT_ADMIN_CREDENTIALS_PATH=/data/admin-credentials`, as in upstream's compose file and
  the HA add-on. Upstream only uses the directory of that path (no credentials file is
  written): it holds the overrides an admin sets in Settings → Sharing (sharing mode, public
  access, the most a public link may do, which new sessions start public) and the optional
  `admins` roster. Without it they went to `/root/.omnigent` in the container, which every
  restart and upgrade recreates empty, so the page quietly fell back to the unit's defaults.
  They are now on `omnigent-server-data`, which `scripts/backup.sh` exports.

### Changed

- **Refresh grants last 365 days** (`OMNIGENT_GRANT_MAX_LIFETIME_DAYS`, was 30), the WOOW PaaS
  value. The runner and `omnigent login` sign in again a year after a grant was approved
  instead of a month. The limit is checked against each grant's approval time, so it also
  applies to grants issued before the upgrade.

### Notes

- The upgrade restarts the server once, and the runner for its new image tag. A Settings →
  Sharing change made before this revision does not survive that restart, as before.
- An override wins over the unit's default: public access turned on in Settings → Sharing now
  stays on, and the e2e settings spec fails until it is turned off again.

## 0.21.0-1 - 2026-11-12

### Changed

- **Omnigent 0.19.1 -> 0.21.0**: server image `v0.21.0` (tag and digest), `omnigent==0.21.0` in
  the runner image. This is the version the WOOW PaaS server and the HA add-on (0.1.20) run.
  The schema migrates forward on the first start through five additive revisions; take the
  dump first, there is no way back without it. Rehearsed on a copy of a live 0.19.1 database
  and on a seeded stack (see README, "From 0.19.1 to 0.21.0").
- The e2e suite follows the 0.21.0 web UI: it dismisses the "Introducing Automations" tour
  that opens on a user's first visit, checks the New automation form's Session, Host and
  Harness fields (they replaced "Runs with"), reads the sharing modes from the select that
  replaced the radios and checks that public access is off, and picks the sidebar's main
  "New session" entry now that the Sessions header has a second one.

### Notes

- pi stays at 0.85.1; 0.21.0 still requires 0.84.2 or later. The 0.21.0 breaking changes
  (OpenCode 2.0, the desktop app on macOS 13+) do not apply: the runner offers only pi.
- The Pi provider readiness helper (`omnigent-runner-configure-pi`, #10) was merged without a
  revision bump, so `0.19.1-2` images built before and after it differ. `0.21.0-1` always
  has it.

## 0.19.1-2 - 2026-11-08

- Pre-seed the administrator inside the server before serving requests. Install no longer
  calls the unauthenticated `/auth/setup` route.
- Create a daily non-admin operator through the accounts invite/register API on first boot.
  The runner logs in as this account and receives only its password secret. An existing
  operator is checked for matching credentials and non-admin status on every install.
- Disable public sharing and set refresh-grant lifetime to 30 days. The server and runner
  drop all Linux capabilities; Postgres retains only the five needed by its entrypoint.
- Rotate admin and operator passwords through `/auth/users/me/password`; back up and restore
  the operator secret with the other secrets. Bump the runner image revision.

## 0.19.1-1 - 2026-11-07

### Changed

- **Omnigent 0.12.0 -> 0.19.1**: server image `v0.19.1`, `omnigent==0.19.1` in the runner
  image. The schema migrates forward on the first start; a 0.12.0 database with an admin, a
  second account and a session came up intact on a throwaway stack (see README, "From 0.12.0
  to 0.19.1"). Take the dump first: there is no way back without it.
- The server and Postgres images are pinned by tag **and digest** (`tag@sha256:...`).
- The runner logs in the way `omnigent login` does (`POST /auth/login` with `issue_refresh`,
  stored with `omnigent.cli_auth.store_token`) instead of hand-writing
  `~/.omnigent/auth_tokens.json`. A hand-written entry has no refresh grant, so the host daemon
  would go offline when its 8 hour token lapsed.

### Added

- `rootfs/usr/local/bin/omnigent-runner-login`: logs in, and with `--ensure` renews the access
  token from the refresh grant or logs in again when it cannot.
- A watchdog in `omnigent-runner-loop` (every `OMNIGENT_RUNNER_CHECK_INTERVAL` seconds, 60 by
  default) that keeps the login fresh and starts the host daemon again when its process is
  gone; the log tail follows the restarted daemon's new log file.

- `tests/runner-login.sh` (31 checks, no container): the login helper against a fake auth
  server and the loop's watchdog against stub CLI commands, run by `scripts-ci`. The CI job also
  lints `omnigent-runner-loop`, which the vendored shellcheck step does not reach.

### Notes

- A host belongs to the account that registered it (`GET /v1/hosts` lists only the caller's,
  launching on another account's host is a 403). The runner still logs in with the account
  named by `OMNIGENT_ADMIN_USERNAME`.
