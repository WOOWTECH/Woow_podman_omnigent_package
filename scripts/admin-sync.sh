#!/usr/bin/env bash
# scripts/admin-sync.sh: keep the Omnigent admin account in line with OMNIGENT_ADMIN_USERNAME
# (omnigent.env) and the podman secret omnigent-admin-password; the later change wins (see
# scripts/admin-sync.py, the counterpart of the WOOW Home Assistant add-on's init-admin-sync).
#
#   scripts/admin-sync.sh sync [--typed]   apply; scripts/install.sh runs it once the server is up
#                                          (--typed: the owner has just set the password, apply it
#                                          even if it was used before)
#   scripts/admin-sync.sh status           report only; changes nothing
#
# Runs scripts/admin-sync.py inside the running omnigent-server container, with the server's own
# Omnigent. Prints one JSON object on stdout; exit 0 on success, 1 when the settings cannot be
# applied or the server is not running. The password and the database URL go from the podman
# secrets through jq into the container's stdin: never in argv, never printed.
# shellcheck source-path=SCRIPTDIR
set -euo pipefail
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
# shellcheck source=lib/quadlet-lib.sh
. "$REPO/scripts/lib/quadlet-lib.sh"
export QL_LOG_PREFIX=admin-sync
ENV_FILE=$HOME/.config/omnigent/omnigent.env
CONTAINER=omnigent-server

fail() { # fail <code> <message>: the JSON every caller understands
  jq -cn --arg c "$1" --arg e "$2" '{ok:false, code:$c, error:$e}'
  exit 1
}
mode=${1:-}
case $mode in
  sync) [[ $# -le 2 && ${2:---typed} == --typed ]] || { echo 'usage: admin-sync.sh sync [--typed] | status' >&2; exit 2; } ;;
  status) [[ $# -eq 1 ]] || { echo 'usage: admin-sync.sh sync [--typed] | status' >&2; exit 2; } ;;
  *) echo 'usage: admin-sync.sh sync [--typed] | status' >&2; exit 2 ;;
esac
[[ -f $ENV_FILE ]] || fail not-installed "$ENV_FILE not found (not installed?)"
QL_ENV_MODE_CHECK=0 ql_env_load "$ENV_FILE"
user=$(ql_env_get OMNIGENT_ADMIN_USERNAME) || fail settings "OMNIGENT_ADMIN_USERNAME is not set in $ENV_FILE"
[[ $(podman inspect --format '{{.State.Running}}' "$CONTAINER" 2>/dev/null || true) == true ]] \
  || fail not-running "$CONTAINER is not running"
for name in omnigent-admin-password omnigent-database-url; do
  podman secret exists "$name" 2>/dev/null || fail secret-missing "the podman secret $name does not exist"
done

script=$(<"$REPO/scripts/admin-sync.py")
secret() { podman secret inspect --showsecret --format '{{.SecretData}}' "$1"; }
# Each secret is one line (install.sh refuses database passwords that need encoding; the
# settings refuse control characters in the admin password); jq -R reads one line per input.
rc=0
out=$({ secret omnigent-database-url; secret omnigent-admin-password; } \
  | jq -Rn --arg u "$user" '{username:$u, database_url:input, password:input}' \
  | podman exec -i "$CONTAINER" python -I -c "$script" "$@") || rc=$?
# admin-sync.py always answers with one JSON object; anything else is a failure of podman exec.
if ! jq -e 'type == "object" and has("ok")' >/dev/null 2>&1 <<<"$out"; then
  fail exec-failed "could not run admin-sync.py in $CONTAINER (exit $rc)"
fi
printf '%s\n' "$out"
((rc == 0))
