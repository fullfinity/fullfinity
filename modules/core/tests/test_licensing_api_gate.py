# SPDX-License-Identifier: Apache-2.0
"""The licensing-API gate — licence decisions live in the compiled engine and nowhere else.

Enterprise modules ship as READABLE SOURCE so customers can extend them, which makes any licence
check written inside one a line a customer can delete. For a module that owns no model — about
half of ours — that line is the ONLY enforcement there is, so deleting it hands over the whole
feature. `ai` had exactly one such line and `builder` had seventeen.

Enforcement is now a single decision in the engine (`middleware._refuse_when_license_blocked`),
uniform across every module. These tests pin the gate that keeps it that way: the shipped tree is
clean, the scanner really flags a reintroduced check, tests are exempt, and the allowlist cannot
grow silently.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k licensing_api_gate
"""

import os

import fullfinity
from fullfinity.engine.testing import TestCase
from fullfinity.engine import licensing_api_gate as gate


def _repo_root():
    # .../fullfinity/__init__.py -> .../fullfinity -> repo root
    return os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))


class TestLicensingApiGate(TestCase):
    def test_repo_is_clean(self):
        """No shipped module makes its own licence decision. A failure here means one was added
        back — or an allowlisted module was dropped from the set."""
        violations = gate.check_licensing_api(_repo_root())
        self.assertEqual(violations, [], msg="\n".join(violations))

    def test_flags_the_check_that_used_to_ship(self):
        """The literal shape `ai` carried: ask the sealed gate, return False when unlicensed."""
        src = (
            "from fullfinity.engine.gate import enterprise_access\n"
            "async def is_enabled(env):\n"
            "    if not await enterprise_access(env, 'ai'):\n"
            "        return False\n"
            "    return True\n"
        )
        hits = gate._scan_source(src, "client.py")
        self.assertTrue(hits, "a module-side licence check must be flagged")
        # The import seam AND the call site are both reported, so a reviewer sees the whole shape.
        self.assertGreaterEqual(len(hits), 2)

    def test_flags_the_licensing_package_by_any_route(self):
        """`builder` reached it a different way — the package rather than the sealed symbol."""
        for src in (
            "from fullfinity.engine.licensing import _enterprise_licensed\n",
            "import fullfinity.engine.licensing.check\n",
            "from fullfinity.engine.licensing.check import _verify_token\n",
        ):
            self.assertTrue(gate._scan_source(src, "x.py"), msg=src)

    def test_flags_the_membership_predicate_too(self):
        """Deciding a module is NOT enterprise skips the licence question just as effectively as
        answering it — the same unlock, one step earlier."""
        src = "from fullfinity.engine.licensing import is_enterprise_module\nx = is_enterprise_module('ai')\n"
        symbols = {what for _line, what in gate._scan_source(src, "x.py")}
        self.assertIn("is_enterprise_module", symbols)

    def test_ordinary_module_code_is_not_flagged(self):
        """The gate must not fire on the words around licensing — only the API itself. A module
        may say 'license' all day in its own domain (a driving licence, a software licence field)."""
        src = (
            "from fullfinity.engine.base import *\n"
            "class Thing(Model):\n"
            "    license_number = Char(max_length=64, description='License Number')\n"
            "    async def action_check(self):\n"
            "        return await self.update(license_number='X')\n"
        )
        self.assertEqual(gate._scan_source(src, "ok.py"), [])

    def test_allowlist_cannot_grow_silently(self):
        """Three modules, each part of the licence SYSTEM rather than governed by it. Adding a
        fourth means an app is gating itself again — the exact thing this gate exists to stop —
        so it has to fail here first and be argued for."""
        self.assertEqual(
            gate._LICENSING_API_ALLOWED,
            frozenset({"core", "licensing", "apps_store"}),
        )
