#!/usr/bin/env python3
"""tests/runner-task.py: the runner is connected and does one trivial task, without any model.

Disposable CI hosts only (tests/release-upgrade-ci.sh, .github/workflows/omnigent-023.yml).
Inside omnigent-runner, with the login the runner itself stored (omnigent.cli_auth), this:

  1. lists the account's hosts (GET /v1/hosts) and needs exactly one online host that is not a
     sandbox: the runner's own host daemon;
  2. asks the server to create a new directory on that host (POST /v1/hosts/{id}/directories):
     the server forwards the request through the host tunnel and the runner creates it;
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

host = None
for _ in range(60):  # the host daemon may still be connecting right after a restart
    status, reply = call("GET", "/v1/hosts")
    status == 200 or stop("hosts-http-%d" % status)
    online = [h for h in reply.get("hosts", [])
              if h.get("status") == "online" and not h.get("sandbox_provider")]
    if len(online) == 1:
        host = online[0]["host_id"]
        break
    len(online) <= 1 or stop("more-than-one-online-host")
    time.sleep(5)
host or stop("no-online-host")
print("PASS the runner's host is online")

name = "runner-task-" + secrets.token_hex(6)
status, reply = call("POST", "/v1/hosts/%s/directories" % urllib.parse.quote(host), {"path": "~/" + name})
status == 200 or stop("create-dir-http-%d" % status)
created = (reply or {}).get("path") or ""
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
