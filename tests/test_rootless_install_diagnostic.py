"""Offline private-log classifier and acceptance-stage behavior."""
import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('diagnostic', ROOT / 'tests/rootless-install-diagnostic.py')
diagnostic = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(diagnostic)


class InstallDiagnosticTests(unittest.TestCase):
    def test_fixed_recognized_errors_and_unknown(self):
        samples = {
            'podman build failed; nothing was changed': 'legacy-install-build',
            'podman pull private.invalid/secret-image failed; nothing was changed': 'legacy-install-pull',
            'the rendered units failed the dry-run; nothing was installed': 'legacy-install-render',
            'systemctl --user daemon-reload failed': 'legacy-install-systemd',
            'start failed; see: journalctl --user -u server.service -n 50': 'legacy-install-systemd',
            'http://private.invalid/health did not answer 200; see: journalctl --user -u omnigent-server -n 100': 'legacy-install-http',
            'server still needs setup; check the INIT_ADMIN secret and server log': 'legacy-install-bootstrap',
            'operator provisioning failed': 'legacy-install-provision',
            'omnigent-postgres did not become healthy; see: journalctl --user -u omnigent-postgres -n 100': 'legacy-install-health',
            'tests/smoke.sh failed; see the output above': 'legacy-install-smoke',
            'unrecognized private_synthetic_secret': 'unknown',
        }
        for message, expected in samples.items():
            with self.subTest(expected=expected):
                text = 'private_synthetic_secret\ninstall.sh: ERROR: ' + message + '\n'
                self.assertEqual(diagnostic.classify(text), expected)
                with tempfile.NamedTemporaryFile(mode='w') as f:
                    f.write(text); f.flush()
                    result = subprocess.run(['python3', str(ROOT/'tests/rootless-install-diagnostic.py'), f.name], capture_output=True, text=True, check=True)
                self.assertEqual(result.stdout, expected+'\n')
                self.assertEqual(result.stderr, '')
                self.assertNotIn('private_synthetic_secret', result.stdout + result.stderr)
        self.assertEqual(diagnostic.classify('install.sh: ERROR: operator provisioning failed\ninstall.sh: ERROR: unknown private\n'), 'unknown')
        self.assertEqual(diagnostic.classify('prefix install.sh: ERROR: operator provisioning failed\n'), 'unknown')

    def test_harness_reader_accepts_only_fixed_install_codes(self):
        source = (ROOT/'tests/rootless-acceptance.sh').read_text()
        function = 'read_failure_code() {' + source.split('read_failure_code() {',1)[1].split('\n}',1)[0] + '\n}\n'
        with tempfile.TemporaryDirectory() as work:
            path = Path(work)/'failure'
            for value, expected in [('legacy-install-pull', 'legacy-install-pull'),
                                    ('legacy-install-pull\nprivate_synthetic_secret', 'unknown'),
                                    ('legacy-install-private_synthetic_secret', 'unknown')]:
                path.write_text(value+'\n')
                script = 'OMNIGENT_ROOTLESS_FAILURE_FILE=$1\n' + function + '\nread_failure_code\n'
                result = subprocess.run(['bash','-c',script,'fixture',str(path)],capture_output=True,text=True,check=True)
                self.assertEqual(result.stdout,expected)
                self.assertNotIn('private_synthetic_secret',result.stdout+result.stderr)

    def test_missing_log_is_unknown_without_path_disclosure(self):
        result = subprocess.run(['python3', str(ROOT/'tests/rootless-install-diagnostic.py'), '/private_synthetic_secret/no'], capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout, 'unknown\n')
        self.assertEqual(result.stderr, '')

    def test_actual_stage_runs_once_preserves_exit_and_hides_private_log(self):
        source = (ROOT/'tests/rootless-acceptance.sh').read_text()
        function = 'run_stage() {' + source.split('run_stage() {',1)[1].split('\n}',1)[0] + '\n}\n'
        with tempfile.TemporaryDirectory() as work:
            command = r'''set -e
work=$1; REPO=$2; OMNIGENT_ROOTLESS_FAILURE_FILE=$work/failure; completed=()
systemctl() { :; }
''' + function + r'''
fake_install() { echo x >> "$work/count"; echo 'private_synthetic_secret' >&2; echo 'install.sh: ERROR: operator provisioning failed' >&2; return 23; }
run_stage install-legacy fake_install
'''
            result = subprocess.run(['bash','-c',command,'fixture',work,str(ROOT)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 23)
            self.assertEqual((Path(work)/'count').read_text(), 'x\n')
            self.assertEqual((Path(work)/'failure').read_text(), 'legacy-install-provision\n')
            self.assertNotIn('private_synthetic_secret',result.stdout+result.stderr)
            self.assertIn('private_synthetic_secret',(Path(work)/'install-legacy.log').read_text())

    def test_success_does_not_run_classifier_or_change_success(self):
        source = (ROOT/'tests/rootless-acceptance.sh').read_text()
        function = 'run_stage() {' + source.split('run_stage() {',1)[1].split('\n}',1)[0] + '\n}\n'
        with tempfile.TemporaryDirectory() as work:
            script = "set -e\nwork=$1; REPO=$1; OMNIGENT_ROOTLESS_FAILURE_FILE=$work/failure; completed=()\n" + function + "\nfake_install() { return 0; }\nrun_stage install-legacy fake_install\nprintf '%s' \"${completed[0]}\"\n"
            result = subprocess.run(['bash','-c',script,'fixture',work],capture_output=True,text=True)
            self.assertEqual(result.returncode,0)
            self.assertIn('PASS install-legacy',result.stdout)
            self.assertTrue(result.stdout.endswith('install-legacy'))
            self.assertFalse((Path(work)/'failure').exists())

    def test_classifier_missing_never_changes_failure(self):
        source = (ROOT/'tests/rootless-acceptance.sh').read_text()
        function = 'run_stage() {' + source.split('run_stage() {',1)[1].split('\n}',1)[0] + '\n}\n'
        with tempfile.TemporaryDirectory() as work:
            script = '''set -e
work=$1; REPO=$1; OMNIGENT_ROOTLESS_FAILURE_FILE=$work/failure; completed=()
systemctl() { :; }
''' + function + '\nfake_install() { return 17; }\nrun_stage install-legacy fake_install\n'
            result = subprocess.run(['bash','-c',script,'fixture',work], capture_output=True,text=True)
            self.assertEqual(result.returncode,17)
            self.assertEqual((Path(work)/'failure').read_text(),'unknown\n')


    def test_classifier_untrusted_output_is_unknown_without_leak(self):
        source = (ROOT/'tests/rootless-acceptance.sh').read_text()
        function = 'run_stage() {' + source.split('run_stage() {',1)[1].split('\n}',1)[0] + '\n}\n'
        with tempfile.TemporaryDirectory() as work:
            script = r'''set -e
work=$1; REPO=$2; OMNIGENT_ROOTLESS_FAILURE_FILE=$work/failure; completed=()
systemctl() { :; }
python3() { printf 'legacy-install-pull\nprivate_synthetic_secret\n'; printf 'private_synthetic_secret\n' >&2; }
''' + function + r'''
fake_install() { echo x >> "$work/count"; echo private_synthetic_secret >&2; return 23; }
run_stage install-legacy fake_install
'''
            result = subprocess.run(['bash','-c',script,'fixture',work,str(ROOT)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 23)
            self.assertEqual((Path(work)/'count').read_text(), 'x\n')
            self.assertEqual((Path(work)/'failure').read_text(), 'unknown\n')
            self.assertNotIn('private_synthetic_secret', result.stdout + result.stderr)

    def test_unwritable_failure_code_preserves_failure_without_leak(self):
        source = (ROOT/'tests/rootless-acceptance.sh').read_text()
        function = 'run_stage() {' + source.split('run_stage() {',1)[1].split('\n}',1)[0] + '\n}\n'
        with tempfile.TemporaryDirectory() as work:
            script = r'''set -e
work=$1; REPO=$2; OMNIGENT_ROOTLESS_FAILURE_FILE=$work/missing/failure; completed=()
systemctl() { :; }
''' + function + r'''
fake_install() { echo x >> "$work/count"; echo private_synthetic_secret >&2; echo 'install.sh: ERROR: operator provisioning failed' >&2; return 23; }
run_stage install-legacy fake_install
'''
            result = subprocess.run(['bash','-c',script,'fixture',work,str(ROOT)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 23)
            self.assertEqual((Path(work)/'count').read_text(), 'x\n')
            self.assertFalse((Path(work)/'missing'/'failure').exists())
            self.assertNotIn('private_synthetic_secret', result.stdout + result.stderr)


if __name__ == '__main__': unittest.main()
