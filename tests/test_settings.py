"""scripts/admin-sync.py (the later change wins) and scripts/settings.py (the settings page
contract). Offline: a fake account store, and fake podman / systemctl / systemd-run / install.sh.
tests/test_package.py imports these classes, so the scripts-ci step runs them too."""
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

REPO = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sync_module = load("admin_sync", REPO / "scripts/admin-sync.py")
settings_module = load("package_settings", REPO / "scripts/settings.py")


def fake_hash(password):
    return "$argon2id$fake$" + password


def fake_matches(password, password_hash):
    return password_hash == fake_hash(password)


class Account:
    def __init__(self, user_id, is_admin):
        self.id, self.is_admin = user_id, is_admin


class FakeStore:
    """The SqlAlchemyAccountStore methods admin-sync uses; records every write."""

    def __init__(self, users=None):
        self.users = dict(users or {})  # id -> [password_hash, is_admin, generation]
        self.writes = []

    def get_user(self, user_id):
        row = self.users.get(user_id)
        return None if row is None else Account(user_id, row[1])

    def list_users(self):
        return [Account(k, v[1]) for k, v in self.users.items()]

    def get_password_hash(self, user_id):
        row = self.users.get(user_id)
        return None if row is None else row[0]

    def set_admin(self, user_id, is_admin):
        self.writes.append(("set_admin", user_id, is_admin))
        self.users[user_id][1] = is_admin

    def create_user_with_password(self, user_id, password_hash, *, is_admin=False):
        self.writes.append(("create", user_id, is_admin))
        self.users[user_id] = [password_hash, is_admin, 1]

    def update_password(self, user_id, password_hash, *, revoke_sessions=False):
        self.writes.append(("update_password", user_id, revoke_sessions))
        if user_id not in self.users:
            return None
        self.users[user_id][0] = password_hash
        if revoke_sessions:
            self.users[user_id][2] += 1
        return "generation"


def record(username, password):
    return {"username": username, "password_hash": fake_hash(password)}


class AdminSyncDecisions(unittest.TestCase):
    """The decision table of the module docstring, case by case."""

    def sync(self, store, password, state, typed=False, username="admin"):
        return sync_module.sync(store, username, password, state=state, typed=typed,
                                hash_password=fake_hash, password_matches=fake_matches)

    def test_missing_account_is_created_as_admin_and_recorded(self):
        store = FakeStore({"old": [fake_hash("x" * 10), True, 1]})
        result = self.sync(store, "secret-one", None)
        self.assertEqual(result.action, "created")
        self.assertEqual(store.users["admin"][:2], [fake_hash("secret-one"), True])
        self.assertEqual(result.record, record("admin", "secret-one"))
        self.assertIn("old", " ".join(result.lines))  # other admins are named, not changed

    def test_matching_password_changes_nothing_but_records_and_promotes(self):
        store = FakeStore({"admin": [fake_hash("secret-one"), True, 1]})
        result = self.sync(store, "secret-one", None, typed=True)
        self.assertEqual((result.action, store.writes), ("none", []))
        self.assertEqual(result.record, {"username": "admin", "password_hash": fake_hash("secret-one")})
        store.users["admin"][1] = False
        result = self.sync(store, "secret-one", record("admin", "secret-one"))
        self.assertEqual(result.action, "promoted")
        self.assertEqual(store.writes, [("set_admin", "admin", True)])

    def test_password_changed_in_omnigent_after_the_secret_was_applied_is_kept(self):
        store = FakeStore({"admin": [fake_hash("changed-in-ui"), True, 1]})
        result = self.sync(store, "secret-one", record("admin", "secret-one"))
        self.assertEqual(result.action, "kept")
        self.assertIsNone(result.record)
        self.assertEqual(store.writes, [])
        self.assertEqual(store.users["admin"][2], 1)  # nobody signed out

    def test_without_a_record_a_different_password_is_kept_and_the_secret_recorded(self):
        store = FakeStore({"admin": [fake_hash("changed-in-ui"), True, 1]})
        result = self.sync(store, "secret-one", None)
        self.assertEqual(result.action, "kept")
        self.assertEqual(result.record, record("admin", "secret-one"))
        self.assertEqual(store.writes, [])
        again = self.sync(store, "secret-one", result.record)  # the next run keeps it too
        self.assertEqual(again.action, "kept")

    def test_a_secret_changed_since_it_was_applied_is_set_and_revokes(self):
        store = FakeStore({"admin": [fake_hash("changed-in-ui"), True, 1]})
        result = self.sync(store, "secret-two", record("admin", "secret-one"))
        self.assertEqual(result.action, "set")
        self.assertEqual(store.writes, [("update_password", "admin", True)])
        self.assertEqual(store.users["admin"][:3], [fake_hash("secret-two"), True, 2])
        self.assertEqual(result.record, record("admin", "secret-two"))

    def test_a_typed_password_is_applied_even_if_it_was_used_before(self):
        store = FakeStore({"admin": [fake_hash("changed-in-ui"), True, 1]})
        result = self.sync(store, "secret-one", record("admin", "secret-one"), typed=True)
        self.assertEqual(result.action, "set")
        self.assertEqual(store.users["admin"][0], fake_hash("secret-one"))

    def test_a_record_of_another_account_does_not_count(self):
        store = FakeStore({"admin": [fake_hash("changed-in-ui"), False, 1]})
        result = self.sync(store, "secret-one", record("previous", "secret-one"))
        self.assertEqual(result.action, "set")
        self.assertEqual(store.writes, [("set_admin", "admin", True), ("update_password", "admin", True)])

    def test_add_on_cleared_record_counts_as_not_applied(self):
        store = FakeStore({"admin": [fake_hash("changed-in-ui"), True, 1]})
        self.assertEqual(self.sync(store, "secret-one", dict(sync_module.CLEARED)).action, "set")

    def test_too_short_or_too_long_refuses_before_writing(self):
        for password, code in (("short", "password-too-short"), ("x" * 1025, "password-too-long")):
            for users in ({}, {"admin": [fake_hash("changed-in-ui"), True, 1]}):
                with self.subTest(password=len(password), exists=bool(users)):
                    store = FakeStore(users)
                    with self.assertRaises(sync_module.SyncError) as caught:
                        self.sync(store, password, record("admin", "older-secret"), typed=True)
                    self.assertEqual(caught.exception.code, code)
                    self.assertEqual(store.writes, [])

    def test_a_short_password_that_already_works_is_kept(self):
        store = FakeStore({"admin": [fake_hash("short"), True, 1]})
        self.assertEqual(self.sync(store, "short", None, typed=True).action, "none")

    def test_status_names_every_state_and_writes_nothing(self):
        cases = (({}, None, "missing"),
                 ({"admin": [fake_hash("secret-one"), True, 1]}, None, "current"),
                 ({"admin": [fake_hash("changed-in-ui"), True, 1]}, record("admin", "secret-one"), "omnigent"),
                 ({"admin": [fake_hash("changed-in-ui"), True, 1]}, None, "omnigent"),
                 ({"admin": [fake_hash("changed-in-ui"), True, 1]}, record("admin", "secret-zero"), "pending"))
        for users, state, expected in cases:
            with self.subTest(expected=expected, state=state):
                store = FakeStore(users)
                got = sync_module.status(store, "admin", "secret-one", state=state, password_matches=fake_matches)
                self.assertEqual(got["password"], expected)
                self.assertEqual(store.writes, [])


class FakeOmnigentError(Exception):
    pass


class FakeInvalidPassword(Exception):
    pass


class AdminSyncMain(unittest.TestCase):
    """main(): stdin JSON in, one JSON object out, the record file."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name) / "admin-sync.json"
        self.store = FakeStore({"admin": [fake_hash("changed-in-ui"), True, 1]})

        def verify(password, password_hash):
            if not fake_matches(password, password_hash):
                raise FakeInvalidPassword

        def resolve():
            name = os.environ["OMNIGENT_ACCOUNTS_INIT_ADMIN_USERNAME"].strip().lower()
            return name if name.isalnum() else "admin"

        fakes = (FakeOmnigentError, resolve, lambda url: self.store, FakeInvalidPassword, fake_hash, verify)
        patcher = mock.patch.object(sync_module, "_omnigent", return_value=fakes)
        patcher.start()
        self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, {"OMNIGENT_ADMIN_SYNC_STATE": str(self.state)})
        env.start()
        self.addCleanup(env.stop)

    def run_main(self, argv, request):
        stdout = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(request if isinstance(request, str) else json.dumps(request))), \
                redirect_stdout(stdout):
            code = sync_module.main(argv)
        lines = stdout.getvalue().splitlines()
        self.assertEqual(len(lines), 1, lines)
        return code, json.loads(lines[0])

    def request(self, password="secret-one", username="Admin"):
        return {"username": username, "password": password, "database_url": "postgresql://example/omnigent"}

    def test_first_run_after_the_update_keeps_and_records_then_typed_applies(self):
        code, out = self.run_main(["sync"], self.request())
        self.assertEqual((code, out["action"], out["password"], out["username"]), (0, "kept", "omnigent", "admin"))
        self.assertEqual(json.loads(self.state.read_text()), record("admin", "secret-one"))
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o600)
        code, out = self.run_main(["status"], self.request())
        self.assertEqual((code, out["password"], out["recorded"]), (0, "omnigent", True))
        code, out = self.run_main(["sync", "--typed"], self.request())
        self.assertEqual((code, out["action"], out["password"]), (0, "set", "current"))
        self.assertEqual(self.store.users["admin"][0], fake_hash("secret-one"))
        self.assertNotIn("secret-one", json.dumps(out))

    def test_refusal_is_reported_and_nothing_is_written(self):
        code, out = self.run_main(["sync", "--typed"], self.request(password="short"))
        self.assertEqual((code, out["ok"], out["code"]), (1, False, "password-too-short"))
        self.assertFalse(self.state.exists())
        self.assertEqual(self.store.writes, [])

    def test_unexpected_store_errors_report_the_type_only(self):
        self.store.get_user = mock.Mock(side_effect=RuntimeError("postgresql://user:pw@host/db"))
        code, out = self.run_main(["sync"], self.request())
        self.assertEqual((code, out["code"]), (1, "failed"))
        self.assertNotIn("pw@host", json.dumps(out))

    def test_usage_and_input_errors(self):
        for argv in ([], ["sync", "--force"], ["status", "--typed"], ["apply"]):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_main(argv, self.request())[0], 2)
        for request in ("not json", {"username": "admin"}, {**self.request(), "password": 5},
                        self.request(password="")):
            with self.subTest(request=str(request)[:30]):
                self.assertEqual(self.run_main(["sync"], request)[0], 2)

    def test_an_unusable_record_is_ignored_with_a_warning(self):
        self.state.write_text('{"username": "admin", "password_hash": "plain"}')
        code, out = self.run_main(["sync"], self.request())
        self.assertEqual((code, out["action"]), (0, "kept"))
        self.assertTrue(any("not a record" in line for line in out["lines"]))


FAKE_BIN = r"""#!/bin/bash
# fake {name}: records argv (and stdin for `secret create`) in $FAKE_STATE
printf '%s\n' "{name} $*" >>"$FAKE_STATE/calls"
case "{name} $1 $2" in
  "systemctl --user show")
    [[ "${{FAKE_ACTIVE_RC:-0}}" == 0 ]] || exit "$FAKE_ACTIVE_RC"
    if [[ -n "${{FAKE_SHOW_OUTPUT+x}}" ]]; then printf '%b' "$FAKE_SHOW_OUTPUT"; exit 0; fi
    if [[ -e $FAKE_STATE/unit-active ]]; then printf 'LoadState=loaded\nActiveState=active\n';
    else printf 'LoadState=%s\nActiveState=%s\n' "${{FAKE_LOAD_STATE:-not-found}}" "${{FAKE_UNIT_STATE:-inactive}}"; fi ;;
  "podman secret create") cat >"$FAKE_STATE/secret-stdin"; exit "${{FAKE_SECRET_RC:-0}}" ;;
  "podman secret inspect") printf '%s\n' "${{FAKE_SECRET:-current-secret}}"; exit 0 ;;
  "systemd-run --user"*) exit "${{FAKE_RUN_RC:-0}}" ;;
esac
exit 0
"""

ENV = """OMNIGENT_BIND=127.0.0.1
OMNIGENT_PORT=8000
OMNIGENT_ACCOUNTS_BASE_URL=
OMNIGENT_MCP_PUBLIC_BASE_URL=
OMNIGENT_ADMIN_USERNAME=admin
OMNIGENT_RUNNER_USERNAME=operator
OMNIGENT_PI_STATE=private
"""


class SettingsContract(unittest.TestCase):
    """scripts/settings.py as the Cockpit page runs it, against fake host commands."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.repo = root / "repo"
        (self.repo / "scripts").mkdir(parents=True)
        shutil.copy2(REPO / "scripts/settings.py", self.repo / "scripts/settings.py")
        shutil.copy2(REPO / "VERSION", self.repo / "VERSION")
        self.home = root / "home"
        self.env_file = self.home / ".config/omnigent/omnigent.env"
        self.env_file.parent.mkdir(parents=True)
        self.env_file.write_text(ENV)
        self.fake = root / "fake"
        (self.fake / "bin").mkdir(parents=True)
        for name in ("podman", "systemctl", "systemd-run"):
            path = self.fake / "bin" / name
            path.write_text(FAKE_BIN.format(name=name))
            path.chmod(0o755)
        self.status_json('{"ok": true, "username": "admin", "exists": true, "is_admin": true, "password": "current"}')
        self.env = {"HOME": str(self.home), "PATH": f"{self.fake / 'bin'}:/usr/bin:/bin", "LANG": "C.UTF-8",
                    "FAKE_STATE": str(self.fake)}
        self.state_dir = self.home / ".local/state/omnigent"

    def status_json(self, text):
        stub = self.repo / "scripts/admin-sync.sh"
        stub.write_text("#!/bin/bash\nprintf '%s\\n' " + json.dumps(text) + "\n")
        stub.chmod(0o755)

    def settings(self, command, request=None, **env):
        result = subprocess.run([sys.executable, "-I", str(self.repo / "scripts/settings.py"), command],
                                input=None if request is None else json.dumps(request), capture_output=True,
                                text=True, env={**self.env, **env}, timeout=60)
        return result.returncode, json.loads(result.stdout.strip().splitlines()[-1])

    def calls(self):
        path = self.fake / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def test_get_reports_settings_info_admin_state_and_default_features(self):
        code, out = self.settings("get")
        self.assertEqual(code, 0)
        self.assertEqual(out["package_version"], (REPO / "VERSION").read_text().strip())
        self.assertEqual(out["bound_actions"], 1)
        self.assertEqual(out["settings"], {"admin_username": "admin", "base_url": "", "mcp_public_base_url": "",
                                           "features": "usage_page,harness_install"})
        self.assertEqual(out["info"], {"operator_username": "operator", "bind": "127.0.0.1", "port": "8000",
                                       "pi_state": "private"})
        self.assertEqual(out["admin"]["password"], "current")
        self.assertEqual(out["apply"]["state"], "idle")
        self.assertNotIn("current-secret", json.dumps(out))

    def test_apply_checks_every_field_before_touching_anything(self):
        bad = ({"admin_username": ""}, {"admin_username": "Bad Name"}, {"admin_username": "operator"},
               {"admin_username": "local"}, {"admin_password": "short"}, {"admin_password": "line\nbreak1"},
               {"admin_password": "x" * 1025}, {"base_url": "ftp://example.com"},
               {"base_url": "https://user:pw@example.com"}, {"base_url": "https://example.com/a b"},
               {"base_url": "https://example.com/%2F"}, {"base_url": "https://example.com/?q=1"},
               {"mcp_public_base_url": "http://agents.example.com"},
               {"mcp_public_base_url": "https://agents.example.com/omnigent/mcp"},
               {"features": "usage page"}, {"features": "usage-page"}, {"features": "1usage"}, {"features": "-"},
               {"features": "usage_page;x"}, {"features": "\uff55sage_page"}, {"features": "a" * 65},
               {"features": ",".join(f"f{i}" for i in range(33))}, {"features": "a," * 600},
               {"unknown": "x"}, {"features": 3})
        for request in bad:
            with self.subTest(request=request):
                code, out = self.settings("apply", request)
                self.assertEqual((code, out["ok"]), (1, False))
                self.assertTrue(out["error"])
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.state_dir.exists())

    def test_features_follow_the_paas_rule(self):
        # As the PaaS service settings (feature_list): upper case ASCII is lowered, full-width commas separate, repeats
        # are dropped; names of at most 64 characters, at most 32 names. session_orchestration stays settable here:
        # only the PaaS chart sets it itself.
        cases = {"Usage_Page\uff0c-Automations, usage_page,": "usage_page,-automations",
                 "a" * 64 + ",-session_orchestration": "a" * 64 + ",-session_orchestration",
                 ",".join(f"f{i}" for i in range(32)) + ",f0": ",".join(f"f{i}" for i in range(32)),
                 "usage_page\uff0ccanvas": "usage_page,canvas",
                 # Repeats across both separators count once toward the 32 names.
                 "\uff0c".join(f"f{i}" for i in range(32)) + ",F0\uff0c f31 ": ",".join(f"f{i}" for i in range(32)),
                 "\uff0c, \uff0c": "", "": ""}
        for value, stored in cases.items():
            with self.subTest(value=value):
                self.assertEqual(settings_module.check_features(value), stored)
        for value, code in (("a" * 65, "features-invalid"), ("-a" + "b" * 63 + "c", "features-invalid"),
                            (",".join(f"f{i}" for i in range(33)), "features-too-many"),
                            ("\uff0c".join(f"f{i}" for i in range(33)), "features-too-many"),
                            ("a\uff0c" * 513, "features-invalid"), ("usage_page\u3001canvas", "features-invalid"),
                            ("\u212aelvin", "features-invalid"), ("usage_page,", None)):
            with self.subTest(value=value):
                if code is None:
                    settings_module.check_features(value)
                    continue
                with self.assertRaises(settings_module.Refusal) as refused:
                    settings_module.check_features(value)
                self.assertEqual((refused.exception.code, refused.exception.field), (code, "features"))
        code, out = self.settings("apply", {"features": "USAGE_PAGE, Harness_Install"})
        self.assertEqual((code, out["code"]), (1, "no-change"))  # the same as stored
        code, out = self.settings("apply", {"features": "\t\uff0cUsage_Page\uff0c\uff0charness_install\t\uff0c usage_page,"})
        self.assertEqual((code, out["code"]), (1, "no-change"))  # full-width commas, repeats, blanks
        code, out = self.settings("apply", {"features": "Usage_Page\uff0c-Automations"})
        self.assertEqual(code, 0, out)
        request = json.loads((self.state_dir / "settings-request.json").read_text())
        self.assertEqual(request["set"], {"OMNIGENT_FEATURES": "usage_page,-automations"})

    def test_the_installer_takes_what_the_page_stores(self):
        install = (REPO / "scripts/install.sh").read_text()
        check = re.search(r"ql_assert_match OMNIGENT_FEATURES \"[^\n]*\" '([^']*)'", install).group(1)
        for value in ("usage_page,harness_install", "a" * 64 + ",-b", ",".join(f"f{i}" for i in range(32)), ""):
            self.assertTrue(re.fullmatch(check, value), value)
        for value in ("a" * 65, "Usage_Page", "a,,b", "usage_page,"):
            self.assertFalse(re.fullmatch(check, value), value)

    def test_apply_without_changes_is_refused(self):
        code, out = self.settings("apply", {"admin_username": "ADMIN", "features": "usage_page, harness_install",
                                            "admin_password": ""})
        self.assertEqual((code, out["code"]), (1, "no-change"))
        self.assertFalse(any(c.startswith("systemd-run") for c in self.calls()))
        self.assertFalse((self.state_dir / "settings-request.json").exists())
        self.assertFalse((self.state_dir / "settings-apply.json").exists())

    def test_values_already_stored_are_no_change_never_a_replay_or_admin_sync(self):
        """Settings named with the values they have (another spelling, from the CLI or an older Cockpit) say
        no-change whatever the last run or the admin account is; only {} asks for the bound actions."""
        self.settings("apply", {"admin_password": "New-Password-123", "features": "usage_page"})
        status = self.state_dir / "settings-apply.json"
        first = json.loads(status.read_text())
        same = ({"features": "Usage_Page\uff0c HARNESS_INSTALL,usage_page"}, {"admin_username": " Admin "}, {"admin_password": ""},
                {"base_url": "  ", "mcp_public_base_url": ""})
        for previous in ({"state": "failed"}, {"state": "interrupted"}, {"state": "succeeded"}):
            for admin in ("pending", "missing", "current"):
                for request in same:
                    with self.subTest(previous=previous, admin=admin, request=request):
                        status.write_text(json.dumps({**first, **previous}))
                        self.status_json(json.dumps({"ok": True, "username": "admin", "password": admin}))
                        before_status, before = status.read_text(), list(self.calls())
                        code, out = self.settings("apply", request)
                        self.assertEqual((code, out["code"]), (1, "no-change"))
                        self.assertEqual(status.read_text(), before_status)
                        self.assertEqual(self.calls(), before)
        code, out = self.settings("apply", {})
        self.assertEqual((code, out["code"]), (1, "bound-action-required"))

    def test_apply_stores_the_password_through_stdin_and_starts_the_background_unit(self):
        password = "New-Password-123"
        code, out = self.settings("apply", {"admin_password": password, "base_url": "https://omni.example.com",
                                            "mcp_public_base_url": "https://agents.example.com/omnigent",
                                            "features": "usage_page,-automations", "admin_username": "Owner"})
        self.assertEqual((code, out["started"]), (0, True), out)
        self.assertEqual(out["changes"], ["admin_username", "base_url", "mcp_public_base_url", "features",
                                          "admin_password"])
        self.assertEqual((self.fake / "secret-stdin").read_text(), password)
        calls = self.calls()
        self.assertIn("podman secret create --replace --label io.woowtech.app=omnigent omnigent-admin-password -",
                      calls)
        run = [c for c in calls if c.startswith("systemd-run")]
        self.assertEqual(len(run), 1)
        self.assertIn("--unit=omnigent-settings-apply.service", run[0])
        self.assertTrue(run[0].endswith("scripts/settings.py run"))
        request = json.loads((self.state_dir / "settings-request.json").read_text())
        self.assertEqual(request["set"], {"OMNIGENT_ADMIN_USERNAME": "owner",
                                          "OMNIGENT_ACCOUNTS_BASE_URL": "https://omni.example.com",
                                          "OMNIGENT_MCP_PUBLIC_BASE_URL": "https://agents.example.com/omnigent",
                                          "OMNIGENT_FEATURES": "usage_page,-automations"})
        self.assertTrue(request["typed"])
        for path in self.state_dir.iterdir():
            self.assertNotIn(password, path.read_text(), path)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path)
        self.assertTrue(all(password not in c for c in calls))

    def test_apply_while_an_apply_runs_is_refused_before_the_secret_changes(self):
        (self.fake / "unit-active").touch()
        code, out = self.settings("apply", {"admin_password": "New-Password-123"})
        self.assertEqual((code, out["code"]), (1, "busy"))
        self.assertFalse((self.fake / "secret-stdin").exists())

    def test_failed_secret_or_start_is_reported(self):
        code, out = self.settings("apply", {"admin_password": "New-Password-123"}, FAKE_SECRET_RC="1")
        self.assertEqual((code, out["code"]), (1, "secret-failed"))
        self.assertFalse(any(c.startswith("systemd-run") for c in self.calls()))
        code, out = self.settings("apply", {"base_url": "https://omni.example.com"}, FAKE_RUN_RC="1")
        self.assertEqual((code, out["code"]), (1, "start-failed"))
        self.assertEqual(json.loads((self.state_dir / "settings-apply.json").read_text())["state"], "failed")

    def write_install(self, body):
        script = self.repo / "scripts/install.sh"
        script.write_text("#!/bin/bash\n" + body)
        script.chmod(0o755)

    def test_run_passes_the_changes_to_install_and_records_the_result(self):
        self.settings("apply", {"admin_password": "New-Password-123", "base_url": "https://omni.example.com"})
        self.write_install('printf "%s\\n" "$*" >"$FAKE_STATE/install-args"\n'
                           'printf "%s\\n" "$OMNIGENT_ADMIN_SYNC_TYPED" >"$FAKE_STATE/install-typed"\n'
                           'mkdir -p "$HOME/.local/state/omnigent"\n'
                           'printf \'{"ok":true,"action":"set","password":"current","lines":["x"]}\\n\' '
                           '>"$HOME/.local/state/omnigent/admin-sync-last.json"\n'
                           'echo "install ok"\n')
        code, _ = subprocess.run([sys.executable, "-I", str(self.repo / "scripts/settings.py"), "run"],
                                 env=self.env, capture_output=True, text=True, timeout=60).returncode, None
        self.assertEqual(code, 0)
        self.assertEqual((self.fake / "install-args").read_text().strip(),
                         "--set OMNIGENT_ACCOUNTS_BASE_URL=https://omni.example.com")
        self.assertEqual((self.fake / "install-typed").read_text().strip(), "1")
        status = json.loads((self.state_dir / "settings-apply.json").read_text())
        self.assertEqual((status["state"], status["admin"]["action"]), ("succeeded", "set"))
        self.assertFalse((self.state_dir / "settings-request.json").exists())
        self.assertIn("install ok", (self.state_dir / "settings-apply.log").read_text())

    def test_failed_run_keeps_the_log_tail_and_ignores_an_old_admin_result(self):
        self.state_dir.mkdir(parents=True)
        old = self.state_dir / "admin-sync-last.json"
        old.write_text('{"ok": true, "action": "none"}')
        os.utime(old, (1, 1))
        self.settings("apply", {"features": "usage_page"})
        self.write_install('echo "install.sh: ERROR: port 8000 is already in use" >&2\nexit 1\n')
        subprocess.run([sys.executable, "-I", str(self.repo / "scripts/settings.py"), "run"], env=self.env,
                       capture_output=True, text=True, timeout=60)
        status = json.loads((self.state_dir / "settings-apply.json").read_text())
        self.assertEqual((status["state"], status["code"]), ("failed", "install-failed"))
        self.assertNotIn("admin", status)
        self.assertTrue(any("port 8000" in line for line in status["log_tail"]))

    def test_get_reports_an_apply_whose_unit_is_gone_as_interrupted(self):
        self.settings("apply", {"features": "usage_page"})
        code, out = self.settings("get")
        self.assertEqual(out["apply"]["state"], "interrupted")
        (self.fake / "unit-active").touch()
        code, out = self.settings("get")
        self.assertEqual(out["apply"]["state"], "queued")

    def test_an_apply_that_finishes_between_the_two_reads_is_not_reported_as_interrupted(self):
        self.settings("apply", {"features": "usage_page"})
        status = self.state_dir / "settings-apply.json"
        finished = json.dumps({**json.loads(status.read_text()), "state": "succeeded"})
        # systemctl reports an inactive unit just after the run wrote its result
        (self.fake / "bin/systemctl").write_text(
            f"#!/bin/bash\nprintf '%s' '{finished}' >'{status}'\nprintf 'LoadState=loaded\\nActiveState=inactive\\n'\n")
        code, out = self.settings("get")
        self.assertEqual(out["apply"]["state"], "succeeded")

    def test_empty_input_never_replays_a_previous_apply(self):
        self.settings("apply", {"admin_password": "New-Password-123", "features": "usage_page"})
        status = self.state_dir / "settings-apply.json"
        first = json.loads(status.read_text())
        for previous in ({"state": "failed"}, {"state": "interrupted"},
                         {"state": "running"}, {"state": "succeeded"}):
            with self.subTest(previous=previous):
                status.write_text(json.dumps({**first, **previous}))
                before_status = status.read_text()
                before = list(self.calls())
                code, out = self.settings("apply", {})
                self.assertEqual((code, out["code"]), (1, "bound-action-required"))
                self.assertEqual(status.read_text(), before_status)
                self.assertEqual(self.calls(), before)

    def test_empty_input_never_applies_saved_admin_settings(self):
        status = self.state_dir / "settings-apply.json"
        for state in ("pending", "missing", "current", "omnigent"):
            with self.subTest(state=state):
                status.unlink(missing_ok=True)
                self.status_json(json.dumps({"ok": True, "username": "admin", "password": state}))
                code, out = self.settings("apply", {})
                self.assertEqual((code, out["code"]), (1, "bound-action-required"))
                self.assertFalse(any(c.startswith("systemd-run") for c in self.calls()))
        self.assertFalse((self.fake / "secret-stdin").exists())

    def test_bound_retry_checks_run_id_and_state_under_lock(self):
        self.settings("apply", {"features": "usage_page"})
        status = self.state_dir / "settings-apply.json"
        previous = json.loads(status.read_text())
        previous["state"] = "failed"
        status.write_text(json.dumps(previous))
        before = list(self.calls())
        code, result = self.settings("action", {"operation": "retry", "id": "stale-123"})
        self.assertEqual((code, result["code"]), (1, "stale-run"))
        self.assertEqual(len([c for c in self.calls() if c.startswith("systemd-run")]),
                         len([c for c in before if c.startswith("systemd-run")]))
        code, result = self.settings("action", {"operation": "retry", "id": previous["id"]})
        self.assertEqual((code, result["started"]), (0, True))
        self.assertNotEqual(result["id"], previous["id"])
        self.assertEqual(json.loads((self.state_dir / "settings-request.json").read_text())["set"], previous["set"])

    def test_bound_admin_action_does_not_replay_a_failed_run(self):
        self.settings("apply", {"features": "usage_page"})
        status = self.state_dir / "settings-apply.json"
        previous = json.loads(status.read_text())
        previous["state"] = "failed"
        status.write_text(json.dumps(previous))
        self.status_json('{"ok": true, "username": "admin", "password": "pending"}')
        request = {"operation": "sync-admin", "id": previous["id"], "state": "failed",
                   "admin": "pending", "username": "admin"}
        code, result = self.settings("action", request)
        self.assertEqual((code, result["started"]), (0, True), result)
        plan = json.loads((self.state_dir / "settings-request.json").read_text())
        self.assertEqual((plan["set"], plan["typed"], plan["changes"]), ({}, False, []))

    def test_bound_admin_action_refuses_stale_or_invalid_snapshots(self):
        self.status_json('{"ok": true, "username": "admin", "password": "pending"}')
        request = {"operation": "sync-admin", "id": None, "state": "idle", "admin": "pending", "username": "admin"}
        self.assertEqual(self.settings("get")[1]["bound_actions"], 1)
        for changed, code in (({"id": "old"}, "stale-run"), ({"state": "failed"}, "input"),
                              ({"admin": "missing"}, "stale-admin"), ({"username": "other"}, "stale-admin")):
            with self.subTest(changed=changed):
                self.assertEqual(self.settings("action", {**request, **changed})[1]["code"], code)
        self.assertFalse(any(c.startswith("systemd-run") for c in self.calls()))
        self.assertEqual(self.settings("action", request)[1]["started"], True)

    def test_systemd_unavailable_never_starts_explicit_action(self):
        code, result = self.settings("action", {"operation": "retry", "id": "old"}, FAKE_ACTIVE_RC="1")
        self.assertEqual((code, result["code"]), (1, "systemd-unavailable"))
        self.assertFalse(any(c.startswith("systemd-run") for c in self.calls()))

    def test_systemd_explicit_unit_states_fail_closed(self):
        request = {"operation": "retry", "id": "old"}
        for load, active, expected in (
            ("not-found", "inactive", "stale-run"),
            ("loaded", "inactive", "stale-run"),
            ("loaded", "failed", "stale-run"),
            ("loaded", "active", "busy"),
            ("loaded", "activating", "busy"),
            ("loaded", "deactivating", "busy"),
            ("loaded", "reloading", "busy"),
            ("masked", "inactive", "systemd-unavailable"),
            ("not-found", "active", "systemd-unavailable"),
            ("loaded", "unknown", "systemd-unavailable"),
        ):
            with self.subTest(load=load, active=active):
                code, result = self.settings("action", request, FAKE_LOAD_STATE=load, FAKE_UNIT_STATE=active)
                self.assertEqual((code, result["code"]), (1, expected))
        for malformed in ("", "LoadState=loaded\n", "LoadState=loaded\nActiveState=inactive\nActiveState=active\n"):
            with self.subTest(malformed=malformed):
                code, result = self.settings("action", request, FAKE_SHOW_OUTPUT=malformed)
                self.assertEqual((code, result["code"]), (1, "systemd-unavailable"))
        self.assertFalse(any(c.startswith("systemd-run") for c in self.calls()))
        self.assertFalse((self.fake / "secret-stdin").exists())

    def test_systemd_failure_or_transition_refuses_before_storing_password(self):
        original = self.env_file.read_text()
        for extra, expected in (({"FAKE_ACTIVE_RC": "1"}, "systemd-unavailable"),
                                ({"FAKE_LOAD_STATE": "loaded", "FAKE_UNIT_STATE": "activating"}, "busy")):
            with self.subTest(expected=expected):
                code, result = self.settings("apply", {"admin_password": "Synthetic-Password-123"}, **extra)
                self.assertEqual((code, result["code"]), (1, expected))
                self.assertEqual(self.env_file.read_text(), original)
                self.assertFalse((self.fake / "secret-stdin").exists())
                self.assertFalse((self.state_dir / "settings-request.json").exists())
                self.assertFalse((self.state_dir / "settings-apply.json").exists())
                self.assertFalse(any(c.startswith("systemd-run") for c in self.calls()))

    def test_systemd_timeout_or_launch_failure_is_refused(self):
        for error in (subprocess.TimeoutExpired("systemctl", 20), FileNotFoundError("systemctl")):
            with self.subTest(error=type(error).__name__), mock.patch.object(settings_module.subprocess, "run", side_effect=error):
                with self.assertRaises(settings_module.Refusal) as caught:
                    settings_module.unit_active()
                self.assertEqual(caught.exception.code, "systemd-unavailable")

    def test_settings_lock_refuses_concurrent_apply_and_action(self):
        import fcntl
        self.state_dir.mkdir(parents=True)
        with (self.state_dir / "settings.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(self.settings("apply", {"features": "usage_page"})[1]["code"], "busy")
            self.assertEqual(self.settings("action", {"operation": "retry", "id": "old"})[1]["code"], "busy")
        self.assertFalse(any(c.startswith("systemd-run") for c in self.calls()))

    def restore(self, *args, **env):
        result = subprocess.run([sys.executable, "-I", str(self.repo / "scripts/settings.py"), "restore", *args],
                                capture_output=True, text=True, env={**self.env, **env}, timeout=60)
        return result.returncode, json.loads(result.stdout.strip().splitlines()[-1])

    def test_restore_replaces_the_last_apply_with_a_neutral_state(self):
        status = self.state_dir / "settings-apply.json"
        self.settings("apply", {"features": "usage_page"})
        last = json.loads(status.read_text())
        for state in ("succeeded", "failed", "interrupted", "queued"):
            with self.subTest(state=state):
                status.write_text(json.dumps({**last, "state": state}))
                (self.state_dir / "settings-request.json").write_text("{}")
                self.assertEqual(self.restore("check"), (0, {"ok": True}))
                code, began = self.restore("begin", "20261228-101500")
                self.assertEqual(code, 0, began)
                out = self.settings("get")[1]["apply"]
                self.assertEqual(out, {"state": "idle", "restore": {"id": began["id"], "backup": "20261228-101500",
                                                                    "started_at": out["restore"]["started_at"]}})
                self.assertFalse((self.state_dir / "settings-request.json").exists())
                self.assertEqual(self.restore("end", began["id"]), (0, {"ok": True, "state": "idle", "saved": "none"}))
                out = self.settings("get")[1]["apply"]
                self.assertEqual((out["state"], out["restore"]["backup"]), ("idle", "20261228-101500"))
                self.assertIn("finished_at", out["restore"])
                self.assertEqual(status.stat().st_mode & 0o777, 0o600)
        # The run from after the backup can no longer be retried; the admin account can still be synchronized.
        self.assertEqual(self.settings("action", {"operation": "retry", "id": last["id"]})[1]["code"], "stale-run")
        self.status_json('{"ok": true, "username": "admin", "password": "pending"}')
        code, result = self.settings("action", {"operation": "sync-admin", "id": None, "state": "idle",
                                                "admin": "pending", "username": "admin"})
        self.assertEqual((code, result["started"]), (0, True), result)

    def test_restore_names_the_backup_safely(self):
        code, began = self.restore("begin", "my backup/../x")
        self.assertEqual(code, 0)
        self.assertEqual(self.settings("get")[1]["apply"]["restore"]["backup"], "my_backup_.._x")

    def test_restore_refuses_while_an_apply_is_queued_or_running(self):
        self.settings("apply", {"features": "usage_page"})
        status = self.state_dir / "settings-apply.json"
        before = status.read_text()
        (self.fake / "unit-active").touch()
        for command in (["check"], ["begin", "20261228-101500"]):
            with self.subTest(command=command):
                self.assertEqual(self.restore(*command)[1]["code"], "busy")
                self.assertEqual(self.restore(*command, FAKE_ACTIVE_RC="1")[1]["code"], "systemd-unavailable")
        (self.fake / "unit-active").unlink()
        import fcntl
        with (self.state_dir / "settings.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(self.restore("begin", "20261228-101500")[1]["code"], "busy")
        self.assertEqual(status.read_text(), before)
        self.assertTrue((self.state_dir / "settings-request.json").exists())

    def test_restore_end_keeps_an_apply_started_during_the_restore(self):
        status = self.state_dir / "settings-apply.json"
        code, began = self.restore("begin", "20261228-101500")
        self.settings("apply", {"features": "usage_page"})
        during = status.read_text()
        self.assertEqual(self.restore("end", began["id"]), (0, {"ok": True, "kept": True}))
        self.assertEqual(status.read_text(), during)
        code, began = self.restore("begin", "20261228-101500")
        self.assertEqual(self.restore("end", "f" * 32), (0, {"ok": True, "kept": True}))
        self.assertNotIn("finished_at", json.loads(status.read_text())["restore"])

    def failed_run(self, features):
        """An apply of the features that failed (install.sh stopped), as cmd_run leaves it."""
        code, started = self.settings("apply", {"features": features})
        self.assertEqual(code, 0, started)
        status = self.state_dir / "settings-apply.json"
        failed = {**json.loads(status.read_text()), "state": "failed", "finished_at": "2026-12-28T01:00:30+0000",
                  "exit_code": 1, "code": "install-failed", "error": "scripts/install.sh stopped; see the log",
                  "log_tail": ["install.sh exited 1"]}
        status.write_text(json.dumps(failed))
        return failed

    def test_restore_brings_back_the_apply_state_saved_in_the_backup(self):
        status, saved_file = self.state_dir / "settings-apply.json", self.home / "backup/settings-apply.json"
        saved_file.parent.mkdir(mode=0o700)
        before = self.failed_run("canvas")  # failed before the backup: the restored installation is in that state
        self.assertEqual(self.restore("save", str(saved_file)), (0, {"ok": True, "saved": True}))
        self.assertEqual(json.loads(saved_file.read_text()), before)
        self.assertEqual(saved_file.stat().st_mode & 0o777, 0o600)
        status.write_text(json.dumps({**before, "id": "20261228-020000-1-" + "b" * 32, "state": "succeeded",
                                      "set": {"OMNIGENT_FEATURES": "usage_page"}}))  # an apply after the backup
        code, began = self.restore("begin", "20261228-101500")
        self.assertEqual(self.settings("get")[1]["apply"]["state"], "idle")  # while the data is replaced
        self.assertEqual(self.restore("end", began["id"], str(saved_file)),
                         (0, {"ok": True, "state": "failed", "saved": "restored"}))
        out = self.settings("get")[1]["apply"]
        restore = out.pop("restore")
        self.assertEqual(out, before)
        self.assertEqual((restore["id"], restore["backup"]), (began["id"], "20261228-101500"))
        self.assertIn("finished_at", restore)
        # The run from after the backup cannot be retried; the failed run of the backup can, with its own plan.
        self.assertEqual(self.settings("action", {"operation": "retry", "id": "20261228-020000-1-" + "b" * 32})[1]["code"],
                         "stale-run")
        code, result = self.settings("action", {"operation": "retry", "id": before["id"]})
        self.assertEqual((code, result["started"]), (0, True), result)
        self.assertEqual(json.loads((self.state_dir / "settings-request.json").read_text())["set"],
                         {"OMNIGENT_FEATURES": "canvas"})

    def test_a_saved_apply_that_was_queued_or_running_comes_back_interrupted(self):
        saved_file = self.home / "settings-apply.json"
        self.settings("apply", {"features": "canvas"})
        queued = json.loads((self.state_dir / "settings-apply.json").read_text())
        for state in ("queued", "running"):
            with self.subTest(state=state):
                saved_file.write_text(json.dumps({**queued, "state": state}))
                code, began = self.restore("begin", "b")
                self.assertEqual(self.restore("end", began["id"], str(saved_file))[1]["state"], "interrupted")
                out = self.settings("get")[1]["apply"]
                self.assertEqual((out["state"], out["id"]), ("interrupted", queued["id"]))

    def test_a_saved_state_this_script_could_not_have_written_is_not_restored(self):
        saved_file = self.home / "settings-apply.json"
        good = {"id": "20261228-010000-1-" + "a" * 32, "state": "failed", "set": {"OMNIGENT_FEATURES": "canvas"},
                "changes": ["features"]}
        bad = {"not json": "{", "list": "[]", "state": {**good, "state": "done"}, "no state": {"id": good["id"]},
               "id": {**good, "id": "../x"}, "set key": {**good, "set": {"OMNIGENT_BIND": "0.0.0.0"}},
               "set value": {**good, "set": {"OMNIGENT_FEATURES": "a b"}}, "set type": {**good, "set": ["x"]},
               "changes": {**good, "changes": ["bind"]}, "large": {**good, "pad": "x" * (256 * 1024)}}
        for label, content in (*bad.items(), ("symlink", None), ("directory", None), ("missing", None)):
            with self.subTest(label=label):
                if saved_file.is_symlink() or saved_file.is_file(): saved_file.unlink()
                elif saved_file.is_dir(): saved_file.rmdir()
                if label == "symlink":
                    (self.home / "target.json").write_text(json.dumps(good)); saved_file.symlink_to(self.home / "target.json")
                elif label == "directory": saved_file.mkdir()
                elif label != "missing":
                    saved_file.write_text(content if isinstance(content, str) else json.dumps(content))
                code, began = self.restore("begin", "b")
                self.assertEqual(self.restore("end", began["id"], str(saved_file)),
                                 (0, {"ok": True, "state": "idle", "saved": "invalid"}))
                out = self.settings("get")[1]["apply"]
                self.assertEqual(set(out), {"state", "restore"})
                self.assertIn("finished_at", out["restore"])

    def test_save_without_a_state_writes_nothing(self):
        saved_file = self.home / "settings-apply.json"
        self.assertEqual(self.restore("save", str(saved_file)), (0, {"ok": True, "saved": False}))
        self.assertFalse(saved_file.exists())
        self.assertFalse(self.state_dir.exists())

    def test_restore_usage(self):
        usage = "usage: settings.py restore save FILE|check|begin BACKUP_NAME|end RESTORE_ID [FILE]"
        for args in (["nope"], ["begin"], ["end", "not-an-id"], ["check", "extra"], ["save"],
                     ["end", "f" * 32, "file", "extra"]):
            with self.subTest(args=args):
                self.assertEqual(self.restore(*args), (1, {"ok": False, "code": "input", "error": usage}))
        result = subprocess.run([sys.executable, "-I", str(self.repo / "scripts/settings.py"), "restore"],
                                env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 2)

    def test_show_password_only_while_it_is_the_accounts_password(self):
        code, out = self.settings("show-password", FAKE_SECRET="current-secret")
        self.assertEqual((code, out["admin_password"]), (0, "current-secret"))
        for state in ("omnigent", "pending", "missing"):
            with self.subTest(state=state):
                self.status_json(json.dumps({"ok": True, "username": "admin", "password": state}))
                code, out = self.settings("show-password")
                self.assertEqual((code, out["code"]), (1, "password-not-current"))
                self.assertNotIn("admin_password", out)

    def test_not_installed_and_usage(self):
        self.env_file.unlink()
        code, out = self.settings("get")
        self.assertEqual((code, out["code"]), (1, "not-installed"))
        result = subprocess.run([sys.executable, "-I", str(self.repo / "scripts/settings.py"), "nope"],
                                env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 2)


if __name__ == "__main__":
    unittest.main()
