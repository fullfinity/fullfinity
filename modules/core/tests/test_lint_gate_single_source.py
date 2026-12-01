# SPDX-License-Identifier: Apache-2.0
"""The correctness lint is one check — the same rules and the same ruff, locally and in CI.

`./fullfinity-server check` runs it locally (`check_lint_cmd`) and CI's Lint job runs it on its
own runner. Two copies of the rule list, and an unpinned local ruff, are two opinions that can
drift without either one raising: the local gate then passes code CI refuses, which is the
exact gap the gate exists to close. So the rule list in the workflow must equal the CLI's, and
the ruff CI installs must come from `requirements-dev.txt` — the pin the CLI requires locally.
"""

import os
import re

import fullfinity
from fullfinity.engine.testing import TestCase

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))


def _read(rel):
    with open(os.path.join(REPO_ROOT, rel), encoding="utf-8") as fh:
        return fh.read()


class TestLintGateSingleSource(TestCase):
    async def test_ci_runs_the_clis_rules(self):
        cli = re.search(r'_RUFF_CORRECTNESS_RULES = \(\s*"([A-Z0-9,]+)"\s*\)', _read("fullfinity-server"))
        self.assertIsNotNone(cli, "fullfinity-server: _RUFF_CORRECTNESS_RULES not found — the scan is blind")
        ci = re.findall(r"ruff check\s+--select\s+([A-Z0-9,]+)", _read(".github/workflows/ci.yml"))
        self.assertTrue(ci, "ci.yml: no `ruff check --select` step found — the scan is blind")
        for rules in ci:
            self.assertEqual(
                set(rules.split(",")), set(cli.group(1).split(",")),
                "ci.yml's ruff rules differ from fullfinity-server's _RUFF_CORRECTNESS_RULES",
            )

    async def test_ci_installs_the_pinned_ruff(self):
        pin = re.search(r"(?m)^ruff==(\S+)$", _read("requirements-dev.txt"))
        self.assertIsNotNone(pin, "requirements-dev.txt must pin ruff (ruff==X.Y.Z)")
        workflow = _read(".github/workflows/ci.yml")
        self.assertIn("pip install -r requirements-dev.txt", workflow)
        self.assertIsNone(
            re.search(r"pip install[^\n]*\bruff\b", workflow),
            "ci.yml installs ruff by name — install it from requirements-dev.txt, the one pin",
        )
