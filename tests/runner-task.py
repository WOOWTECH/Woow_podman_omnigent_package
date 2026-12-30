#!/usr/bin/env python3
"""tests/runner-task.py: the runner is connected and does one trivial task, without any model.

Disposable CI hosts only (tests/release-upgrade-ci.sh, .github/workflows/omnigent-023.yml).
Inside omnigent-runner, with the login the runner itself stored (omnigent.cli_auth), this:

  1. lists the account's hosts (GET /v1/hosts): the online hosts that are not sandboxes;
  2. asks the server to create a new directory on them (POST /v1/hosts/{id}/directories) until
     one does it: the server forwards the request through the host tunnel and the runner
     creates it (a just-stopped earlier runner container answers 409);
  3. lists the parent directory through the server (GET /v1/hosts/{id}/filesystem/...) and needs
     the new entry, and checks in the runner's own filesystem that the directory exists.

No session is started, no harness runs and no model provider is contacted. Only fixed status
lines are printed: never a token, host id or response body.
"""
import os
import subprocess
import sys

PROBE = r'''
import json, os, secrets, sys, time, urllib.error, urllib.parse, urllib.request
from omnigent.cli_auth import load_token

def stop(code):
    print("FAIL " + code)
    sys.exit(1)

server = os.environ.get("OMNIGENT_SERVER_URL", "").rstrip("/")
server or stop("no-server-url")
token = load_token(server)
token or stop("no-runner-login")

def call(method, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(server + path, data=data, method=method,
                                     headers={"Authorization": "Bearer " + token,
                                              "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        return error.code, None

# The host daemon may still be connecting right after a restart, and a host record of a runner
# container that stopped a moment ago can still count as online: the server answers 409 for it.
# The runner's own host is the online host on which the directory gets created.
name = "runner-task-" + secrets.token_hex(6)
host = created = None
for _ in range(60):
    status, reply = call("GET", "/v1/hosts")
    status == 200 or stop("hosts-http-%d" % status)
    online = [h["host_id"] for h in reply.get("hosts", [])
              if h.get("status") == "online" and not h.get("sandbox_provider")]
    for candidate in online:
        status, made = call("POST", "/v1/hosts/%s/directories" % urllib.parse.quote(candidate), {"path": "~/" + name})
        if status == 200:
            host, created = candidate, (made or {}).get("path") or ""
            break
        status in (404, 409, 502, 504) or stop("create-dir-http-%d" % status)
    if host:
        break
    time.sleep(5)
host or stop("no-online-host-did-the-task")
print("PASS the runner's host is online")
created.endswith("/" + name) or stop("create-dir-path")
os.path.isdir(created) or stop("dir-not-on-runner")
print("PASS the server had the runner create a directory on its host")

parent = created.rsplit("/", 1)[0].lstrip("/")
status, listing = call("GET", "/v1/hosts/%s/filesystem/%s?limit=500" % (urllib.parse.quote(host), urllib.parse.quote(parent)))
status == 200 or stop("list-dir-http-%d" % status)
entries = [e.get("name") or e.get("path", "").rsplit("/", 1)[-1] for e in (listing or {}).get("data", [])]
name in entries or stop("dir-not-listed")
print("PASS the server listed the new directory through the runner")
os.rmdir(created)
'''


def main():
    result = subprocess.run(["podman", "exec", "-i", "omnigent-runner", "python3", "-"],
                            input=PROBE, text=True, capture_output=True, timeout=600)
    # Only the probe's own fixed lines are shown; a traceback could quote a response.
    lines = [line for line in result.stdout.splitlines() if line.startswith(("PASS ", "FAIL "))]
    for line in lines:
        print(line)
    if result.returncode != 0:
        if not any(line.startswith("FAIL ") for line in lines):
            print("FAIL runner-task-probe (exit %d)" % result.returncode)
        return 1
    print("PASS runner task without a model")
    return 0


if __name__ == "__main__":
    sys.exit(main())
