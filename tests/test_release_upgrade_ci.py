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


def logical_lines(text):
    """(first line number, line) with continued lines joined: a backslash-newline, or a line that
    (without its comment) ends in &&, || or |, which bash continues on the next line."""
    start, parts = None, []
    for number, line in enumerate(text.splitlines(), 1):
        start = start or number
        if line.endswith("\\"):
            parts.append(line[:-1])
            continue
        if re.search(r"(?:&&|\|\|?)\s*$", strip_comment(line)):
            parts.append(strip_comment(line))
            continue
        yield start, " ".join(parts + [line])
        start, parts = None, []
    if parts:
        yield start, " ".join(parts)


def strip_comment(line):
    return re.sub(r"(?:^|\s)#.*", "", line)


# stage as a command word: at the start of a command, after a list operator, !, ( or {, or a keyword
STAGE_CALL = re.compile(r"(?:^|[;&|!({]|\b(?:if|elif|while|until|then|do|else)\b)\s*stage\s")
# bash ignores errexit in a condition, after !, and in all but the last command of an && || list
IGNORES_ERREXIT = re.compile(r"\|\||&&|^\s*(?:if|elif|while|until)\b|!\s*stage\s")


def stage_calls_ignoring_errexit(text):
    """Every stage call in a context where errexit does not stop a failing step inside it."""
    found = []
    for number, line in logical_lines(text):
        code = strip_comment(line)
        if STAGE_CALL.search(code) and IGNORES_ERREXIT.search(code):
            found.append("line %d: %s" % (number, line.strip()))
    return found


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
        self.assertEqual(stage_calls_ignoring_errexit(script_text()), [])

    def test_the_errexit_lint_catches_every_form(self):
        bad = {
            "a plain if": "if stage host host; then :; fi\n",
            "a negation": "! stage host host\n",
            "an and list": "ready && stage host host\n",
            "an or list": "stage host host || true\n",
            "a while": "while stage host host; do :; done\n",
            "a continued and list": "ready \\\n  && stage host host\n",
            "a continued or list": "stage host host \\\n  || echo failed\n",
            "a continued if": "if ready \\\n  && stage host host; then :; fi\n",
            "a brace group in an or list": "{ stage host host; } || true\n",
            "an and list continued without a backslash": "ready &&\n  stage host host\n",
            "an or list continued without a backslash": "ready ||\n  stage host host\n",
        }
        for label, text in bad.items():
            with self.subTest(label):
                self.assertEqual(len(stage_calls_ignoring_errexit(text)), 1, text)
        good = ("stage host host\n"
                "stage seed fixture seed \\\n  za3b4c5d6e7f\n"
                "set +e\nstage upgrade upgrade\nrc=$?\nset -e\n"
                "stage() { # stage NAME COMMAND...: never in an if, ! or && || context\n  :\n}\n"
                "  # a comment: ready && stage host host\n"
                "echo stage && echo staged\n"
                "stage host host |\n  tee host.log\n"
                "{ stage host host; }\n")
        self.assertEqual(stage_calls_ignoring_errexit(good), [])


if __name__ == "__main__":
    unittest.main()
