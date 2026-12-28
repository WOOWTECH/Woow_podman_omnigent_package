"""Keep the Omnigent admin account in line with the package settings; the later change wins.

Runs inside the omnigent-server container (scripts/admin-sync.sh starts it with
`podman exec -i omnigent-server python -I -c <this file> MODE`), so it uses the server's
own Omnigent account store and password hashing. It is the Podman counterpart of the
WOOW Home Assistant add-on's init-admin-sync (Woow_ha_omnigent_addon 0.1.29); both decide
the same way.

Omnigent reads OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD only while no account has a password
yet. Up to 0.21.0-3 the package relied on that alone, so a changed OMNIGENT_ADMIN_USERNAME
never reached an existing install and a password changed in Omnigent broke the smoke test.
The settings are OMNIGENT_ADMIN_USERNAME in omnigent.env and the podman secret
omnigent-admin-password (the Cockpit settings page and scripts/settings.py write both):

- the account named by the username does not exist    -> create it as an admin with the
                                                         secret's password
- its password is the secret's                         -> change nothing (signs nobody out)
- the secret changed since it was last applied, or     -> set it and revoke the account's
  the owner just typed it (--typed)                       earlier sign-ins, as Omnigent's
                                                         Change password and admin Reset do
- the secret is the value applied before, but the      -> the password was changed in
  account has another password                            Omnigent after that: keep it

The account is also made an admin if it is not one. A podman secret cannot be empty, so
unlike the add-on's admin_password nothing is cleared: the secret keeps the value that was
applied last (as the add-on's `!secret` admin_password does), and a new value is applied the
next time the settings are applied. Typing the same password again on the settings page
applies it too (--typed).

The value last applied is recorded in /data/admin-sync.json (the omnigent-server-data
volume, so a backup restores it together with the database it describes) as an Omnigent
password hash, never the password. Without that record (the first run after updating from
0.21.0-3 or earlier) nothing tells which side changed last: a different password is then
kept and the secret recorded as applied, so nothing signed in with the account stops
working.

Other accounts are left alone, including the earlier admin when the username changes.

Before it opens the account store, the process waits until it resolves the database host
and that host accepts a TCP connection, for at most "wait_db" seconds (scripts/admin-sync.sh
asks for 120 on sync, 0 on status; 0 or absent: no wait). On a first install a new process in
omnigent-server could not resolve omnigent-postgres for 20 to 50 s right after the runner
container joined the omnigent network (3 of 4 clean installs on GitHub runners, 2026-12-27),
while the server kept the connections it had opened at its start and /health answered, so
sync failed with OperationalError. Each failed try is reported on stderr; when the time is up
it fails with code database-unreachable, before anything is read or written.

Modes: `sync [--typed]` applies, `status` only reports and writes nothing. Input on stdin:
one JSON object {"username", "password", "database_url", "wait_db" (optional)}; the password
and the database URL never reach argv or a log. Output on stdout: one JSON object (ok,
username, password state current|omnigent|pending|missing, action, lines, error). Exit 0 on
success, 1 when the settings cannot be applied (nothing was written then), 2 on a usage error.
`check` verifies that the bundled Omnigent provides the functions used here.
"""
from __future__ import annotations

import inspect
import json
import os
import socket
import sys
import time
import urllib.parse
from collections.abc import Callable
from pathlib import Path

# Omnigent's limits for a new password (_MIN_PASSWORD_LENGTH and the 1024-character field
# limit in omnigent/server/routes/accounts_auth.py). A password that already works is kept
# as it is; they apply only when the password has to change.
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 1024

STATE_FILE = "/data/admin-sync.json"
# Waiting for the database (see the module docstring): a TCP connect may take this long, and
# "wait_db" may ask for at most MAX_WAIT seconds.
CONNECT_TIMEOUT = 5
MAX_WAIT = 900
# What a record of the add-on looks like after its option was cleared; never written here,
# but accepted, so a record moved from the add-on is understood.
CLEARED = {"username": None, "password_hash": None}


class SyncError(Exception):
    """A refusal the owner can fix in the settings. The message is safe to show."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class Result:
    """What sync() did, and what is left for main()."""

    def __init__(self, action: str, lines: list[str], *, record: dict | None = None):
        self.action = action  # none | promoted | created | set | kept
        self.lines = lines
        # The new record of the applied value; None leaves the record as it is.
        self.record = record


def check_new_password(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise SyncError("password-too-short",
                        f"the admin password has fewer than {MIN_PASSWORD_LENGTH} characters, which Omnigent "
                        "does not accept as a new password. Nothing was changed.")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise SyncError("password-too-long",
                        f"the admin password has more than {MAX_PASSWORD_LENGTH} characters, which Omnigent "
                        "does not accept. Nothing was changed.")


def applied_before(state: dict | None, username: str, password: str,
                   password_matches: Callable[[str, str], bool]) -> bool | None:
    """Whether the secret is the value last applied to *username*; None when there is no record."""
    if state is None:
        return None
    recorded = state.get("password_hash")
    if state.get("username") != username or not recorded:
        return False
    return password_matches(password, recorded)


def status(store, username: str, password: str, *, state: dict | None,
           password_matches: Callable[[str, str], bool]) -> dict:
    """The state of the account against the settings; writes nothing."""
    account = store.get_user(username)
    if account is None:
        return {"exists": False, "is_admin": False, "password": "missing"}
    current = store.get_password_hash(username)
    if current is not None and password_matches(password, current):
        state_name = "current"
    elif current is not None and applied_before(state, username, password, password_matches) is not False:
        state_name = "omnigent"
    else:
        state_name = "pending"
    return {"exists": True, "is_admin": bool(account.is_admin), "password": state_name}


def sync(store, username: str, password: str, *, state: dict | None, typed: bool,
         hash_password: Callable[[str], str], password_matches: Callable[[str, str], bool]) -> Result:
    """Bring *username* in line with the settings, letting the later change win.

    *store* is Omnigent's SqlAlchemyAccountStore (or a test double with the same methods).
    *state* is the record of the value last applied, None when there is none. *typed*: the
    owner has just set this password, so it is the later change even if it was used before.
    Raises SyncError before writing anything when the settings cannot be applied.
    """
    account = store.get_user(username)
    current = None if account is None else store.get_password_hash(username)
    lines: list[str] = []
    promoted = False

    def promote():
        nonlocal promoted
        if not account.is_admin:
            store.set_admin(username, True)
            promoted = True
            lines.append(f"'{username}' was not an admin: made it an admin, because the settings name it")

    if current is not None and password_matches(password, current):
        promote()
        return Result("promoted" if promoted else "none",
                      lines or [f"'{username}' already matches the settings; nothing was changed"],
                      record={"username": username, "password_hash": current})

    if current is not None and not typed:
        before = applied_before(state, username, password, password_matches)
        if before is not False:
            # The secret is the value applied before (or nothing records what was applied):
            # the account's password was set in Omnigent since. That is the later change.
            promote()
            if before:
                lines.append(f"the password of '{username}' was changed in Omnigent after the settings were "
                             "last applied. That is the later change, so the account keeps it, and nothing "
                             "signed in with it stops working.")
                return Result("kept", lines)
            lines.append(f"the admin password in the settings is not the password of '{username}', and no "
                         "record tells which was changed last (the first run since the update). The account "
                         "keeps its password, which may have been changed in Omnigent, so nothing signed in "
                         "with it stops working. To use the password in the settings instead, set it again.")
            # Record the secret as applied, so later runs keep the account's password too.
            return Result("kept", lines, record={"username": username, "password_hash": hash_password(password)})

    # The secret changed since it was last applied (or was just typed), or the account does
    # not exist or has no password: apply it.
    check_new_password(password)
    password_hash = hash_password(password)
    record = {"username": username, "password_hash": password_hash}
    if account is None:
        store.create_user_with_password(username, password_hash, is_admin=True)
        lines.append(f"created the admin account '{username}' with the password from the settings")
        others = sorted(a.id for a in store.list_users() if a.is_admin and a.id != username)
        if others:
            lines.append("these admin accounts were not changed: " + ", ".join(others)
                         + " (keep or remove them in Omnigent under Settings, Members)")
        return Result("created", lines, record=record)

    promote()
    if store.update_password(username, password_hash, revoke_sessions=True) is None:
        raise SyncError("account-disappeared",
                        f"the account '{username}' disappeared while its password was being set. Apply the "
                        "settings again.")
    lines.append(f"set the password of '{username}' from the settings. As after a password change in "
                 "Omnigent, its earlier browser sign-ins, runner login grants and the MCP connection URLs "
                 "linked to it stop working: sign in again, and create new MCP connection URLs if you used any.")
    return Result("set", lines, record=record)


def database_address(database_url: str) -> tuple[str, int] | None:
    """The host and TCP port of the database URL; None when it names no host (a socket path)."""
    try:
        parts = urllib.parse.urlsplit(database_url)
        host, port = parts.hostname, parts.port or 5432
    except ValueError:
        return None
    return (host, port) if host else None


def _reason(error: OSError | None) -> str:
    if isinstance(error, TimeoutError):  # socket.timeout too
        return "timed out"
    if error is not None and error.strerror:
        return error.strerror
    return type(error).__name__ if error is not None else "no address"


def _connect(family: int, kind: int, proto: int, address) -> None:
    with socket.socket(family, kind, proto) as connection:
        connection.settimeout(CONNECT_TIMEOUT)
        connection.connect(address)


def reach(host: str, port: int, *, resolve=socket.getaddrinfo, connect=_connect) -> str | None:
    """None when this process resolves *host* and one of its addresses accepts a TCP connection
    on *port*; otherwise what failed. The text holds the host name and the system's reason only."""
    try:
        addresses = resolve(host, port, type=socket.SOCK_STREAM)
    except OSError as error:  # socket.gaierror is an OSError
        return f"the name {host} does not resolve ({_reason(error)})"
    last = None
    for family, kind, proto, _, address in addresses:
        try:
            connect(family, kind, proto, address)
            return None
        except OSError as error:
            last = error
    if last is None:
        return f"the name {host} does not resolve (no address)"
    return f"{host} port {port} does not accept a connection ({_reason(last)})"


def wait_for_database(host: str, port: int, bound: float, *, attempt=None, clock=None, sleep=None,
                      say: Callable[[str], None] = lambda line: None) -> dict:
    """Try *attempt* (default reach()) until it succeeds or the next try would start after *bound*
    seconds; the tries are 1, 2, 4, 8 and then 10 s apart. Returns {"problem": None or the last
    failure, "first": the first failure, "waited": seconds, "tries": count}."""
    attempt, clock, sleep = attempt or reach, clock or time.monotonic, sleep or time.sleep
    start = clock()
    delay, tries, first = 1.0, 0, None
    while True:
        tries += 1
        problem = attempt(host, port)
        waited = clock() - start
        if problem is None:
            return {"problem": None, "first": first, "waited": waited, "tries": tries}
        first = first or problem
        if waited + delay > bound:
            return {"problem": problem, "first": first, "waited": waited, "tries": tries}
        say(f"waiting for the database: {problem} ({waited:.0f} s of at most {bound:.0f} s)")
        sleep(delay)
        delay = min(delay * 2, 10.0)


def progress(line: str) -> None:
    """A line for the person watching the install: stderr, so stdout stays one JSON object."""
    print("admin-sync: " + line, file=sys.stderr, flush=True)


def read_state(path: Path, notes: list[str]) -> dict | None:
    """The record of the value last applied, or None when there is none (or it is unusable)."""
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        notes.append(f"WARNING: could not read {path}; deciding as if it were missing")
        return None
    usable = (isinstance(state, dict) and set(state) == {"username", "password_hash"}
              and (state == CLEARED or (isinstance(state["username"], str) and isinstance(state["password_hash"], str)
                                        and state["password_hash"].startswith("$argon2"))))
    if not usable:
        notes.append(f"WARNING: {path} is not a record this package wrote; deciding as if it were missing")
        return None
    return state


def write_state(path: Path, state: dict, notes: list[str]) -> None:
    temporary = path.with_name(path.name + ".tmp")
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except OSError:
        notes.append(f"WARNING: could not write {path}; the next run decides without it")


def _omnigent():
    from omnigent.errors import OmnigentError
    from omnigent.server.accounts_bootstrap import resolve_admin_username
    from omnigent.server.accounts_store import SqlAlchemyAccountStore
    from omnigent.server.passwords import InvalidPasswordError, hash_password, verify_password
    return OmnigentError, resolve_admin_username, SqlAlchemyAccountStore, InvalidPasswordError, hash_password, verify_password


def emit(result: dict, code: int) -> int:
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return code


def check() -> int:
    """The functions used here exist with the expected parameters."""
    try:
        _, _, store, _, _, _ = _omnigent()
    except ImportError as error:
        return emit({"ok": False, "code": "omnigent-missing", "error": f"cannot import {error.name}"}, 1)
    for name, params in (("get_user", ["user_id"]), ("list_users", []),
                         ("get_password_hash", ["user_id"]), ("set_admin", ["user_id", "is_admin"]),
                         ("create_user_with_password", ["user_id", "password_hash", "is_admin"]),
                         ("update_password", ["user_id", "password_hash", "revoke_sessions"])):
        signature = inspect.signature(getattr(store, name))
        missing = [p for p in params if p not in signature.parameters]
        if missing:
            return emit({"ok": False, "code": "omnigent-changed",
                         "error": f"SqlAlchemyAccountStore.{name} has no parameter {', '.join(missing)}"}, 1)
    return emit({"ok": True, "lines": ["the bundled Omnigent provides the account functions admin-sync uses"]}, 0)


def main(argv: list[str]) -> int:
    if argv == ["check"]:
        return check()
    if not argv or argv[0] not in ("sync", "status") or any(a != "--typed" for a in argv[1:]) \
            or (argv[0] == "status" and len(argv) > 1):
        return emit({"ok": False, "code": "usage", "error": "usage: admin-sync.py sync [--typed] | status | check"}, 2)
    mode, typed = argv[0], "--typed" in argv[1:]
    try:
        request = json.loads(sys.stdin.read(1024 * 1024))
        configured, password, database = (request[k] for k in ("username", "password", "database_url"))
        if not all(isinstance(v, str) for v in (configured, password, database)):
            raise TypeError
        wait = request.get("wait_db", 0)
        if isinstance(wait, bool) or not isinstance(wait, int) or not 0 <= wait <= MAX_WAIT:
            raise TypeError
    except (ValueError, KeyError, TypeError):
        return emit({"ok": False, "code": "input", "error": "the input is not the expected JSON object"}, 2)
    if not password or not database:
        return emit({"ok": False, "code": "input", "error": "the admin password or the database URL is empty"}, 2)
    try:
        (OmnigentError, resolve_admin_username, SqlAlchemyAccountStore, InvalidPasswordError,
         hash_password, verify_password) = _omnigent()
    except ImportError as error:
        return emit({"ok": False, "code": "omnigent-missing",
                     "error": f"the bundled Omnigent does not provide {error.name or 'its account store'}"}, 1)

    notes: list[str] = []
    # The first-boot bootstrap creates the account under this name: the setting lowercased, or
    # "admin" when it is not a valid Omnigent username. Use the same name here.
    os.environ["OMNIGENT_ACCOUNTS_INIT_ADMIN_USERNAME"] = configured
    username = resolve_admin_username()
    if username != configured.strip().lower():
        notes.append(f"WARNING: '{configured}' is not a valid Omnigent username (lowercase letters, digits, "
                     "'.', '_' and '-', at most 64 characters, optionally followed by @domain), so the account "
                     f"'{username}' is used, as Omnigent does.")

    def password_matches(plaintext: str, password_hash: str) -> bool:
        try:
            verify_password(plaintext, password_hash)
        except InvalidPasswordError:
            return False
        return True

    state_file = Path(os.environ.get("OMNIGENT_ADMIN_SYNC_STATE", STATE_FILE))
    state = read_state(state_file, notes)
    address = database_address(database)
    if wait and address is not None:
        found = wait_for_database(*address, wait, say=progress)
        if found["problem"] is not None:
            return emit({"ok": False, "username": username, "code": "database-unreachable",
                         "error": f"omnigent-server could not reach its database in {found['waited']:.0f} s "
                                  f"({found['tries']} tries, at most {wait} s): {found['problem']}. Nothing was "
                                  "changed.", "lines": notes}, 1)
        if found["tries"] > 1:
            notes.append(f"the database answered after {found['waited']:.0f} s ({found['tries']} tries); "
                         f"before that: {found['first']}")
    try:
        store = SqlAlchemyAccountStore(database)
        if mode == "status":
            return emit({"ok": True, "username": username, **status(store, username, password, state=state,
                                                                      password_matches=password_matches),
                         "recorded": state is not None and state != CLEARED, "lines": notes}, 0)
        result = sync(store, username, password, state=state, typed=typed, hash_password=hash_password,
                      password_matches=password_matches)
    except SyncError as error:
        return emit({"ok": False, "username": username, "code": error.code, "error": str(error), "lines": notes}, 1)
    except OmnigentError as error:
        return emit({"ok": False, "username": username, "code": "omnigent-refused",
                     "error": f"Omnigent refused the change ({error})", "lines": notes}, 1)
    except Exception as error:  # noqa: BLE001 - report the type only: messages may carry data
        return emit({"ok": False, "username": username, "code": "failed",
                     "error": f"could not apply the admin settings ({type(error).__name__})", "lines": notes}, 1)
    if result.record is not None and result.record != state:
        write_state(state_file, result.record, notes)
    # After a sync the account matches the settings, unless it kept a password set in Omnigent.
    after = "omnigent" if result.action == "kept" else "current"
    return emit({"ok": True, "username": username, "action": result.action, "password": after,
                 "lines": notes + result.lines}, 0)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
