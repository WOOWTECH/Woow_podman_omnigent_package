#!/usr/bin/env bash
# scripts/install.sh: install or update the omnigent stack (postgres + server + runner) as
# rootless Quadlet units (podman >= 4.9, systemd --user, linger). Idempotent: an unchanged
# re-run restarts nothing.
#
#   scripts/install.sh [--port N] [--bind ADDR] [--pi-state private|shared] [--set KEY=VALUE]...
#                      [--rebuild | --no-build] [--no-start] [--dry-run] [--yes]
#
#   --port N            web UI port (OMNIGENT_PORT, default 8000); saved in the env file
#   --bind ADDR         publish address (OMNIGENT_BIND, default 127.0.0.1); saved in the env file
#   --pi-state MODE     private (own volume, default) or shared (pi-web's pi-agent-data)
#   --set KEY=VALUE     set any key of config/omnigent.env.example in the env file
#   --rebuild           rebuild the runner image even when the VERSION tag already exists
#   --no-build          never build; the runner image tag must already exist
#   --no-start          install the files and daemon-reload only
#   --dry-run           render, validate and report what would change; change nothing
#   --yes               accepted for symmetry with the other scripts (nothing to confirm)
#
# Per-host values live in ~/.config/omnigent/omnigent.env (0600), created from
# config/omnigent.env.example on the first run. Passwords are podman secrets.
# shellcheck source-path=SCRIPTDIR
set -euo pipefail
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
# shellcheck source=lib/quadlet-lib.sh
. "$REPO/scripts/lib/quadlet-lib.sh"
# shellcheck source=render-args.sh
. "$REPO/scripts/render-args.sh"

# ---- per-repo settings -----------------------------------------------------------------
APP=omnigent
ENV_FILE=$HOME/.config/$APP/$APP.env
EXAMPLE=$REPO/config/$APP.env.example
PACKAGE_DIR_FILE=$HOME/.config/$APP/package-dir
ADMIN_SYNC_RESULT=${XDG_STATE_HOME:-$HOME/.local/state}/$APP/admin-sync-last.json
PODMAN_MIN=4.9
VERSION=$(<"$REPO/VERSION")
RUNNER_IMAGE=localhost/woow-omnigent-runner:$VERSION
# container name : unit that Quadlet generates for it (legacy-collision guard)
CONTAINERS=(omnigent-postgres:omnigent-postgres.service omnigent-server:omnigent-server.service omnigent-runner:omnigent-runner.service)
# units to start / restart (generated services and the plain health timer)
UNITS=(omnigent-postgres.service omnigent-server.service omnigent-runner.service omnigent-server-health.timer)
PG_VOLUME=omnigent-postgres-data
QDIR=${QL_QUADLET_DIR:-$HOME/.config/containers/systemd}
# ------------------------------------------------------------------------------------------

usage() { sed -n '2,21p' "$0"; }
sets=() build=auto no_start=0
while (($#)); do
  case $1 in
    --port) sets+=("OMNIGENT_PORT=${2:?--port needs a value}"); shift ;;
    --bind) sets+=("OMNIGENT_BIND=${2:?--bind needs a value}"); shift ;;
    --pi-state) sets+=("OMNIGENT_PI_STATE=${2:?--pi-state needs private or shared}"); shift ;;
    --pi-state=*) sets+=("OMNIGENT_PI_STATE=${1#--pi-state=}") ;;
    --set) sets+=("${2:?--set needs KEY=VALUE}"); shift ;;
    --rebuild) build=always ;;
    --no-build) build=never ;;
    --no-start) no_start=1 ;;
    --dry-run) export QL_DRY_RUN=1 ;;
    --yes) ;;
    -h | --help) usage; exit 0 ;;
    *) ql_die "unknown option $1 (see --help)" ;;
  esac
  shift
done
export QL_APP=$APP
DRY=${QL_DRY_RUN:-0}

# Refuse an incomplete candidate before changing host settings, images or units.
python3 "$REPO/scripts/verify-server-image.py" || ql_die "server image receipt validation failed"

# ---- 1. host preflight ---------------------------------------------------------------------
ql_preflight "$PODMAN_MIN"
for t in curl jq; do command -v "$t" >/dev/null 2>&1 || ql_die "$t not found (sudo apt-get install $t)"; done
ql_enable_linger
ql_lock "$APP"

WORK=$(mktemp -d "${TMPDIR:-/tmp}/$APP-install.XXXXXX")
ql_cleanup work rm -rf "$WORK"

# ---- 2. per-host settings (D2: rendered from the env file at install time) -----------------
ql_env_ensure "$EXAMPLE" "$ENV_FILE"
# Settings are staged in a private copy and saved only after every check below passed, so a
# rejected --port/--bind/--set never lands in the env file. A dry run never saves them.
envsrc=$WORK/$APP.env
if [[ -f $ENV_FILE ]]; then cp -- "$ENV_FILE" "$envsrc"; else cp -- "$EXAMPLE" "$envsrc"; QL_ENV_CREATED=1; fi
chmod 600 "$envsrc"
# Existing 0.12.0 installs have no operator key. Stage the new default before rendering;
# only the validated staged file is installed, and --dry-run leaves the old file alone.
grep -q '^OMNIGENT_RUNNER_USERNAME=' "$envsrc" || printf '\nOMNIGENT_RUNNER_USERNAME=operator\n' >>"$envsrc"
setenv() { QL_DRY_RUN=0 ql_env_set "$envsrc" "$1" "$2"; }
[[ $QL_ENV_CREATED != 1 ]] || ql_info "created $ENV_FILE with defaults; edit it and re-run to change them"
for kv in "${sets[@]}"; do
  [[ $kv == *=* ]] || ql_die "--set wants KEY=VALUE, got '$kv'"
  grep -q "^${kv%%=*}=" "$EXAMPLE" || ql_die "--set: ${kv%%=*} is not a setting of ${EXAMPLE##*/}"
  setenv "${kv%%=*}" "${kv#*=}"
done
ql_env_load "$envsrc"

BIND=$(ql_env_get OMNIGENT_BIND)
PORT=$(ql_env_get OMNIGENT_PORT)
USER_NAME=$(ql_env_get OMNIGENT_ADMIN_USERNAME)
RUNNER_USER=$(ql_env_get OMNIGENT_RUNNER_USERNAME)
PI_STATE=$(ql_env_get OMNIGENT_PI_STATE private)
ql_assert_match OMNIGENT_BIND "$BIND" '(25[0-5]|2[0-4][0-9]|1?[0-9]?[0-9])(\.(25[0-5]|2[0-4][0-9]|1?[0-9]?[0-9])){3}'
[[ $BIND != 0.0.0.0 ]] || ql_die "OMNIGENT_BIND=0.0.0.0 would publish the web UI on every network; use 127.0.0.1 or one LAN IP"
ql_assert_match OMNIGENT_PORT "$PORT" '[1-9][0-9]{0,4}'
((PORT <= 65535)) || ql_die "OMNIGENT_PORT=$PORT is not a TCP port"
[[ $BIND == 127.0.0.1 ]] || ql_warn "OMNIGENT_BIND=$BIND: the web UI is reachable from that network, not only from this host"
# Rendered into Environment=: Quadlet splits on blanks, systemd would expand "$NAME" and "%x".
ql_assert_match OMNIGENT_ACCOUNTS_BASE_URL "$(ql_env_get OMNIGENT_ACCOUNTS_BASE_URL)" '(https?://[^[:space:]"'"'"'\\$%]+)?'
ql_assert_match OMNIGENT_MCP_PUBLIC_BASE_URL "$(ql_env_get OMNIGENT_MCP_PUBLIC_BASE_URL "")" '(https?://[^[:space:]"'"'"'\\$%]+)?'
# Names of at most 64 characters, as scripts/settings.py and the PaaS service settings take them (Omnigent refuses to
# start with a name it does not know, so a longer one never ran).
ql_assert_match OMNIGENT_FEATURES "$(ql_env_get OMNIGENT_FEATURES usage_page,harness_install)" '(-?[a-z][a-z0-9_]{0,63}(,-?[a-z][a-z0-9_]{0,63})*)?'
ql_assert_match OMNIGENT_ADMIN_USERNAME "$USER_NAME" '[A-Za-z0-9][A-Za-z0-9._@-]{0,63}'
ql_assert_match OMNIGENT_RUNNER_USERNAME "$RUNNER_USER" '[a-z0-9][a-z0-9._-]{0,63}'
[[ $RUNNER_USER != "$USER_NAME" ]] || ql_die 'OMNIGENT_RUNNER_USERNAME must differ from the admin username'
ql_assert_match OMNIGENT_PI_STATE "$PI_STATE" 'private|shared'

# ---- 3. legacy guards ------------------------------------------------------------------------
for c in "${CONTAINERS[@]}"; do ql_check_container_collision "${c%%:*}" "${c#*:}"; done
# The port must be free, unless our running server is the one already publishing it.
published=$(sed -n 's/^PublishPort=//p' "$QDIR/omnigent-server.container" 2>/dev/null || true)
if [[ $published != "$BIND:$PORT:8000" || $(systemctl --user is-active omnigent-server.service 2>/dev/null || true) != active ]] \
  && command -v ss >/dev/null 2>&1 && [[ -n $(ss -ltnH "sport = :$PORT" 2>/dev/null || true) ]]; then
  ql_die "port $PORT is already in use on this host (ss -ltnp 'sport = :$PORT'); pick another with --port"
fi
# A database volume from a pre-conversion deployment keeps the password it was created with;
# only a secret holding that password can open it.
if podman volume exists "$PG_VOLUME" 2>/dev/null && ! podman secret exists omnigent-postgres-password 2>/dev/null; then
  ql_die "volume $PG_VOLUME exists but the podman secret omnigent-postgres-password does not: create the secret with the database's current password first (README \"Migrating an existing deployment\")"
fi
if [[ $PI_STATE == shared ]]; then
  [[ -f $QDIR/pi-agent-data.volume ]] \
    || ql_die "OMNIGENT_PI_STATE=shared needs pi-agent-data.volume from Woow_podman_pi_agent_package in $QDIR; install that package first, or use --pi-state private"
  ql_warn "shared pi state: the runner (pi $(sed -n 's/^ARG PI_CODING_AGENT_VERSION=//p' "$REPO/Containerfile.runner")) writes pi-web's pi-agent-data volume, whose on-disk format is not versioned; keep the pi versions in step"
fi

# ---- 4. render the units and validate them against the podman 4.9.3 generator -------------
mkdir -p "$WORK/src" "$WORK/out"
cp -p "$REPO"/quadlet/*.container "$REPO"/quadlet/omnigent.network \
  "$REPO"/quadlet/omnigent-postgres.volume "$REPO"/quadlet/omnigent-server.volume \
  "$REPO"/systemd/*.service "$REPO"/systemd/*.timer "$WORK/src/"
# private mode: this package's own pi volume; shared mode: the runner references pi_agent's
[[ $PI_STATE != private ]] || cp -p "$REPO/quadlet/omnigent-pi.volume" "$WORK/src/"
RENDER_ARGS=()
render_args "$envsrc"
ql_render "$WORK/src" "$envsrc" "$REPO/quadlet/render-vars" "$WORK/out" "${RENDER_ARGS[@]}"
ql_dryrun "$WORK/out" --verify --ref-dir "$QDIR" || ql_die "the rendered units failed the dry-run; nothing was installed"
for f in "$WORK/out"/*; do
  u=$(ql_unit_for "$f")
  [[ -z $u ]] || ql_check_unit_shadow "$u" "$APP"
done

# Every check passed: only now do new --port/--bind/--set values reach the env file.
if [[ $DRY != 1 ]] && ! cmp -s -- "$envsrc" "$ENV_FILE"; then
  install -m 600 -- "$envsrc" "$ENV_FILE" || ql_die "cannot update $ENV_FILE"
  ql_info "saved the new settings in $ENV_FILE"
fi
# Where this checkout is: the Cockpit settings page runs its scripts/settings.py from here.
if [[ $DRY != 1 ]] && [[ $(cat -- "$PACKAGE_DIR_FILE" 2>/dev/null || true) != "$REPO" ]]; then
  if ! { printf '%s\n' "$REPO" >"$PACKAGE_DIR_FILE.tmp" && chmod 600 -- "$PACKAGE_DIR_FILE.tmp" \
    && mv -f -- "$PACKAGE_DIR_FILE.tmp" "$PACKAGE_DIR_FILE"; }; then
    ql_warn "cannot write $PACKAGE_DIR_FILE; the Cockpit settings page will not find this checkout"
  fi
fi

# ---- 5. images and secrets, before any unit changes -------------------------------------------
built=0
if [[ $build == always ]] || ! podman image exists "$RUNNER_IMAGE"; then
  [[ $build != never ]] || ql_die "image $RUNNER_IMAGE does not exist and --no-build was given"
  if [[ $DRY == 1 ]]; then
    ql_info "[dry-run] would build $RUNNER_IMAGE"
  else
    ql_info "building $RUNNER_IMAGE (podman build --format docker; about 5 minutes on a small host)"
    podman build --format docker -t "$RUNNER_IMAGE" --build-arg "BUILD_VERSION=$VERSION" \
      -f "$REPO/Containerfile.runner" "$REPO" || ql_die "podman build failed; nothing was changed"
    built=1
  fi
fi
# pulls the pinned server and postgres images, so a slow pull never runs inside a start timeout
if podman image exists "$RUNNER_IMAGE"; then ql_pull_images "$WORK/out"; fi

ql_secret_ensure omnigent-postgres-password random:32
ql_secret_ensure omnigent-admin-password random:24
ql_secret_ensure omnigent-runner-password random:24
db_url_changed=0
if podman secret exists omnigent-postgres-password 2>/dev/null; then
  # DATABASE_URL is derived from the password secret on every run, so the two never drift.
  pw=$(podman secret inspect --showsecret --format '{{.SecretData}}' omnigent-postgres-password) \
    || ql_die "cannot read the podman secret omnigent-postgres-password"
  [[ $pw =~ ^[A-Za-z0-9._~-]+$ ]] \
    || ql_die "the omnigent-postgres-password secret has characters that need URL encoding; rotate it with scripts/rotate-secrets.sh --db"
  # shellcheck disable=SC2034 # read by ql_secret_ensure through env:OMNIGENT_DATABASE_URL_VALUE
  OMNIGENT_DATABASE_URL_VALUE="postgresql+psycopg://omnigent:$pw@omnigent-postgres:5432/omnigent"
  pw=''
  QL_SECRET_CHANGED=0
  ql_secret_ensure omnigent-database-url env:OMNIGENT_DATABASE_URL_VALUE --update
  # shellcheck disable=SC2034 # cleared on purpose; ql_secret_ensure already read it
  OMNIGENT_DATABASE_URL_VALUE=''
  [[ ${QL_SECRET_CHANGED:-0} != 1 ]] || db_url_changed=1
else
  ql_info "[dry-run] would derive the secret omnigent-database-url from omnigent-postgres-password"
fi

# ---- 6. install changed files, then start / restart only what changed -----------------------
changed=$(ql_install_files "$WORK/out" "$APP" --prune)
[[ -z $changed ]] || ql_info "changed: $(tr '\n' ' ' <<<"$changed")"
if [[ $DRY == 1 ]]; then
  ql_info "dry-run complete; nothing was changed"
  exit 0
fi
((built == 0)) || ql_mark_changed "$APP" omnigent-runner.service
((db_url_changed == 0)) || ql_mark_changed "$APP" omnigent-server.service
if ((no_start)); then
  systemctl --user daemon-reload
  ql_info "installed; not started (--no-start). Start with: systemctl --user start ${UNITS[*]}"
  exit 0
fi
ql_apply_units "$APP" "${UNITS[@]}"

# ---- 7. bootstrap confirmation, operator provisioning, health and smoke ----------------------
BASE=http://$BIND:$PORT
ql_wait_http "$BASE/health" 200 300 || ql_die "$BASE/health did not answer 200; see: journalctl --user -u omnigent-server -n 100"

# The server consumes INIT_ADMIN before it starts accepting requests. An empty admin roster
# here is a failed bootstrap: never open the unauthenticated /auth/setup route in this script.
curl -sS -m 10 "$BASE/v1/info" | jq -e '.needs_setup == false' >/dev/null \
  || ql_die 'server still needs setup; check the INIT_ADMIN secret and server log'
# Apply OMNIGENT_ADMIN_USERNAME and the omnigent-admin-password secret to the account (the
# server reads them only on its first start); the later change wins: a password changed in
# Omnigent since the secret was last applied is kept. OMNIGENT_ADMIN_SYNC_TYPED=1 (the settings
# page, after the owner typed a password) applies the secret even if it was used before.
# /health answering does not mean a NEW process in omnigent-server can reach the database: on a
# first install, lookups of omnigent-postgres failed for 20 to 50 s after the runner container
# joined the network (the server kept the connections it opened at its start). admin-sync
# therefore waits first, at most OMNIGENT_ADMIN_SYNC_DB_WAIT seconds (default 120), and reports
# each failed try; after that it fails as database-unreachable, before anything is written.
sync_args=(sync)
[[ ${OMNIGENT_ADMIN_SYNC_TYPED:-0} != 1 ]] || sync_args+=(--typed)
(umask 077 && mkdir -p -- "${ADMIN_SYNC_RESULT%/*}") || ql_die "cannot create ${ADMIN_SYNC_RESULT%/*}"
sync_rc=0
"$REPO/scripts/admin-sync.sh" "${sync_args[@]}" >"$WORK/admin-sync.json" || sync_rc=$?
jq -r '.lines[]? | "admin-sync: " + .' "$WORK/admin-sync.json" >&2 || true
install -m 600 -- "$WORK/admin-sync.json" "$ADMIN_SYNC_RESULT" || ql_warn "cannot write $ADMIN_SYNC_RESULT"
((sync_rc == 0)) || ql_die "the admin settings were not applied: $(jq -r '.error // "see above"' "$WORK/admin-sync.json" 2>/dev/null)"
BASE=$BASE OMNIGENT_ADMIN_USERNAME=$USER_NAME OMNIGENT_RUNNER_USERNAME=$RUNNER_USER \
  "$REPO/scripts/provision-operator.sh" || ql_die 'operator provisioning failed'

# podman's transient health timers are not reliable for postgres (see the health service):
# run the checks actively while waiting.
QL_HEALTH_ACTIVE=1 ql_wait_container_healthy omnigent-postgres 180 \
  || ql_die "omnigent-postgres did not become healthy; see: journalctl --user -u omnigent-postgres -n 100"
QL_HEALTH_ACTIVE=1 ql_wait_container_healthy omnigent-server 180 \
  || ql_die "omnigent-server did not become healthy; see: journalctl --user -u omnigent-server -n 100"
"$REPO/tests/smoke.sh" || ql_die "tests/smoke.sh failed; see the output above"

pi_hint="podman exec -it omnigent-runner pi; then enter /login in Pi (once: the private pi volume starts empty)"
[[ $PI_STATE == private ]] || pi_hint="shared with pi-web (pi-agent-data): log in there"
cat >&2 <<EOF

$APP $VERSION is installed and healthy.

  Web UI       $BASE/   (put a tailnet or tunnel front end on this host in front; README "Tailnet HTTPS")
  Admin        $USER_NAME; password: podman secret inspect --showsecret --format '{{.SecretData}}' omnigent-admin-password
               (unless it was changed in Omnigent since; settings: Cockpit or scripts/settings.py)
  Operator     $RUNNER_USER; password: podman secret inspect --showsecret --format '{{.SecretData}}' omnigent-runner-password
  pi           $pi_hint
  Logs         journalctl --user -u omnigent-server -f   |   podman logs -f omnigent-runner
  Settings     $ENV_FILE (edit, then re-run $0)

EOF
