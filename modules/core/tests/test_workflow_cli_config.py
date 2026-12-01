# SPDX-License-Identifier: Apache-2.0
"""Every workflow that runs the CLI passes it a config file.

`fullfinity-server` and `fullfinity-translate` refuse to start without `-c`. A workflow that
forgets it fails only when that workflow runs, and the release workflow runs once per release,
after Prepare release has spent over an hour translating. That is how 0.9.0's first Release run
died at its first check. So every invocation in `.github/workflows/` is checked here instead.
"""
import os
import re

from fullfinity.engine.testing import TestCase

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
WORKFLOWS = os.path.join(ROOT, ".github", "workflows")
_CALL = re.compile(r"\./fullfinity-(server|translate)\b(.*)")
_CONFIG = re.compile(r"(^|\s)(-c|--config)(\s|=)")


def missing_config(text: str) -> list[int]:
    """Line numbers of CLI calls with no `-c`/`--config`, ignoring comments."""
    found = []
    for number, line in enumerate(text.splitlines(), 1):
        code = line.split("#", 1)[0] if line.lstrip().startswith("#") else line
        match = _CALL.search(code)
        if match and not _CONFIG.search(match.group(2)):
            found.append(number)
    return found


class TestWorkflowCliConfig(TestCase):
    def test_the_rule_reads_calls_and_skips_comments(self):
        self.assertEqual(missing_config("  run: ./fullfinity-server check --only views"), [1])
        self.assertEqual(missing_config("  run: ./fullfinity-server -c config.yaml check"), [])
        self.assertEqual(missing_config("  ./fullfinity-translate --config=config.yaml x"), [])
        self.assertEqual(missing_config("  # run `./fullfinity-server release-version`"), [])

    def test_every_workflow_call_passes_a_config(self):
        offenders = []
        for name in sorted(os.listdir(WORKFLOWS)):
            if not name.endswith((".yml", ".yaml")):
                continue
            with open(os.path.join(WORKFLOWS, name), encoding="utf-8") as fh:
                offenders += [f".github/workflows/{name}:{n}" for n in missing_config(fh.read())]
        self.assertEqual(offenders, [], "These CLI calls have no `-c config.yaml`, so the "
                         "workflow fails when it reaches them:\n  " + "\n  ".join(offenders))
