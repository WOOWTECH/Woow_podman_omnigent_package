#!/usr/bin/env bash
# tests/health-refresh.sh: run systemd/omnigent-server-health.service on a real rootless podman
# under systemd --user, against stand-in containers named omnigent-server (a public alpine image
# by digest; no omnigent image, no secrets). CI only (a throwaway runner): it creates and removes
# containers named omnigent-server and omnigent-postgres and installs the unit for this user.
#
#   1. still in its start period, check failing     -> the unit must succeed (health "starting")
#   2. start period over, check failing, unhealthy  -> the unit must fail
#   3. check passing                                -> the unit must succeed
#   4. control: the unit as released before this change fails in case 1 (the defect)
# Exit 0 only when all four hold.
set -uo pipefail
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
IMAGE=docker.io/library/alpine@sha256:49340b346798875b5592e5d420241f2f9cfba5f47e62ebb1446a1b34734e898f
UNIT=omnigent-server-health.service
UDIR=$HOME/.config/systemd/user
export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}
fail=0

podman pull -q "$IMAGE" >/dev/null || { echo "FAIL: cannot pull $IMAGE"; exit 1; }
mkdir -p "$UDIR"

server() { # server <health-cmd> <start-period>
  podman rm -f -t 0 omnigent-server >/dev/null 2>&1
  podman run -d --name omnigent-server --health-cmd "$1" --health-interval 0 \
    --health-start-period "$2" --health-retries 1 "$IMAGE" sleep 600 >/dev/null
}
health() { podman inspect --format '{{.State.Health.Status}}' omnigent-server; }
run_unit() { # run_unit <unit file>: exit status of a start of the oneshot
  cp "$1" "$UDIR/$UNIT"
  systemctl --user daemon-reload
  systemctl --user reset-failed "$UNIT" 2>/dev/null
  systemctl --user start "$UNIT"
}
expect() { # expect <ok|fail> <label> <rc>
  local want=$1 label=$2 rc=$3
  if [[ $want == ok && $rc == 0 ]] || [[ $want == fail && $rc != 0 ]]; then
    echo "ok   $label (rc=$rc, health $(health))"
  else
    echo "FAIL $label (rc=$rc, health $(health)), expected $want"
    fail=1
  fi
}

podman rm -f -t 0 omnigent-postgres >/dev/null 2>&1
podman run -d --name omnigent-postgres "$IMAGE" sleep 600 >/dev/null  # no health check: its line is "-" anyway

server false 300s
run_unit "$REPO/systemd/$UNIT"; expect ok '1 start period, failing check' $?

server false 0s
podman healthcheck run omnigent-server >/dev/null 2>&1  # one failure after a zero start period: unhealthy
run_unit "$REPO/systemd/$UNIT"; expect fail '2 after the start period, failing check' $?

server true 300s
run_unit "$REPO/systemd/$UNIT"; expect ok '3 passing check' $?

old=$(mktemp)
sed 's|^ExecStart=/bin/sh -c .podman healthcheck run omnigent-server.*$|ExecStart=podman healthcheck run omnigent-server|' \
  "$REPO/systemd/$UNIT" >"$old"
grep -qx 'ExecStart=podman healthcheck run omnigent-server' "$old" || { echo "FAIL: could not build the control unit"; fail=1; }
server false 300s
run_unit "$old"; expect fail '4 control: the earlier unit fails in the start period' $?

systemctl --user reset-failed "$UNIT" 2>/dev/null
podman rm -f -t 0 omnigent-server omnigent-postgres >/dev/null 2>&1
((fail == 0)) && echo "health-refresh: all checks passed"
exit "$fail"
