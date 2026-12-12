#!/usr/bin/env python3
"""Classify known legacy installer failures without publishing private log text.

The legacy package is pinned by the acceptance harness. Messages not exactly
recognized remain unknown; a match is an indication, not proof of root cause.
"""
import re
import sys

# Anchored to ql_die's legacy ``install.sh: ERROR:`` prefix and known literal
# messages. Dynamic text is matched but never returned, logged or interpolated.
PATTERNS = (
    (re.compile(r"podman build failed; nothing was changed"), "legacy-install-build"),
    (re.compile(r"podman pull [^\n]+ failed; nothing was changed"), "legacy-install-pull"),
    (re.compile(r"the rendered units failed the dry-run; nothing was installed"), "legacy-install-render"),
    (re.compile(r"systemctl --user daemon-reload failed"), "legacy-install-systemd"),
    (re.compile(r"(?:start|restart) failed; see: journalctl --user -u [^\n]+ -n 50"), "legacy-install-systemd"),
    (re.compile(r"systemctl --user enable [^\n]+ failed"), "legacy-install-systemd"),
    (re.compile(r"http://[^\n]+/health did not answer 200; see: journalctl --user -u omnigent-server -n 100"), "legacy-install-http"),
    (re.compile(r"server still needs setup; check the INIT_ADMIN secret and server log"), "legacy-install-bootstrap"),
    (re.compile(r"operator provisioning failed"), "legacy-install-provision"),
    (re.compile(r"omnigent-(?:postgres|server) did not become healthy; see: journalctl --user -u omnigent-(?:postgres|server) -n 100"), "legacy-install-health"),
    (re.compile(r"tests/smoke\.sh failed; see the output above"), "legacy-install-smoke"),
)


def classify(text):
    # Only the last installer error is authoritative; do not classify an earlier
    # known message if an unfamiliar error follows it.
    errors = [line.removeprefix("install.sh: ERROR: ") for line in text.splitlines()
              if line.startswith("install.sh: ERROR: ")]
    if errors:
        for pattern, code in PATTERNS:
            if pattern.fullmatch(errors[-1]):
                return code
    return "unknown"


def main():
    try:
        with open(sys.argv[1], encoding="utf-8", errors="replace") as log:
            result = classify(log.read())
    except (OSError, IndexError):
        result = "unknown"
    print(result)


if __name__ == "__main__":
    main()
