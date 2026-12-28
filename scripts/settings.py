#!/usr/bin/env python3
"""scripts/settings.py: the settings the WOOW Home Assistant add-on keeps on its Configuration
tab, for this Podman install. The Cockpit settings page (Woow_cockpit: Tools > Applications >
Omnigent > Settings) uses it; it works from a shell too.

  scripts/settings.py get             print the settings, the state of the admin password and the
                                      progress of the last apply (one JSON object)
  scripts/settings.py apply           read changes as one JSON object on stdin, check them, store a
                                      new admin password in its podman secret, then apply them in
                                      the background (transient user unit omnigent-settings-apply)
  scripts/settings.py show-password   print the admin password, only while it is the password of
                                      the admin account (not after a change in Omnigent)
  scripts/settings.py run             (internal) the background apply
  scripts/settings.py restore save FILE|check|begin NAME|end ID [FILE]
                                      (internal) scripts/backup.sh keeps the apply state in the backup;
                                      scripts/restore.sh brings it back (see below)

  Home Assistant option   here
  admin_username          OMNIGENT_ADMIN_USERNAME        in ~/.config/omnigent/omnigent.env
  admin_password          podman secret omnigent-admin-password (get never prints it)
  base_url                OMNIGENT_ACCOUNTS_BASE_URL     in omnigent.env
  mcp_public_base_url     OMNIGENT_MCP_PUBLIC_BASE_URL   in omnigent.env
  features                OMNIGENT_FEATURES              in omnigent.env

apply input: any of these keys; a missing key keeps its value, an empty admin_password keeps the
password. Input without changes is refused; retry and admin synchronization require the explicit
bound action protocol. The background apply runs scripts/install.sh --set ..., which re-renders the units,
restarts only what changed, applies the admin settings (scripts/admin-sync.sh: the later change
wins, as in the add-on 0.1.29) and runs tests/smoke.sh. A password typed here is applied even
if it was used before. Its progress and result are in ~/.local/state/omnigent/settings-apply.json
(log: settings-apply.log next to it); neither ever holds a password.

scripts/restore.sh brings back the settings of its backup, so an apply made after that backup no
longer describes the installation. scripts/backup.sh saves the apply state as it was then
(settings-apply.json in the backup directory). Restore refuses to start while an apply is queued or
running; once it has checked the backup and passed its confirmation, the apply state becomes
{"state": "idle", "restore": {"id", "backup", "started_at"}}, so neither the page nor a retry acts on an
apply from after the backup while the data is replaced. When the restore has completed (smoke test
passed) the saved state comes back with "restore" (now with finished_at) added; a saved apply that
was queued or running is "interrupted", never "succeeded". A backup without a readable saved state
(made by 0.21.0-6 or earlier) leaves the neutral state, with finished_at. A failed restore leaves the
neutral state without finished_at.

Output: one JSON object; on a refusal {"ok": false, "code", "field"?, "error"} and exit 1.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time
from urllib.parse import urlsplit

REPO = Path(__file__).resolve().parents[1]
HOME = Path(os.environ.get("HOME") or Path.home())
ENV_FILE = HOME / ".config/omnigent/omnigent.env"
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME") or HOME / ".local/state") / "omnigent"
REQUEST = STATE_DIR / "settings-request.json"
STATUS = STATE_DIR / "settings-apply.json"
LOG = STATE_DIR / "settings-apply.log"
ADMIN_LAST = STATE_DIR / "admin-sync-last.json"
UNIT = "omnigent-settings-apply.service"
SECRET = "omnigent-admin-password"
# Home Assistant option -> omnigent.env key
FIELDS = {"admin_username": "OMNIGENT_ADMIN_USERNAME", "base_url": "OMNIGENT_ACCOUNTS_BASE_URL",
          "mcp_public_base_url": "OMNIGENT_MCP_PUBLIC_BASE_URL", "features": "OMNIGENT_FEATURES"}
DEFAULT_FEATURES = "usage_page,harness_install"
INFO = {"operator_username": "OMNIGENT_RUNNER_USERNAME", "bind": "OMNIGENT_BIND", "port": "OMNIGENT_PORT",
        "pi_state": "OMNIGENT_PI_STATE"}
# Omnigent's username rule (accounts_bootstrap._USERNAME_RE), after lowercasing; install.sh also
# limits the whole name to 64 characters.
USERNAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}(@[a-z0-9.-]+\.[a-z]{2,})?")
RESERVED = {"local", "__public__"}
# The feature list rule of the PaaS service settings (format feature_list, cloud_app_template.parse_feature_list):
# names of lowercase letters, digits and '_' (at most 64 characters, '-name' turns a default feature off), separated
# by commas (ASCII or full-width); upper case ASCII is lowered, repeats are dropped, at most 32 names.
FEATURE = re.compile(r"-?[a-z][a-z0-9_]{0,63}")
FEATURE_SEPARATOR = re.compile("[,\uff0c]")
MAX_FEATURES = 32
# Rendered into Environment= lines: Quadlet splits on blanks, systemd expands "$NAME" and "%x".
UNSAFE = re.compile(r"[\s\"'\\$`%]")
MIN_PASSWORD, MAX_PASSWORD = 8, 1024
RUN_LIMIT_SECONDS = 1500
RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}\Z")
RESTORE_ID = re.compile(r"[0-9a-f]{32}\Z")
RESTORE_LOCK_WAIT = 120
SAVED_STATE_LIMIT = 256 * 1024
APPLY_STATES = ("idle", "queued", "running", "succeeded", "failed", "interrupted")
BOUND_ACTIONS_VERSION = 1


class Refusal(Exception):
    def __init__(self, code: str, message: str, field: str | None = None):
        super().__init__(message)
        self.code, self.field = code, field


def out(data: dict, code: int = 0) -> int:
    print(json.dumps(data, ensure_ascii=False), flush=True)
    return code


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def read_env() -> dict[str, str]:
    if not ENV_FILE.is_file():
        raise Refusal("not-installed", f"{ENV_FILE} not found: omnigent is not installed for this account")
    values = {}
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if sep and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            values[key] = value
    return values


def write_private(path: Path, data: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=1)
        handle.write("\n")
    os.replace(temporary, path)


def read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def unit_active() -> bool:
    # An absent transient unit is normal before the first apply. Query explicit properties so that
    # manager connection failures and transitional states cannot be mistaken for an idle unit.
    try:
        result = subprocess.run(["systemctl", "--user", "show", UNIT,
                                 "--property=LoadState", "--property=ActiveState"], timeout=20,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    except (OSError, subprocess.SubprocessError):
        raise Refusal("systemd-unavailable", "cannot verify the settings unit state") from None
    if result.returncode != 0 or len(result.stdout) > 1024:
        raise Refusal("systemd-unavailable", "cannot verify the settings unit state")
    fields = {}
    for line in result.stdout.splitlines():
        key, sep, value = line.partition("=")
        if not sep or key not in ("LoadState", "ActiveState") or key in fields:
            raise Refusal("systemd-unavailable", "cannot verify the settings unit state")
        fields[key] = value
    load, active = fields.get("LoadState"), fields.get("ActiveState")
    if load == "not-found" and active == "inactive":
        return False
    if load == "loaded" and active in ("inactive", "failed"):
        return False
    if load == "loaded" and active in ("active", "reloading", "activating", "deactivating", "refreshing"):
        return True
    raise Refusal("systemd-unavailable", "cannot verify the settings unit state")


def admin_status() -> dict:
    """scripts/admin-sync.sh status, or why it could not answer."""
    try:
        result = subprocess.run(["bash", str(REPO / "scripts/admin-sync.sh"), "status"],
                                capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired:
        return {"ok": False, "code": "timeout", "error": "the admin account check did not answer in time"}
    lines = result.stdout.strip().splitlines()
    try:
        data = json.loads(lines[-1])
    except (IndexError, ValueError):
        return {"ok": False, "code": "exec-failed", "error": "the admin account check gave no answer"}
    return data if isinstance(data, dict) else {"ok": False, "code": "exec-failed", "error": "unexpected answer"}


# ---- checks ------------------------------------------------------------------------------------
def check_username(value: str, operator: str) -> str:
    name = value.strip().lower()
    if not name:
        raise Refusal("username-empty", "the admin username is empty", "admin_username")
    if len(name) > 64 or not USERNAME.fullmatch(name) or name in RESERVED:
        raise Refusal("username-invalid", "the admin username must be lowercase letters, digits, '.', '_' and '-' "
                      "(at most 64 characters), optionally followed by @domain", "admin_username")
    if name == operator:
        raise Refusal("username-operator", f"'{name}' is the daily operator account the runner signs in with; "
                      "choose another admin username", "admin_username")
    return name


def check_password(value: str) -> str:
    if value == "":
        return ""
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise Refusal("password-control", "the admin password must not contain line breaks or control characters",
                      "admin_password")
    if len(value) < MIN_PASSWORD:
        raise Refusal("password-too-short", f"the admin password needs at least {MIN_PASSWORD} characters",
                      "admin_password")
    if len(value) > MAX_PASSWORD:
        raise Refusal("password-too-long", f"the admin password may have at most {MAX_PASSWORD} characters",
                      "admin_password")
    return value


def check_url(value: str, field: str, *, mcp: bool) -> str:
    url = value.strip()
    if not url:
        return ""
    if len(url) > 2048 or UNSAFE.search(url):
        raise Refusal("url-invalid", "the URL must not contain spaces, quotes, backslashes, '$' or '%'", field)
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise Refusal("url-invalid", "this is not a valid URL", field) from None
    if parts.scheme not in ("http", "https") or not parts.hostname or "@" in parts.netloc:
        raise Refusal("url-invalid", "use http:// or https:// with a host name and no user name or password", field)
    if port is not None and not 1 <= port <= 65535:
        raise Refusal("url-invalid", "the port of the URL is not valid", field)
    if parts.query or parts.fragment or url.endswith(("?", "#")):
        raise Refusal("url-query", "the URL must not have a query (?) or a fragment (#)", field)
    if mcp:
        if parts.scheme == "http" and parts.hostname not in ("localhost", "127.0.0.1", "::1"):
            raise Refusal("mcp-https", "the MCP URL must use https:// (http:// only for localhost)", field)
        if parts.path.rstrip("/").endswith("/mcp"):
            raise Refusal("mcp-path", "give the deployment base without /mcp; Omnigent adds the MCP path itself", field)
    return url


def check_features(value: str) -> str:
    invalid = Refusal("features-invalid", "features are names of lowercase letters, digits and '_' (at most 64 "
                      "characters) separated by commas; '-name' turns a default feature off", "features")
    if len(value) > 1024:
        raise invalid
    names: list[str] = []
    for item in FEATURE_SEPARATOR.split(value):
        entry = item.strip()
        if not entry:
            continue
        # Lowered only when ASCII: a non-ASCII letter must not turn into an ASCII one (the Kelvin sign into k).
        name = entry.lower() if entry.isascii() else entry
        if not FEATURE.fullmatch(name):
            raise invalid
        if name not in names:
            names.append(name)
    if len(names) > MAX_FEATURES:
        raise Refusal("features-too-many", f"at most {MAX_FEATURES} feature names", "features")
    return ",".join(names)


def parse_request(raw: str, env: dict[str, str]) -> tuple[dict[str, str], str]:
    """The env keys to set and the new admin password ("" keeps it)."""
    try:
        request = json.loads(raw)
    except ValueError:
        raise Refusal("input", "the input is not JSON") from None
    if not isinstance(request, dict):
        raise Refusal("input", "the input is not a JSON object")
    unknown = sorted(set(request) - set(FIELDS) - {"admin_password"})
    if unknown:
        raise Refusal("unknown-setting", "unknown settings: " + ", ".join(unknown))
    for key, value in request.items():
        if not isinstance(value, str):
            raise Refusal("input", f"{key} must be a string", key)
    operator = env.get("OMNIGENT_RUNNER_USERNAME", "operator")
    checked = {}
    if "admin_username" in request:
        checked["admin_username"] = check_username(request["admin_username"], operator)
    if "base_url" in request:
        checked["base_url"] = check_url(request["base_url"], "base_url", mcp=False)
    if "mcp_public_base_url" in request:
        checked["mcp_public_base_url"] = check_url(request["mcp_public_base_url"], "mcp_public_base_url", mcp=True)
    if "features" in request:
        checked["features"] = check_features(request["features"])
    password = check_password(request.get("admin_password", ""))
    current = current_settings(env)
    changes = {FIELDS[key]: value for key, value in checked.items() if value != current[key]}
    return changes, password


def current_settings(env: dict[str, str]) -> dict[str, str]:
    values = {key: env.get(name, "") for key, name in FIELDS.items()}
    if "OMNIGENT_FEATURES" not in env:  # installs up to 0.21.0-3 had it fixed in the unit
        values["features"] = DEFAULT_FEATURES
    return values


# ---- commands ----------------------------------------------------------------------------------
def apply_state() -> dict:
    status = read_json(STATUS) or {"state": "idle"}
    if status.get("state") in ("queued", "running") and not unit_active():
        status = read_json(STATUS) or {"state": "idle"}  # it may have finished between the two reads
        if status.get("state") in ("queued", "running"):
            status = {**status, "state": "interrupted"}
    if status.get("state") == "running":
        try:
            status["log_tail"] = LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-12:]
        except OSError:
            pass
    return status


def cmd_get() -> int:
    env = read_env()
    admin = admin_status()
    return out({"ok": True, "schema": 1, "package_version": (REPO / "VERSION").read_text().strip(),
                "settings": current_settings(env),
                "info": {key: env.get(name, "") for key, name in INFO.items()},
                "admin": admin, "apply": apply_state(), "bound_actions": BOUND_ACTIONS_VERSION})


def cmd_apply() -> int:
    env = read_env()
    raw = sys.stdin.read(64 * 1024 + 1)
    if len(raw) > 64 * 1024:
        raise Refusal("input", "the input is larger than 64 KiB")
    parse_request(raw, env)  # reject malformed requests before creating the lock directory
    with settings_lock():
        changes, password = parse_request(raw, read_env())
        if not changes and not password:
            if json.loads(raw):
                # It names settings, all of them with the values they already have (the same feature names in
                # another spelling, say): nothing to do, as every other settings engine answers. Only the empty
                # request is what an old Cockpit page sent to retry a run or sync the admin account.
                raise Refusal("no-change", "nothing to change: the settings already have these values")
            raise Refusal("bound-action-required", "此操作需要新版 Cockpit：請更新 Cockpit 和 Omnigent 套件，重新讀取設定後選擇重試或管理員動作。")
        return apply_locked(changes, password)


@contextlib.contextmanager
def settings_lock(wait: float = 0):
    """Serialize every apply/action through validation, state check, request write and unit launch."""
    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(STATE_DIR / "settings.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise Refusal("busy", "another settings operation is being prepared") from None
                time.sleep(0.5)
        yield
    finally:
        os.close(fd)


def cmd_action() -> int:
    raw = sys.stdin.read(64 * 1024 + 1)
    try:
        request = json.loads(raw) if len(raw) <= 64 * 1024 else None
    except ValueError:
        request = None
    if not isinstance(request, dict) or request.get("operation") not in ("retry", "sync-admin"):
        raise Refusal("input", "invalid bound action")
    operation = request["operation"]
    expected_id = request.get("id")
    if operation == "retry":
        if set(request) != {"operation", "id"} or not isinstance(expected_id, str) or not RUN_ID.fullmatch(expected_id):
            raise Refusal("input", "retry requires a valid run id")
    else:
        if set(request) != {"operation", "id", "state", "admin", "username"} or request["admin"] not in ("missing", "pending"):
            raise Refusal("input", "sync-admin requires an observed state")
        if not isinstance(request["username"], str) or not request["username"] or len(request["username"]) > 254:
            raise Refusal("input", "sync-admin requires the observed username")
        if expected_id is not None and (not isinstance(expected_id, str) or not RUN_ID.fullmatch(expected_id)):
            raise Refusal("input", "invalid run id")
        if request["state"] not in ("idle", "succeeded", "failed", "interrupted"):
            raise Refusal("input", "invalid run state")
        if expected_id is None and request["state"] != "idle":
            raise Refusal("input", "the observed run has no id")
    read_env()
    with settings_lock():
        read_env()
        if unit_active():
            raise Refusal("busy", "the settings are being applied; wait until that finishes")
        previous = apply_state()
        if operation == "retry":
            if previous.get("id") != expected_id or previous.get("state") not in ("failed", "interrupted"):
                raise Refusal("stale-run", "the specified failed run is no longer the last run")
            if not isinstance(previous.get("set"), dict):
                raise Refusal("stale-run", "the last run has no readable plan")
            return apply_locked({}, "", mode="retry", previous=previous)
        if previous.get("id") != expected_id or previous.get("state") != request["state"]:
            raise Refusal("stale-run", "the last run changed; read the settings again")
        admin = admin_status()
        if not admin.get("ok") or admin.get("password") != request["admin"] or admin.get("username") != request["username"]:
            raise Refusal("stale-admin", "the admin state changed; read the settings again")
        return apply_locked({}, "", mode="sync-admin", previous=previous)


def apply_locked(changes, password, *, mode="legacy", previous=None):
    if unit_active():
        raise Refusal("busy", "the settings are being applied; wait until that finishes")
    changed = [key for key, name in FIELDS.items() if name in changes] + (["admin_password"] if password else [])
    typed, again = bool(password), not changes and not password
    if again:
        previous = previous if previous is not None else apply_state()
        if mode != "sync-admin" and previous.get("state") in ("failed", "interrupted") and isinstance(previous.get("set"), dict):
            # Run it again with what it was asked to set. A password typed for it is still applied as
            # typed unless its admin step already succeeded.
            changes, changed = previous["set"], previous.get("changes", [])
            typed = bool(previous.get("typed")) and not (previous.get("admin") or {}).get("ok")
        elif mode != "sync-admin" and admin_status().get("password") not in ("pending", "missing"):
            raise Refusal("no-change", "nothing to change: the settings already have these values")
        # else the admin account does not match the saved settings yet (the secret was replaced by
        # hand, or the account is missing): apply them as they are, as a restart of the add-on does
    request_id = time.strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}-{secrets.token_hex(16)}"
    if password:
        result = subprocess.run(["podman", "secret", "create", "--replace", "--label", "io.woowtech.app=omnigent",
                                 SECRET, "-"], input=password, capture_output=True, text=True, timeout=60)
        password = ""
        if result.returncode:
            raise Refusal("secret-failed", f"could not store the new admin password in the podman secret {SECRET}; "
                          "nothing was changed")
    request = {"id": request_id, "requested_at": now(), "set": changes, "typed": typed, "changes": changed}
    if again:
        request["again"] = True
    write_private(REQUEST, request)
    write_private(STATUS, {**request, "state": "queued"})
    start = subprocess.run(["systemd-run", "--user", "--quiet", "--collect", f"--unit={UNIT}",
                            f"--property=RuntimeMaxSec={RUN_LIMIT_SECONDS}",
                            f"--description=Apply omnigent settings ({request_id})", "--",
                            sys.executable, "-I", str(Path(__file__).resolve()), "run"],
                           capture_output=True, text=True, timeout=60)
    if start.returncode:
        write_private(STATUS, {**request, "state": "failed", "finished_at": now(), "code": "start-failed",
                               "error": "could not start the background apply (systemd-run --user)"})
        raise Refusal("start-failed", "could not start the background apply (systemd-run --user); "
                      + ("the new admin password is stored and is applied the next time the settings are applied"
                         if "admin_password" in changed else "nothing was changed"))
    return out({"ok": True, "started": True, "id": request_id, "changes": changed})


def cmd_run() -> int:
    request = read_json(REQUEST)
    if not request or not isinstance(request.get("set"), dict):
        write_private(STATUS, {"state": "failed", "finished_at": now(), "code": "no-request",
                               "error": "no settings request to apply"})
        return 1
    # The status keeps what was asked (never a password) so a failed apply can be run again.
    status = {key: request[key] for key in ("id", "requested_at", "set", "typed", "changes", "again") if key in request}
    status.update(state="running", started_at=now())
    status.setdefault("changes", [])
    write_private(STATUS, status)
    argv = ["bash", str(REPO / "scripts/install.sh")]
    for key, value in request["set"].items():
        argv += ["--set", f"{key}={value}"]
    env = dict(os.environ, OMNIGENT_ADMIN_SYNC_TYPED="1" if request.get("typed") else "0")
    started = time.time()
    LOG.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(LOG, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as log:
        log.write(f"{now()} applying {', '.join(status['changes']) or 'the saved settings'}\n")
        log.flush()
        try:
            code = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=env,
                                  timeout=RUN_LIMIT_SECONDS - 60).returncode
        except subprocess.TimeoutExpired:
            code = 124
        log.write(f"{now()} install.sh exited {code}\n")
    REQUEST.unlink(missing_ok=True)
    admin = read_json(ADMIN_LAST)
    if admin is not None and ADMIN_LAST.stat().st_mtime < started:
        admin = None  # from an earlier run: install.sh stopped before the admin step
    tail = LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]
    final = {**status, "state": "succeeded" if code == 0 else "failed", "finished_at": now(), "exit_code": code}
    if admin is not None:
        final["admin"] = admin
    if code:
        final["code"] = "timeout" if code == 124 else "install-failed"
        final["error"] = "scripts/install.sh did not finish in time" if code == 124 else \
            "scripts/install.sh stopped; see the log"
        final["log_tail"] = tail
    write_private(STATUS, final)
    return 0 if code == 0 else 1


def saved_apply_state(path: Path) -> dict | None:
    """The apply state scripts/backup.sh saved, if it is one this script could have written; None otherwise.
    A retry runs its plan (install.sh --set), so only the settings this script sets may appear in it."""
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > SAVED_STATE_LIMIT:
            return None
    except OSError:
        return None
    status = read_json(path)
    if status is None or status.get("state") not in APPLY_STATES:
        return None
    if "id" in status and not (isinstance(status["id"], str) and RUN_ID.fullmatch(status["id"])):
        return None
    plan = status.get("set", {})
    if not isinstance(plan, dict) or any(key not in FIELDS.values() or not isinstance(value, str) or len(value) > 2048
                                         or UNSAFE.search(value) for key, value in plan.items()):
        return None
    changes = status.get("changes", [])
    if not isinstance(changes, list) or any(name not in (*FIELDS, "admin_password") for name in changes):
        return None
    status.pop("restore", None)
    if status["state"] in ("queued", "running"):
        status["state"] = "interrupted"  # its unit is gone; what it changed is not known
    return status


def cmd_restore(argv: list[str]) -> int:
    """(internal) save FILE: scripts/backup.sh keeps the current apply state. check: no apply is queued or running.
    begin NAME: the same check, then the last apply is replaced with a neutral state naming the backup. end ID [FILE]:
    the restore has completed; the state saved in FILE comes back (or the neutral one stays), marked finished, unless
    something else (an apply started during the restore) has replaced the neutral state since."""
    if len(argv) == 2 and argv[0] == "save":
        status = read_json(STATUS)
        if status is None:
            return out({"ok": True, "saved": False})
        write_private(Path(argv[1]), status)
        return out({"ok": True, "saved": True})
    if argv == ["check"]:
        with settings_lock():
            if unit_active():
                raise Refusal("busy", "the settings are being applied; wait until that finishes, then restore")
        return out({"ok": True})
    if len(argv) == 2 and argv[0] == "begin":
        with settings_lock():
            if unit_active():
                raise Refusal("busy", "the settings are being applied; wait until that finishes, then restore")
            name = re.sub(r"[^A-Za-z0-9._-]", "_", argv[1])[:128] or "backup"
            restore = {"id": secrets.token_hex(16), "backup": name, "started_at": now()}
            write_private(STATUS, {"state": "idle", "restore": restore})
            REQUEST.unlink(missing_ok=True)  # only a queued or running apply uses it, and none is
        return out({"ok": True, "id": restore["id"]})
    if len(argv) in (2, 3) and argv[0] == "end" and RESTORE_ID.fullmatch(argv[1]):
        saved = saved_apply_state(Path(argv[2])) if len(argv) == 3 else None
        with settings_lock(wait=RESTORE_LOCK_WAIT):
            status = read_json(STATUS) or {}
            restore = status.get("restore")
            if status.get("state") != "idle" or not isinstance(restore, dict) or restore.get("id") != argv[1]:
                return out({"ok": True, "kept": True})  # a later apply is the current state now
            restore = {**restore, "finished_at": now()}
            write_private(STATUS, {**saved, "restore": restore} if saved else {"state": "idle", "restore": restore})
        return out({"ok": True, "state": saved["state"] if saved else "idle",
                    "saved": "restored" if saved else "invalid" if len(argv) == 3 else "none"})
    raise Refusal("input", "usage: settings.py restore save FILE|check|begin BACKUP_NAME|end RESTORE_ID [FILE]")


def cmd_show_password() -> int:
    read_env()
    admin = admin_status()
    if admin.get("password") != "current":
        raise Refusal("password-not-current", "the podman secret is not the admin account's password now "
                      "(it was changed in Omnigent, or a new one is not applied yet)")
    result = subprocess.run(["podman", "secret", "inspect", "--showsecret", "--format", "{{.SecretData}}", SECRET],
                            capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise Refusal("secret-failed", f"could not read the podman secret {SECRET}")
    return out({"ok": True, "username": admin.get("username"), "admin_password": result.stdout.rstrip("\n")})


def main(argv: list[str]) -> int:
    commands = {"get": cmd_get, "apply": cmd_apply, "action": cmd_action, "run": cmd_run, "show-password": cmd_show_password}
    if not argv or not (argv[0] == "restore" and len(argv) > 1 or len(argv) == 1 and argv[0] in commands):
        print(__doc__.strip().split("\n\n")[1], file=sys.stderr)
        return 2
    try:
        return cmd_restore(argv[1:]) if argv[0] == "restore" else commands[argv[0]]()
    except Refusal as refusal:
        data = {"ok": False, "code": refusal.code, "error": str(refusal)}
        if refusal.field:
            data["field"] = refusal.field
        return out(data, 1)
    except (OSError, subprocess.SubprocessError) as error:
        return out({"ok": False, "code": "failed", "error": f"{type(error).__name__}: {error}"}, 1)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
