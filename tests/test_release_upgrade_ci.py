"""Offline checks of tests/release-upgrade-ci.sh: a failing step inside a stage fails the stage.

Run: python3 -m unittest discover -s tests -p test_release_upgrade_ci.py -v

The stage() function and the call around the upgrade stage are taken from the script itself and
run in a throwaway bash with a stage that has a deliberate failure in its middle: the failure
must turn the stage red and the step after it must not run, both for a plain stage call and for
the upgrade call that keeps going to measure the outage before it exits.
"""
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).with_name("release-upgrade-ci.sh")


def script_text():
    return SCRIPT.read_text(encoding="utf-8")


def stage_function(text):
    match = re.search(r"^stage\(\) \{.*?^\}\n", text, re.S | re.M)
    if not match:
        raise AssertionError("stage() not found")
    return match.group(0)


def upgrade_call(text):
    """The lines between the start of the upgrade timer and upgrade_seconds=."""
    match = re.search(r"^start=\$SECONDS\n(.*?)^upgrade_seconds=", text, re.S | re.M)
    if not match or "stage upgrade upgrade" not in match.group(1):
        raise AssertionError("upgrade stage call not found")
    return match.group(1)


# A stage whose middle step fails; the marker file proves whether the step after it ran.
FAILING = """
upgrade() {
  echo step-1
  false
  echo after >"$work/after-failure"
}
"""


def run_bash(body):
    with tempfile.TemporaryDirectory() as work:
        program = "set -uo pipefail\nwork=%s\ncompleted=()\n%s" % (work, body)
        result = subprocess.run(["bash", "-c", program], text=True, capture_output=True, timeout=60)
        return result, Path(work, "after-failure").exists()


class StageErrexit(unittest.TestCase):
    def test_plain_stage_call_fails_on_a_middle_step(self):
        text = script_text()
        result, after = run_bash(stage_function(text) + FAILING + "set -e\nstage upgrade upgrade\necho REACHED\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("REACHED", result.stdout)
        self.assertNotIn("PASS upgrade", result.stdout)
        self.assertFalse(after, "the step after the failure ran")

    def test_upgrade_call_records_the_failure_and_keeps_going(self):
        text = script_text()
        body = (stage_function(text) + FAILING + "set -e\n" + upgrade_call(text)
                + 'echo "RC=$rc"\ncase $- in *e*) echo ERREXIT-ON ;; esac\n')
        result, after = run_bash(body)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r"RC=[1-9]")
        self.assertNotIn("PASS upgrade", result.stdout)
        self.assertIn("ERREXIT-ON", result.stdout, "errexit is not back on after the upgrade call")
        self.assertFalse(after, "the step after the failure ran")

    def test_upgrade_call_passes_a_good_stage(self):
        text = script_text()
        good = 'upgrade() { echo step-1; echo after >"$work/after-failure"; }\n'
        result, after = run_bash(stage_function(text) + good + "set -e\n" + upgrade_call(text) + 'echo "RC=$rc"\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("RC=0", result.stdout)
        self.assertIn("PASS upgrade", result.stdout)
        self.assertTrue(after)

    def test_no_stage_call_in_a_context_that_ignores_errexit(self):
        for number, line in enumerate(script_text().splitlines(), 1):
            if re.match(r"\s*(if\s+!?\s*|!\s*)?stage\s", line):
                self.assertNotRegex(line, r"\|\||&&|^\s*(if|!)", "line %d: %s" % (number, line))


if __name__ == "__main__":
    unittest.main()
