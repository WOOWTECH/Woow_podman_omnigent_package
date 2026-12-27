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
#
# Variants (environment):
#   FRESH_INSTALL_STALL=SECONDS    the failure on purpose: as soon as admin-sync starts,
#                                  aardvark-dns (the name server of the omnigent network) is
#                                  paused for that long, so name lookups from inside the containers
#                                  time out ("Temporary failure in name resolution"), as they did
#                                  for 20 to 50 s on the runners that found the failure; admin-sync
#                                  must wait it out and the install must pass
#   FRESH_INSTALL_BASELINE=COMMIT  with a stall: admin-sync from COMMIT (before the fix) instead;
#                                  the install must then fail at the admin settings with
#                                  OperationalError, as on those runners: the stall reproduces it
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
stall=${FRESH_INSTALL_STALL:-0}
baseline=${FRESH_INSTALL_BASELINE:-}
[[ $job =~ ^[0-9]+$ && $stall =~ ^[0-9]+$ ]] || die 'FRESH_INSTALL_JOB and FRESH_INSTALL_STALL must be numbers'
[[ -z $baseline || ($baseline =~ ^[0-9a-f]{40}$ && $stall != 0) ]] ||
  die 'FRESH_INSTALL_BASELINE must be a full commit id and needs FRESH_INSTALL_STALL'
kind=clean
((stall == 0)) || kind=stall
[[ -z $baseline ]] || kind=baseline
out=${RUNNER_TEMP:?}/fresh-install
mkdir -p "$out"
stamp() { # prefix every line with the time, for the timeline of the install
  local line
  while IFS= read -r line; do printf '%(%H:%M:%S)T %s\n' -1 "$line"; done
}
scrub() { # the job log is public: keep the runner's host name and IPv4 addresses out of diagnostics
  local host args=(-e 's/\b([0-9]{1,3}\.){3}[0-9]{1,3}\b/<address>/g')
  host=$(hostname -s 2>/dev/null) || host=''
  [[ ! $host =~ ^[A-Za-z0-9-]+$ ]] || args+=(-e "s/$host/<runner-host>/g")
  sed -E "${args[@]}"
}

# ---- 1. a fresh rootless podman host ---------------------------------------------------------
echo "== 1. fresh host (install $job: $kind)"
{ sudo apt-get update -qq; } >"$out/apt.log" 2>&1
if ! { sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq podman netavark aardvark-dns uidmap \
  slirp4netns fuse-overlayfs dbus-user-session jq curl iproute2; } >>"$out/apt.log" 2>&1; then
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
systemctl --user enable --now podman.socket >/dev/null 2>&1 || die 'podman.socket did not start'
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
printf '%s; %s; %s; %s\n' "$(podman --version)" "$(systemctl --version | head -n1)" \
  "$(dpkg-query -W netavark | tr '\t' ' ')" "$(dpkg-query -W aardvark-dns | tr '\t' ' ')"
if [[ -n $baseline ]]; then
  git -C "$REPO" fetch -q --depth=1 origin "$baseline" || die "cannot fetch $baseline"
  git -C "$REPO" checkout -q FETCH_HEAD -- scripts/admin-sync.py scripts/admin-sync.sh ||
    die "cannot check out admin-sync from $baseline"
  echo "baseline: scripts/admin-sync.py and scripts/admin-sync.sh from $baseline (before the fix)"
fi

# ---- 2. the first install ------------------------------------------------------------------------
inject_stall() { # inject_stall <seconds>: as soon as admin-sync starts, pause aardvark-dns for that long
  local pid='' i
  for ((i = 0; i < 12000; i++)); do # 10 minutes at most, and never after install.sh returned
    [[ ! -e $out/install.done ]] || break
    if pgrep -u "$uid" -f 'scripts/admin-sync\.sh sync' >/dev/null; then
      pid=$(pgrep -u "$uid" -x aardvark-dns | head -n1)
      break
    fi
    sleep 0.05
  done
  if [[ -z $pid ]]; then
    echo 'stall: admin-sync did not start or aardvark-dns was not found; nothing was injected'
    return 1
  fi
  kill -STOP "$pid" || return 1
  : >"$out/stall.started"
  echo "stall: aardvark-dns paused for $1 s, so name lookups on the omnigent network time out"
  sleep "$1"
  kill -CONT "$pid"
  echo 'stall: aardvark-dns answers again'
}
echo "== 2. scripts/install.sh --yes"
injector=''
if ((stall > 0)); then
  inject_stall "$stall" | stamp &
  injector=$!
fi
start=$SECONDS
bash "$REPO/scripts/install.sh" --yes 2>&1 </dev/null | stamp | tee "$out/install.log"
rc=${PIPESTATUS[0]}
seconds=$((SECONDS - start))
: >"$out/install.done"
for name in omnigent-postgres-password omnigent-admin-password omnigent-runner-password omnigent-database-url; do
  value=$(podman secret inspect --showsecret --format '{{.SecretData}}' "$name" 2>/dev/null) || continue
  [[ -z $value ]] || printf '::add-mask::%s\n' "$value"
done
value=''
# A stall that began runs to its end (aardvark-dns must answer again); one that did not begin is called off.
[[ -z $injector ]] || wait "$injector"
echo "install.sh exit status $rc after $seconds s"

# ---- 3. what happened ----------------------------------------------------------------------------
echo '== 3. result'
injected=no
[[ -e $out/stall.started ]] && injected=yes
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
jq -n --argjson job "$job" --arg kind "$kind" --argjson stall "$stall" \
  --arg injected "$injected" --argjson rc "$rc" --argjson seconds "$seconds" --argjson waits "$waits" \
  --arg answered "$answered" --arg error "$error" --arg status_ok "$status_ok" \
  --argjson admin "$admin" --argjson status "$status" \
  '{job: $job, kind: $kind, stall_seconds: $stall, stall_injected: ($injected == "yes"),
    install_rc: $rc, install_seconds: $seconds, admin_sync_wait_lines: $waits, database_answered: $answered,
    install_error: $error, admin_sync: $admin, admin_status: $status, admin_status_ok: ($status_ok == "yes")}' |
  tee "$out/result.json"
{
  echo '| Install | Kind | Stall injected | install.sh exit | Time | admin-sync waits | Database answered | Admin account |'
  echo '| --- | --- | --- | --- | --- | --- | --- | --- |'
  printf '| %s | %s | %s | %s | %s s | %s | %s | %s |\n' "$job" "$kind" "$injected" "$rc" "$seconds" "$waits" \
    "${answered:-at once}" "$status_ok"
} >>"${GITHUB_STEP_SUMMARY:-/dev/null}"

if ((rc != 0)); then
  echo '--- diagnostics (install failed; host name and addresses replaced)'
  podman ps -a --format '{{.Names}}\t{{.Status}}' | scrub
  for unit in omnigent-postgres omnigent-server omnigent-runner; do
    echo "--- journal: $unit.service (last 60 lines)"
    sudo journalctl --no-pager -o short-iso -n 60 "_UID=$uid" "_SYSTEMD_USER_UNIT=$unit.service" 2>&1 | scrub
  done
fi
case $kind in
  baseline)
    [[ $injected == yes ]] || die 'the stall was not injected'
    ((rc != 0)) || die 'the admin-sync from before the fix passed through the stall: it does not reproduce the defect'
    grep -q 'could not apply the admin settings (OperationalError)' "$out/install.log" ||
      die "the install failed, but not at the admin settings with OperationalError: $error"
    echo "PASS baseline $job: with admin-sync from $baseline the stall breaks the install (OperationalError), as on the clean runners"
    ;;
  *)
    ((rc == 0)) || die "install.sh exited $rc"
    [[ $status_ok == yes ]] || die 'admin-sync status does not report the admin account with the stored password'
    if [[ $kind == stall ]]; then
      [[ $injected == yes ]] || die 'the stall was not injected'
      if ((waits == 0)) || [[ -z $answered ]]; then die 'admin-sync did not report waiting for the database'; fi
    fi
    echo "PASS install $job ($kind): install.sh exited 0 in $seconds s; admin-sync waited $waits time(s)${answered:+; $answered}"
    ;;
esac
