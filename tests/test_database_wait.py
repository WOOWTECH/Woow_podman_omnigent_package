"""scripts/admin-sync.py waits for its database before it applies the settings; scripts/admin-sync.sh
asks it to on sync (OMNIGENT_ADMIN_SYNC_DB_WAIT, default 120 s) and never on status.

On a first install, a new process in omnigent-server could not resolve omnigent-postgres for 20 to 50 s
right after the runner container joined the network, while /health answered: admin-sync then failed
with OperationalError. Offline: fake name lookups, connections, clock and account store; a fake podman
for the shell wrapper. tests/test_package.py imports these classes, so the scripts-ci step runs them."""
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("admin_sync_wait", REPO / "scripts/admin-sync.py")
sync_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync_module)

# The password is a <placeholder>: tests/dryrun.local.sh refuses credential-shaped strings.
URL = "postgresql+psycopg://omnigent:<database-password>@omnigent-postgres:5432/omnigent"
DNS_STALL = socket.gaierror(-3, "Temporary failure in name resolution")
ADDRESS = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.10", 5432))]


class Clock:
    """time.monotonic and time.sleep that only count: every try costs *step* seconds."""

    def __init__(self, step=0.0):
        self.now, self.step, self.sleeps = 100.0, step, []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def attempts(*outcomes, clock=None):
    """An attempt function answering *outcomes* in turn (None: reachable), the last one forever."""
    calls = []

    def attempt(host, port):
        calls.append((host, port))
        if clock is not None:
            clock.now += clock.step
        return outcomes[min(len(calls), len(outcomes)) - 1]
    attempt.calls = calls
    return attempt


class DatabaseWait(unittest.TestCase):
    def test_database_address(self):
        address = sync_module.database_address
        self.assertEqual(address(URL), ("omnigent-postgres", 5432))
        self.assertEqual(address("postgresql://u:p@db.example/x"), ("db.example", 5432))
        self.assertEqual(address("postgresql://u:p@db:6543/x"), ("db", 6543))
        self.assertIsNone(address("postgresql:///omnigent?host=/run/postgresql"))
        self.assertIsNone(address("postgresql://u:p@db:99999/x"))

    def test_reach_names_the_failing_step_and_never_the_url(self):
        reach = sync_module.reach

        def stall(*args, **kwargs):
            raise DNS_STALL

        def refuse(*args):
            raise ConnectionRefusedError(111, "Connection refused")

        def hang(*args):
            raise socket.timeout("timed out")

        resolved = lambda *args, **kwargs: list(ADDRESS)
        self.assertEqual(reach("omnigent-postgres", 5432, resolve=stall),
                         "the name omnigent-postgres does not resolve (Temporary failure in name resolution)")
        self.assertEqual(reach("omnigent-postgres", 5432, resolve=resolved, connect=refuse),
                         "omnigent-postgres port 5432 does not accept a connection (Connection refused)")
        self.assertEqual(reach("omnigent-postgres", 5432, resolve=resolved, connect=hang),
                         "omnigent-postgres port 5432 does not accept a connection (timed out)")
        self.assertEqual(reach("omnigent-postgres", 5432, resolve=lambda *a, **k: []),
                         "the name omnigent-postgres does not resolve (no address)")
        connected = []
        self.assertIsNone(reach("omnigent-postgres", 5432, resolve=resolved, connect=lambda *a: connected.append(a)))
        self.assertEqual(connected, [ADDRESS[0][:3] + (ADDRESS[0][4],)])
        # The next address is tried when one refuses.
        two = [ADDRESS[0], (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.11", 5432))]
        tried = []

        def first_refuses(family, kind, proto, address):
            tried.append(address)
            if address[0] == "192.0.2.10":
                raise ConnectionRefusedError(111, "Connection refused")
        self.assertIsNone(reach("omnigent-postgres", 5432, resolve=lambda *a, **k: two, connect=first_refuses))
        self.assertEqual(tried, [("192.0.2.10", 5432), ("192.0.2.11", 5432)])

    def test_reachable_at_once_does_not_wait(self):
        clock, lines = Clock(), []
        attempt = attempts(None)
        found = sync_module.wait_for_database("omnigent-postgres", 5432, 120, attempt=attempt, clock=clock.monotonic,
                                              sleep=clock.sleep, say=lines.append)
        self.assertEqual((found["problem"], found["tries"], found["first"]), (None, 1, None))
        self.assertEqual((clock.sleeps, lines, attempt.calls), ([], [], [("omnigent-postgres", 5432)]))

    def test_a_stall_is_waited_out_with_a_line_per_failed_try(self):
        clock, lines = Clock(step=20.0), []  # a stalled lookup returns after about 20 s
        stalled = "the name omnigent-postgres does not resolve (Temporary failure in name resolution)"
        attempt = attempts(stalled, stalled, None, clock=clock)
        found = sync_module.wait_for_database("omnigent-postgres", 5432, 120, attempt=attempt, clock=clock.monotonic,
                                              sleep=clock.sleep, say=lines.append)
        self.assertEqual((found["problem"], found["tries"], found["first"]), (None, 3, stalled))
        self.assertEqual(clock.sleeps, [1.0, 2.0])
        self.assertEqual(round(found["waited"]), 63)
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0], "waiting for the database: " + stalled + " (20 s of at most 120 s)")

    def test_the_wait_is_bounded_and_backs_off(self):
        clock, lines = Clock(), []
        refused = "omnigent-postgres port 5432 does not accept a connection (Connection refused)"
        found = sync_module.wait_for_database("omnigent-postgres", 5432, 60, attempt=attempts(refused),
                                              clock=clock.monotonic, sleep=clock.sleep, say=lines.append)
        self.assertEqual(found["problem"], refused)
        self.assertEqual(clock.sleeps, [1.0, 2.0, 4.0, 8.0, 10.0, 10.0, 10.0, 10.0])
        self.assertLessEqual(found["waited"], 60)
        self.assertEqual(found["tries"], 9)
        self.assertEqual(len(lines), 8)


class FakeOmnigentError(Exception):
    pass


class FakeInvalidPassword(Exception):
    pass


class Account:
    def __init__(self, user_id, is_admin):
        self.id, self.is_admin = user_id, is_admin


class Store:
    """The account store methods sync uses; every write is recorded."""

    def __init__(self, users):
        self.users, self.writes = users, []

    def get_user(self, user_id):
        row = self.users.get(user_id)
        return None if row is None else Account(user_id, row[1])

    def list_users(self):
        return [Account(k, v[1]) for k, v in self.users.items()]

    def get_password_hash(self, user_id):
        row = self.users.get(user_id)
        return None if row is None else row[0]

    def set_admin(self, user_id, is_admin):
        self.writes.append(("set_admin", user_id))
        self.users[user_id][1] = is_admin

    def create_user_with_password(self, user_id, password_hash, is_admin):
        self.writes.append(("create", user_id))
        self.users[user_id] = [password_hash, is_admin]

    def update_password(self, user_id, password_hash, revoke_sessions):
        self.writes.append(("update_password", user_id))
        self.users[user_id][0] = password_hash
        return True


def fake_hash(password):
    return "$argon2id$fake$" + password


class AdminSyncWaitMain(unittest.TestCase):
    """main(): the wait runs before the account store is opened, and only when asked for."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name) / "admin-sync.json"
        self.store = Store({})
        self.opened = []

        def verify(password, password_hash):
            if password_hash != fake_hash(password):
                raise FakeInvalidPassword

        def open_store(url):
            self.opened.append(url)
            return self.store

        fakes = (FakeOmnigentError, lambda: os.environ["OMNIGENT_ACCOUNTS_INIT_ADMIN_USERNAME"].strip().lower(),
                 open_store, FakeInvalidPassword, fake_hash, verify)
        for patcher in (mock.patch.object(sync_module, "_omnigent", return_value=fakes),
                        mock.patch.dict(os.environ, {"OMNIGENT_ADMIN_SYNC_STATE": str(self.state)})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.clock = Clock(step=20.0)
        patcher = mock.patch.object(sync_module, "time", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_main(self, argv, request, outcomes):
        attempt = attempts(*outcomes, clock=self.clock)
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(sync_module, "reach", attempt), \
                mock.patch.object(sys, "stdin", io.StringIO(json.dumps(request))), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = sync_module.main(argv)
        lines = stdout.getvalue().splitlines()
        self.assertEqual(len(lines), 1, lines)
        return code, json.loads(lines[0]), stderr.getvalue(), attempt.calls

    def request(self, **extra):
        return {"username": "admin", "password": "secret-one", "database_url": URL, **extra}

    def test_sync_waits_out_a_name_lookup_stall_then_applies(self):
        stalled = "the name omnigent-postgres does not resolve (Temporary failure in name resolution)"
        code, out, stderr, calls = self.run_main(["sync"], self.request(wait_db=120), [stalled, stalled, None])
        self.assertEqual((code, out["ok"], out["action"]), (0, True, "created"))
        self.assertEqual(calls, [("omnigent-postgres", 5432)] * 3)
        self.assertEqual(self.store.writes, [("create", "admin")])
        self.assertEqual(stderr.count("admin-sync: waiting for the database: " + stalled), 2)
        self.assertTrue(any(line.startswith("the database answered after 63 s (3 tries); before that: " + stalled)
                            for line in out["lines"]), out["lines"])
        self.assertNotIn("<database-password>", stderr + json.dumps(out))

    def test_sync_fails_after_the_bound_and_changes_nothing(self):
        stalled = "the name omnigent-postgres does not resolve (Temporary failure in name resolution)"
        code, out, stderr, calls = self.run_main(["sync"], self.request(wait_db=60), [stalled])
        self.assertEqual((code, out["ok"], out["code"]), (1, False, "database-unreachable"))
        self.assertIn("could not reach its database in", out["error"])
        self.assertIn("at most 60 s): " + stalled + ". Nothing was changed.", out["error"])
        self.assertEqual((self.opened, self.store.writes), ([], []))
        self.assertFalse(self.state.exists())
        self.assertGreater(len(calls), 1)
        self.assertNotIn("<database-password>", stderr + json.dumps(out))

    def test_without_wait_db_nothing_waits(self):
        code, out, stderr, calls = self.run_main(["sync"], self.request(), ["unreachable"])
        self.assertEqual((code, out["action"], calls, stderr), (0, "created", [], ""))
        code, out, stderr, calls = self.run_main(["status"], self.request(wait_db=0), ["unreachable"])
        self.assertEqual((code, out["ok"], calls), (0, True, []))

    def test_a_socket_url_does_not_wait(self):
        url = "postgresql+psycopg://omnigent@/omnigent?host=/run/postgresql"
        code, out, stderr, calls = self.run_main(["sync"], self.request(database_url=url, wait_db=120), ["unreachable"])
        self.assertEqual((code, calls), (0, []))

    def test_a_bad_wait_db_is_an_input_error(self):
        for wait in (-1, 901, "120", True, 1.5, None):
            with self.subTest(wait=wait):
                code, out, stderr, calls = self.run_main(["sync"], self.request(wait_db=wait), [None])
                self.assertEqual((code, out["code"], calls), (2, "input", []))


FAKE_PODMAN = r"""#!/bin/bash
# fake podman for scripts/admin-sync.sh: a running server, both secrets, and an exec that keeps its stdin
printf '%s\n' "$*" >>"$FAKE_STATE/calls"
case "$1 $2" in
  "inspect --format") echo true ;;
  "secret exists") exit 0 ;;
  "secret inspect")
    case "${*: -1}" in
      omnigent-database-url) echo 'postgresql+psycopg://omnigent:pw@omnigent-postgres:5432/omnigent' ;;
      *) echo 'admin-password-1' ;;
    esac ;;
  "exec -i") cat >"$FAKE_STATE/stdin"; printf '%s\n' '{"ok": true, "lines": []}' ;;
  *) exit 1 ;;
esac
"""


class AdminSyncShellWait(unittest.TestCase):
    """scripts/admin-sync.sh passes the bound in the request on stdin: 120 s on sync unless
    OMNIGENT_ADMIN_SYNC_DB_WAIT says otherwise, 0 on status; a bad value stops before podman exec."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.home, self.bin, self.fake = root / "home", root / "bin", root / "state"
        for d in (self.home / ".config/omnigent", self.bin, self.fake):
            d.mkdir(parents=True)
        (self.home / ".config/omnigent/omnigent.env").write_text("OMNIGENT_ADMIN_USERNAME=admin\n")
        podman = self.bin / "podman"
        podman.write_text(FAKE_PODMAN)
        podman.chmod(0o755)

    def run_sync(self, *args, wait=None):
        env = {"HOME": str(self.home), "PATH": f"{self.bin}:/usr/bin:/bin", "FAKE_STATE": str(self.fake)}
        if wait is not None:
            env["OMNIGENT_ADMIN_SYNC_DB_WAIT"] = wait
        (self.fake / "stdin").unlink(missing_ok=True)
        result = subprocess.run(["bash", str(REPO / "scripts/admin-sync.sh"), *args], env=env,
                                capture_output=True, text=True, timeout=60)
        stdin = self.fake / "stdin"
        return result, json.loads(stdin.read_text()) if stdin.exists() else None

    def test_sync_asks_for_120_seconds_by_default(self):
        result, request = self.run_sync("sync")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((request["wait_db"], request["username"]), (120, "admin"))
        self.assertEqual(set(request), {"username", "database_url", "password", "wait_db"})

    def test_the_bound_can_be_changed_or_switched_off(self):
        for wait, expected in (("30", 30), ("0", 0), ("900", 900), ("045", 45)):
            with self.subTest(wait=wait):
                result, request = self.run_sync("sync", "--typed", wait=wait)
                self.assertEqual((result.returncode, request["wait_db"]), (0, expected), result.stderr)

    def test_status_never_waits(self):
        result, request = self.run_sync("status", wait="300")
        self.assertEqual((result.returncode, request["wait_db"]), (0, 0), result.stderr)

    def test_a_bad_bound_stops_before_podman_exec(self):
        for wait in ("abc", "901", "-1", "1000", ""):
            with self.subTest(wait=wait):
                result, request = self.run_sync("sync", wait=wait)
                if wait == "":
                    # An empty value is the default, as with any unset variable.
                    self.assertEqual((result.returncode, request["wait_db"]), (0, 120), result.stderr)
                    continue
                self.assertEqual((result.returncode, request), (2, None))
                self.assertIn("OMNIGENT_ADMIN_SYNC_DB_WAIT", result.stderr)


if __name__ == "__main__":
    unittest.main()
