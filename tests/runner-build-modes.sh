#!/usr/bin/env bash
# tests/runner-build-modes.sh CHECKOUT TAG LIST: build the runner image from CHECKOUT the way
# scripts/install.sh does (same podman build line, the checkout itself is the build context),
# write the image's file list (path, type, mode, owner, link target; no times or sizes; the build
# time in npm's debug log name is replaced by <time>) to LIST,
# then start the image the way the quadlet does (UserNS=keep-id:uid=1000,gid=1000, the image's
# own tini entrypoint) and check that the runner can exec its tools and read the rootfs/ files.
#
# Exit 0: the image works. Exit 3: the image was built but cannot run as the runner (the defect
# this test was written for: a checkout made under umask 077 has a 0700 rootfs/, and COPY rootfs/ /
# used to make /usr unreadable inside the runner). Any other status: the test itself failed.
#
# RUNNER_BUILD_NO_CACHE=1 builds with --no-cache and fails if any step still comes from the
# cache, so every image is a build of its own (the comparison of file lists needs that: buildah
# reuses a COPY layer from another build when the content digest matches). The image ID goes to
# LIST.id.
#
# Meant for a disposable CI machine (.github/workflows/runner-build-modes.yml): it builds images.
set -euo pipefail

[[ $# -eq 3 ]] || { echo "usage: $0 CHECKOUT TAG LIST" >&2; exit 2; }
checkout=$1
tag=$2
list=$3

echo "--- build $tag from a checkout with rootfs/ mode $(stat -c %a -- "$checkout/rootfs") (umask of the checkout)"
no_cache=()
[[ ${RUNNER_BUILD_NO_CACHE:-} == 1 ]] && no_cache=(--no-cache)
podman build "${no_cache[@]}" --format docker -t "$tag" --build-arg "BUILD_VERSION=ci" \
  -f "$checkout/Containerfile.runner" "$checkout" 2>&1 | tee "$list.build.log"
if [[ ${#no_cache[@]} -gt 0 ]] && grep -q -- '--> Using cache' "$list.build.log"; then
  echo "FAIL $tag: a step came from the cache despite --no-cache" >&2
  exit 2
fi
podman image inspect --format '{{.Id}}' "$tag" >"$list.id"
echo "--- image $(cut -c1-12 "$list.id")"

cid=$(podman create "$tag")
podman export "$cid" | python3 -c '
import re, sys, tarfile
kinds = {tarfile.DIRTYPE: "d", tarfile.SYMTYPE: "l", tarfile.LNKTYPE: "h"}
with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as archive:
    rows = []
    for member in archive:
        name = member.name[2:] if member.name.startswith("./") else member.name
        name = "/" + name.strip("/")
        name = re.sub(r"(/\.npm/_logs/)\d{4}-\d\d-\d\dT[\d_]+Z(-debug)", r"\1<time>\2", name)
        rows.append("%s %s %04o %d:%d %s" % (name, kinds.get(member.type, "f"), member.mode & 0o7777,
                                            member.uid, member.gid, member.linkname))
for row in sorted(rows):
    print(row)
' >"$list"
podman rm -f "$cid" >/dev/null
echo "--- $(wc -l <"$list") entries; the paths the build context reaches:"
grep -E '^/(usr|usr/local|usr/local/bin|usr/local/bin/(pi-code|omnigent-runner-[a-z-]+)|usr/bin/pi|usr/bin/tini) ' "$list"

# The runner as the quadlet starts it: keep-id maps the host user to uid 1000, which is not the
# owner of the image's files, so every directory on the way must be searchable by others.
# shellcheck disable=SC2016 # runs inside the container, expanded there
check='set -e
for f in /usr/local/bin/pi-code /usr/local/bin/omnigent-runner-loop /usr/local/bin/omnigent-runner-login /usr/local/bin/omnigent-runner-configure-pi; do
  test -r "$f" && test -x "$f" || { echo "not readable and executable: $f"; exit 1; }
done
test -r /usr/bin/pi
omnigent --version >/dev/null
echo "runner can exec: uid $(id -u)"'
echo "--- start $tag as the runner (keep-id uid 1000, tini entrypoint)"
if podman run --rm --userns=keep-id:uid=1000,gid=1000 "$tag" /bin/sh -c "$check"; then
  echo "OK   $tag works as the runner"
else
  echo "FAIL $tag cannot run as the runner"
  exit 3
fi
