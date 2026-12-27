#!/usr/bin/env bash
# tests/fresh-install-ci.sh: one clean first install on a fresh GitHub-hosted runner, as on a new
# device. CI only (.github/workflows/fresh-install.yml): it uses sudo on the disposable runner.
# Never run it on a machine that matters.
#
# 1. Rootless podman 4.9 with netavark and aardvark-dns under a systemd user manager (linger on),
#    and no omnigent container, volume, secret or setting.
# 2. scripts/install.sh --yes, once, as a new device runs it. It must exit 0: it applies the admin
#    settings (scripts/admin-sync.sh, which first waits until omnigent-server reaches its
#    database) and ends with tests/smoke.sh.
# 3. Afterwards scripts/admin-sync.sh status must report the admin account with the stored
#    password. Whether admin-sync had to wait is reported from its own lines.
# The passwords install.sh generates stay on the runner and are never printed; once the install
# returns they are also masked in the job log, before anything else is printed. Results:
# $RUNNER_TEMP/fresh-install/result.json and a row in the job summary.
set -uo pipefail
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
die() {
  printf 'FAIL fresh install: %s\n' "$*" >&2
  exit 1
}
[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_ENVIRONMENT:-} == github-hosted && ${RUNNER_OS:-} == Linux ]] ||
  die 'requires a disposable GitHub-hosted Linux runner'
[[ $(id -u) != 0 ]] || die 'requires a non-root user'
job=${FRESH_INSTALL_JOB:-1}
[[ $job =~ ^[0-9]+$ ]] || die 'FRESH_INSTALL_JOB must be a number'
out=${RUNNER_TEMP:?}/fresh-install
mkdir -p "$out"
stamp() { # prefix every line with the time, for the timeline of the install
  local line
  while IFS= read -r line; do printf '%(%H:%M:%S)T %s\n' -1 "$line"; done
}

# ---- 1. a fresh rootless podman host ---------------------------------------------------------
echo '== 1. fresh host'
sudo apt-get update -qq >"$out/apt.log" 2>&1
if ! sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq podman netavark aardvark-dns uidmap \
  slirp4netns fuse-overlayfs dbus-user-session jq curl iproute2 >>"$out/apt.log" 2>&1; then
  tail -n 40 "$out/apt.log"
  die 'apt-get install failed'
fi
podman --version | grep -qE '^podman version 4\.9\.' || die 'podman 4.9 expected'
user=$(id -un)
uid=$(id -u)
grep -q "^$user:" /etc/subuid || sudo usermod --add-subuids 100000-165535 "$user"
grep -q "^$user:" /etc/subgid || sudo usermod --add-subgids 100000-165535 "$user"
sudo loginctl enable-linger "$user"
for _ in $(seq 1 60); do
  [[ -S /run/user/$uid/systemd/private ]] && break
  sleep 1
done
[[ -S /run/user/$uid/systemd/private ]] || die 'the user manager did not start'
export XDG_RUNTIME_DIR=/run/user/$uid
export DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$uid/bus
systemctl --user start dbus.socket
if ! podman unshare true 2>/dev/null; then
  # Ubuntu 24.04 restricts unprivileged user namespaces through AppArmor on some kernels.
  sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0 >/dev/null
  podman unshare true || die 'rootless podman cannot create a user namespace'
fi
[[ $(podman info --format '{{.Host.NetworkBackend}}') == netavark ]] || die 'the network backend is not netavark'
# PostgreSQL is pulled by digest: such pulls may come from Google's public Docker Hub mirror (the
# digest identifies the content either way). Tag pulls, like the runner image's base, go to docker.io.
mkdir -p "$HOME/.config/containers/registries.conf.d"
cat >"$HOME/.config/containers/registries.conf.d/50-ci-docker-hub-mirror.conf" <<'EOF'
[[registry]]
prefix = "docker.io"
location = "docker.io"

[[registry.mirror]]
location = "mirror.gcr.io"
pull-from-mirror = "digest-only"
EOF
[[ -z $(podman ps -aq) ]] || die 'the runner already has containers'
for name in omnigent-postgres-data omnigent-server-data omnigent-pi-data; do
  ! podman volume exists "$name" || die "volume $name already exists"
done
for name in omnigent-postgres-password omnigent-database-url omnigent-admin-password omnigent-runner-password; do
  ! podman secret exists "$name" || die "secret $name already exists"
done
[[ ! -e $HOME/.config/omnigent ]] || die 'omnigent settings already exist'
printf '%s; %s; %s\n' "$(podman --version)" "$(systemctl --version | head -n1)" "$(dpkg-query -W aardvark-dns | tr '\t' ' ')"

# ---- 2. the first install ------------------------------------------------------------------------
echo '== 2. scripts/install.sh --yes'
start=$SECONDS
bash "$REPO/scripts/install.sh" --yes 2>&1 | stamp | tee "$out/install.log"
rc=${PIPESTATUS[0]}
seconds=$((SECONDS - start))
for name in omnigent-postgres-password omnigent-admin-password omnigent-runner-password omnigent-database-url; do
  value=$(podman secret inspect --showsecret --format '{{.SecretData}}' "$name" 2>/dev/null) || continue
  [[ -z $value ]] || printf '::add-mask::%s\n' "$value"
done
value=''
echo "install.sh exit status $rc after $seconds s"

# ---- 3. what happened ----------------------------------------------------------------------------
echo '== 3. result'
waits=$(grep -c 'admin-sync: waiting for the database: ' "$out/install.log")
answered=$(grep -m1 -o 'the database answered after .*' "$out/install.log")
error=$(grep -m1 -o 'ERROR: .*' "$out/install.log")
admin_last=$HOME/.local/state/omnigent/admin-sync-last.json
admin=null
if jq -e 'type == "object"' "$admin_last" >/dev/null 2>&1; then admin=$(jq -c . "$admin_last"); fi
status=$(bash "$REPO/scripts/admin-sync.sh" status 2>/dev/null)
jq -e 'type == "object"' >/dev/null 2>&1 <<<"$status" || status=null
status_ok=no
if jq -e '.ok == true and .exists == true and .is_admin == true and .password == "current"' >/dev/null 2>&1 <<<"$status"; then
  status_ok=yes
fi
jq -n --argjson job "$job" --argjson rc "$rc" --argjson seconds "$seconds" --argjson waits "$waits" \
  --arg answered "$answered" --arg error "$error" --arg status_ok "$status_ok" \
  --argjson admin "$admin" --argjson status "$status" \
  '{job: $job, install_rc: $rc, install_seconds: $seconds, admin_sync_wait_lines: $waits,
    database_answered: $answered, install_error: $error, admin_sync: $admin, admin_status: $status,
    admin_status_ok: ($status_ok == "yes")}' | tee "$out/result.json"
{
  echo '| Install | install.sh exit | Time | admin-sync waits | Database answered | Admin account |'
  echo '| --- | --- | --- | --- | --- | --- |'
  printf '| %s | %s | %s s | %s | %s | %s |\n' "$job" "$rc" "$seconds" "$waits" "${answered:-at once}" "$status_ok"
} >>"${GITHUB_STEP_SUMMARY:-/dev/null}"

if ((rc != 0)); then
  echo '--- diagnostics (install failed)'
  podman ps -a --format '{{.Names}}\t{{.Status}}'
  for unit in omnigent-postgres omnigent-server omnigent-runner; do
    echo "--- journal: $unit.service (last 60 lines)"
    sudo journalctl --no-pager -o short-iso -n 60 "_UID=$uid" "_SYSTEMD_USER_UNIT=$unit.service" 2>&1
  done
  die "install.sh exited $rc"
fi
[[ $status_ok == yes ]] || die 'admin-sync status does not report the admin account with the stored password'
echo "PASS clean install $job: install.sh exited 0 in $seconds s; admin-sync waited ${waits} time(s)"
