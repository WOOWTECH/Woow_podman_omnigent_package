#!/usr/bin/env bash
# tests/release-upgrade-ci.sh: a released package upgraded to this checkout with real data kept,
# then the documented full rollback to the released package. CI only
# (.github/workflows/omnigent-023.yml): it uses sudo on a disposable GitHub-hosted runner.
# Never run it on a machine that matters.
#
#   UPGRADE_FROM_COMMIT   full commit of the released package (for example 0.21.0-5 or 0.21.0-7)
#   UPGRADE_FROM_VERSION  its VERSION, checked against that commit
#
# 1. A fresh rootless podman 4.9 host under systemd --user (as tests/fresh-install-ci.sh).
# 2. The released package installed from a git checkout, as on a host: scripts/install.sh. Up to
#    0.21.0-7 a first install can stop at the admin settings while the database name does not
#    resolve yet (fixed after 0.21.0-7), and the runner, started before the operator account
#    exists, retries its login for 5 minutes; the idempotent install is then run again once the
#    runner has settled, at most 3 times.
# 3. Real data on the released version: two accounts (an admin and a member) with passwords, a
#    private and a shared session with six items and their grants, an agent, a paused automation
#    and artifacts (tests/rootless-legacy-fixtures.py, seeded through the installed stores); the
#    features setting (install.sh --set OMNIGENT_FEATURES=usage_page) and the admin's
#    Settings > Sharing choices (PUT /v1/sharing).
# 4. The README upgrade in the same checkout: git checkout of this commit (as git pull would),
#    then scripts/upgrade.sh with its pre-upgrade backup. /health is polled every second during
#    the upgrade to measure the time the server does not answer.
# 5. After the upgrade: every seeded record, login and grant unchanged (database head
#    zb4c5d6e7f80), the setting and the sharing choices kept, the runtime receipt of the pinned
#    image, runner omnigent 0.23.0 and Pi 0.85.1, and tests/runner-task.py (the runner does a
#    trivial task, no model).
# 6. The full rollback of docs/mcp-upgrade-rollback.md with the upgrade's unit snapshot and its
#    pre-upgrade backup, restore.sh from this checkout: the released image and runner come back
#    with the database head za3b4c5d6e7f and every seeded record.
#
# No model provider is contacted. The passwords install.sh generates stay on the runner and are
# masked in the job log; stage logs are private files on the runner and never uploaded. Result:
# $RUNNER_TEMP/release-upgrade/result.json (fixed fields only) and a row in the job summary.
set -uo pipefail
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
die() {
  printf 'FAIL release upgrade: %s\n' "$*" >&2
  exit 1
}
[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_ENVIRONMENT:-} == github-hosted && ${RUNNER_OS:-} == Linux ]] ||
  die 'requires a disposable GitHub-hosted Linux runner'
[[ $(id -u) != 0 ]] || die 'requires a non-root user'
from_commit=${UPGRADE_FROM_COMMIT:-}
from_version=${UPGRADE_FROM_VERSION:-}
[[ $from_commit =~ ^[0-9a-f]{40}$ ]] || die 'UPGRADE_FROM_COMMIT must be a full commit id'
[[ $from_version =~ ^0\.21\.0-[0-9]+$ ]] || die 'UPGRADE_FROM_VERSION must be a 0.21.0 package revision'
candidate=$(git -C "$REPO" rev-parse HEAD)
[[ $(<"$REPO/VERSION") == 0.23.0-1 ]] || die 'this checkout is not 0.23.0-1'
out=${RUNNER_TEMP:?}/release-upgrade
mkdir -p "$out"
umask 077
work=$(mktemp -d "$RUNNER_TEMP/release-upgrade.XXXXXX")
pkg=$RUNNER_TEMP/package
port=18000
base=http://127.0.0.1:$port
scrub() { # the job log is public: keep the runner's host name and IPv4 addresses out of diagnostics
  local host args=(-e 's/\b([0-9]{1,3}\.){3}[0-9]{1,3}\b/<address>/g')
  host=$(hostname -s 2>/dev/null) || host=''
  [[ ! $host =~ ^[A-Za-z0-9-]+$ ]] || args+=(-e "s/$host/<runner-host>/g")
  sed -E "${args[@]}"
}
mask_secrets() {
  local name value
  for name in omnigent-postgres-password omnigent-admin-password omnigent-runner-password omnigent-database-url; do
    value=$(podman secret inspect --showsecret --format '{{.SecretData}}' "$name" 2>/dev/null) || continue
    [[ -z $value ]] || printf '::add-mask::%s\n' "$value"
  done
}

# ---- results ------------------------------------------------------------------------------------
phase=host
completed=()
install_attempts=0
upgrade_seconds=null
outage_seconds=null
rollback_seconds=null
finish() {
  local rc=$?
  trap - EXIT
  set +e
  mask_secrets
  if ((rc != 0)); then
    echo "--- diagnostics (stage $phase failed; host name and addresses replaced)"
    podman ps -a --format '{{.Names}}\t{{.Image}}\t{{.Status}}' 2>/dev/null | scrub
    systemctl --user show -p Id -p ActiveState -p SubState -p Result \
      omnigent-postgres.service omnigent-server.service omnigent-runner.service 2>/dev/null
    # Script messages only (install/upgrade/restore print no secret by design; the values are
    # masked above as well). Never the full stage log.
    if [[ -f $work/$phase.log ]]; then
      echo "--- $phase: script messages (errors, warnings, failed checks, last 60)"
      grep -E '^(==|  FAIL|FAIL |\[[a-z-]+\] )|ERROR|WARN|[Ff]ailed|refused' "$work/$phase.log" | tail -n 60 | scrub
    fi
    for container in omnigent-runner omnigent-server; do
      echo "--- $container: state and last 60 log lines"
      podman inspect "$container" --format '{{.State.Status}} exit={{.State.ExitCode}} restarts={{.RestartCount}} {{.State.Error}}' 2>&1 | scrub
      podman logs --tail 60 "$container" 2>&1 | scrub
    done
    for unit in omnigent-server omnigent-runner; do
      echo "--- user journal: $unit.service (last 30 lines)"
      journalctl --user --no-pager -o short-iso -n 30 -u "$unit.service" 2>&1 | scrub
    done
  fi
  jq -n --arg status "$([[ $rc == 0 && $phase == complete ]] && echo passed || echo failed)" \
    --arg from "$from_version" --arg from_commit "$from_commit" --arg candidate "$candidate" \
    --arg last "$phase" --argjson attempts "$install_attempts" \
    --argjson upgrade "$upgrade_seconds" --argjson outage "$outage_seconds" --argjson rollback "$rollback_seconds" \
    --arg sharing "$(cat "$out/sharing-changed" 2>/dev/null)" \
    --args '{status: $status, fromVersion: $from, fromCommit: $from_commit, toVersion: "0.23.0-1",
      candidateCommit: $candidate, lastStage: $last, completedStages: $ARGS.positional,
      releasedInstallAttempts: $attempts, upgradeSeconds: $upgrade, longestHealthOutageSeconds: $outage,
      rollbackSeconds: $rollback, sharingChoicesChanged: $sharing, modelCalls: 0,
      exclusions: ["arm64", "shared Pi state", "running sessions during the upgrade", "paid model execution"]}' \
    "${completed[@]}" >"$out/result.json"
  cat "$out/result.json"
  {
    echo '| From | Result | Last stage | Released install tries | Upgrade | Longest /health outage | Rollback |'
    echo '| --- | --- | --- | --- | --- | --- | --- |'
    printf '| %s | %s | %s | %s | %s s | %s s | %s s |\n' "$from_version" "$([[ $rc == 0 ]] && echo passed || echo failed)" \
      "$phase" "$install_attempts" "$upgrade_seconds" "$outage_seconds" "$rollback_seconds"
  } >>"${GITHUB_STEP_SUMMARY:-/dev/null}"
  ((rc == 0)) && echo "PASS release upgrade from $from_version to 0.23.0-1 and full rollback" ||
    echo "FAIL release upgrade from $from_version: stage $phase"
  exit "$rc"
}
trap finish EXIT
stage() { # stage NAME COMMAND...: private log, fixed PASS/FAIL line
  # Call it as a plain command only, never in an if, !, && or || context: bash ignores errexit in
  # everything such a context runs, the (set -e; ...) subshell below included, so a failing step
  # inside the stage would not stop it (tests/test_release_upgrade_ci.py). To keep going after a
  # failed stage, turn errexit off around the call and read $?; the caller's errexit is kept.
  phase=$1
  shift
  printf 'RUN %s\n' "$phase"
  local rc=0 errexit=0
  [[ $- != *e* ]] || errexit=1
  set +e
  (set -e; "$@") >"$work/$phase.log" 2>&1
  rc=$?
  ((errexit == 0)) || set -e
  ((rc == 0)) || return "$rc"
  completed+=("$phase")
  printf 'PASS %s\n' "$phase"
}
set -e

# ---- 1. a fresh rootless podman host ------------------------------------------------------------
host() {
  sudo apt-get update -qq
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq podman netavark aardvark-dns uidmap \
    slirp4netns fuse-overlayfs dbus-user-session jq curl iproute2
  grep -qE '^podman version 4\.9\.' <<<"$(podman --version)"
  local user uid
  user=$(id -un)
  uid=$(id -u)
  grep -q "^$user:" /etc/subuid || sudo usermod --add-subuids 100000-165535 "$user"
  grep -q "^$user:" /etc/subgid || sudo usermod --add-subgids 100000-165535 "$user"
  sudo loginctl enable-linger "$user"
  for _ in $(seq 1 60); do
    [[ -S /run/user/$uid/systemd/private ]] && break
    sleep 1
  done
  [[ -S /run/user/$uid/systemd/private ]]
  mkdir -p "$HOME/.config/containers/registries.conf.d"
  cat >"$HOME/.config/containers/registries.conf.d/50-ci-docker-hub-mirror.conf" <<'EOF'
[[registry]]
prefix = "docker.io"
location = "docker.io"

[[registry.mirror]]
location = "mirror.gcr.io"
pull-from-mirror = "digest-only"
EOF
}
stage host host
XDG_RUNTIME_DIR=/run/user/$(id -u)
export XDG_RUNTIME_DIR
export DBUS_SESSION_BUS_ADDRESS=unix:path=$XDG_RUNTIME_DIR/bus
fresh() {
  systemctl --user start dbus.socket
  # Ubuntu 24.04 restricts unprivileged user namespaces through AppArmor on some kernels.
  podman unshare true 2>/dev/null || sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0
  podman unshare true
  [[ $(podman info --format '{{.Host.Security.Rootless}}') == true ]]
  [[ -z $(podman ps -aq) && ! -e $HOME/.config/omnigent && ! -e $HOME/backups/omnigent ]]
  ! compgen -G "$HOME/.config/containers/systemd/omnigent*" >/dev/null
}
stage fresh fresh

# ---- 2. the released package, from a git checkout as on a host -----------------------------------
checkout_released() {
  # A clone of this checkout (fetched with its full history) has both commits. The usual umask:
  # install.sh builds the runner image from these files with their modes (a 0700 rootfs/ makes
  # /usr unreadable in the container: "exec /usr/bin/tini: Permission denied").
  (umask 022 && git clone -q --no-checkout "$REPO" "$pkg" &&
    git -C "$pkg" cat-file -e "$candidate^{commit}" &&
    git -C "$pkg" checkout -q --detach "$from_commit")
  [[ $(<"$pkg/VERSION") == "$from_version" ]]
}
stage checkout-released checkout_released
install_released() {
  local try
  for try in 1 2 3; do
    install_attempts=$try
    # The same arguments as the rootless acceptance's install of 0.21.0-2.
    if bash "$pkg/scripts/install.sh" --yes --port "$port" --pi-state private \
      --set OMNIGENT_ACCOUNTS_BASE_URL="$base" --set OMNIGENT_FEATURES=usage_page </dev/null; then
      return 0
    fi
    echo "== install attempt $try failed; the install is idempotent, running it again"
    runner_settled || echo "== the runner did not settle within 7 minutes"
  done
  return 1
}
runner_settled() { # up to 7 minutes: the runner's login retries end when the operator exists
  local i
  for ((i = 0; i < 84; i++)); do
    if systemctl --user is-active --quiet omnigent-runner.service &&
      grep -q 'tailing' <<<"$(podman logs omnigent-runner 2>&1)"; then
      return 0
    fi
    sleep 5
  done
  return 1
}
phase=install-released
printf 'RUN %s\n' "$phase"
if ! install_released >"$work/$phase.log" 2>&1; then exit 1; fi
completed+=("$phase")
printf 'PASS %s (%s attempt(s))\n' "$phase" "$install_attempts"
mask_secrets
versions() { # versions CORE
  local pi
  pi=$(podman exec omnigent-runner pi --version)
  grep -qwF '0.85.1' <<<"$pi"
  podman exec omnigent-runner python3 -c 'import importlib.metadata, sys; assert importlib.metadata.version("omnigent") == sys.argv[1]' "$1"
}
stage released-versions versions 0.21.0

# ---- 3. real data on the released version ---------------------------------------------------------
fixture() { python3 "$REPO/tests/rootless-legacy-fixtures.py" "$1" "$work/data.json" --expected-head "$2" --mcp present; }
stage seed fixture seed za3b4c5d6e7f
stage seed-verify fixture verify za3b4c5d6e7f
owner_token() {
  jq '{username: .owner.id, password: .owner.password}' "$work/data.json" |
    curl -fsS -m 15 -H 'Content-Type: application/json' --data-binary @- "$base/auth/login" | jq -er .token
}
sharing_set() {
  local token current body
  token=$(owner_token)
  current=$(curl -fsS -m 15 -H "Authorization: Bearer $token" "$base/v1/sharing")
  # Only the choices this deployment lets an admin change (file-backed), away from their default.
  body=$(jq -c '(if .public_sharing_editable then {public_sharing: (.public_sharing_enabled | not)} else {} end)
    + (if .editable then {sharing_mode: (if .sharing_mode == "read_only" then "on" else "read_only" end)} else {} end)' <<<"$current")
  if [[ $body != '{}' ]]; then
    curl -fsS -m 15 -X PUT -H "Authorization: Bearer $token" -H 'Content-Type: application/json' \
      --data-binary "$body" "$base/v1/sharing" >/dev/null
  fi
  curl -fsS -m 15 -H "Authorization: Bearer $token" "$base/v1/sharing" |
    jq -c '{sharing_mode, public_sharing_enabled}' >"$work/sharing.json"
  jq -e --argjson want "$body" '($want.public_sharing == null or .public_sharing_enabled == $want.public_sharing)
    and ($want.sharing_mode == null or .sharing_mode == $want.sharing_mode)' "$work/sharing.json"
  # Recorded in the result; with nothing editable the unchanged choices are still compared.
  jq -r 'keys | join(",")' <<<"$body" >"$out/sharing-changed"
}
stage sharing-set sharing_set
sharing_kept() {
  local token
  token=$(owner_token)
  curl -fsS -m 15 -H "Authorization: Bearer $token" "$base/v1/sharing" |
    jq -c '{sharing_mode, public_sharing_enabled}' | cmp -s - "$work/sharing.json"
}
features_kept() {
  grep -qx 'OMNIGENT_FEATURES=usage_page' "$HOME/.config/omnigent/omnigent.env"
  # Only this one variable of the container environment is read (others hold secrets).
  grep -qx 'OMNIGENT_FEATURES=usage_page' \
    <<<"$(podman inspect omnigent-server --format '{{range .Config.Env}}{{println .}}{{end}}')"
}
stage released-settings features_kept
stage released-sharing sharing_kept

# ---- 4. the README upgrade in the same checkout -----------------------------------------------------
health_monitor() { # one line per second: <epoch> <ok|down>
  while :; do
    if curl -fsS -m 2 "$base/health" 2>/dev/null | jq -e '.status == "ok"' >/dev/null 2>&1; then
      echo "$(date +%s) ok"
    else
      echo "$(date +%s) down"
    fi
    sleep 1
  done
}
longest_outage() {
  awk '$2 == "down" { if (!start) start = $1; last = $1 } $2 == "ok" { if (start) { d = $1 - start; if (d > m) m = d; start = 0 } }
       END { if (start) { d = last - start + 1; if (d > m) m = d } print m + 0 }' "$1"
}
upgrade() {
  (umask 022 && git -C "$pkg" checkout -q --detach "$candidate")
  [[ $(<"$pkg/VERSION") == 0.23.0-1 ]]
  bash "$pkg/scripts/upgrade.sh" </dev/null
}
health_monitor >"$work/health-upgrade.txt" &
monitor=$!
start=$SECONDS
set +e
stage upgrade upgrade
rc=$?
set -e
upgrade_seconds=$((SECONDS - start))
sleep 3
kill "$monitor" 2>/dev/null || true
wait "$monitor" 2>/dev/null || true
outage_seconds=$(longest_outage "$work/health-upgrade.txt")
mask_secrets
((rc == 0)) || exit "$rc"
echo "upgrade.sh took $upgrade_seconds s; the longest time /health did not answer was $outage_seconds s"

# ---- 5. after the upgrade ----------------------------------------------------------------------------
stage upgraded-data fixture verify zb4c5d6e7f80
stage upgraded-settings features_kept
stage upgraded-sharing sharing_kept
stage upgraded-runtime bash "$REPO/tests/smoke-container.sh"
stage upgraded-versions versions 0.23.0
stage upgraded-runner-task python3 "$REPO/tests/runner-task.py"
grep -E '^(PASS|FAIL) ' "$work/upgraded-runner-task.log" | sed 's/^/  /'

# ---- 6. the full rollback (docs/mcp-upgrade-rollback.md) with restore.sh from this checkout ------------
rollback() {
  local state_dir snapshot backup
  state_dir=$HOME/.local/state/woow-quadlet/omnigent
  snapshot=$(find "$state_dir/rollback" -mindepth 1 -maxdepth 1 -type d | sort | tail -n 1)
  backup=$(find "$HOME/backups/omnigent" -mindepth 2 -maxdepth 2 -name checkpoint.json -printf '%h\n' | sort | tail -n 1)
  # One check per line: in an && list errexit only sees the last command.
  test -f "$snapshot/manifest"
  test -d "$snapshot/files"
  test -f "$backup/checkpoint.json"
  # 1. writers stopped
  systemctl --user stop omnigent-server-health.timer omnigent-runner.service omnigent-server.service
  # 3. the old unit files and install manifest from the upgrade's snapshot
  while read -r _ path; do
    grep -qF -- "  $path" "$snapshot/manifest" || rm -f -- "$path"
  done <"$state_dir/manifest"
  while IFS= read -r -d '' saved; do
    target=${saved#"$snapshot/files"}
    mkdir -p -- "${target%/*}"
    cp -p -- "$saved" "$target"
  done < <(find "$snapshot/files" -type f -print0)
  cp -p -- "$snapshot/manifest" "$state_dir/manifest"
  rm -f -- "$state_dir/pending-restart"
  systemctl --user daemon-reload
  # 4. the saved env, checked against the checkpoint
  install -m 600 -- "$backup/omnigent.env" "$HOME/.config/omnigent/omnigent.env"
  python3 "$REPO/scripts/backup-checkpoint.py" check --backup "$backup" \
    --quadlet-dir "$HOME/.config/containers/systemd" --systemd-dir "$HOME/.config/systemd/user" \
    --env "$HOME/.config/omnigent/omnigent.env"
  # 5. the data restore
  bash "$REPO/scripts/restore.sh" "$backup" --with-secrets --yes
}
start=$SECONDS
stage rollback rollback
rollback_seconds=$((SECONDS - start))
mask_secrets
wait_health() {
  for _ in $(seq 1 150); do
    curl -fsS -m 3 "$base/health" 2>/dev/null | jq -e '.status == "ok"' >/dev/null 2>&1 && return 0
    sleep 2
  done
  return 1
}
stage rolled-back-health wait_health
released_image() {
  local want
  want=$(git -C "$pkg" show "$from_commit:quadlet/omnigent-server.container" | sed -n 's/^Image=.*@//p')
  [[ -n $want ]]
  grep -qF "$want" <<<"$(podman inspect omnigent-server --format '{{.ImageName}}')"
  grep -qx "localhost/woow-omnigent-runner:$from_version" <<<"$(podman inspect omnigent-runner --format '{{.ImageName}}')"
}
stage rolled-back-images released_image
stage rolled-back-data fixture verify za3b4c5d6e7f
stage rolled-back-settings features_kept
stage rolled-back-sharing sharing_kept
stage rolled-back-versions versions 0.21.0
phase=complete
