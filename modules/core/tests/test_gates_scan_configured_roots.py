# SPDX-License-Identifier: Apache-2.0
"""The gates read a module kept outside the product folders — and `check --module` says so
when it cannot find one.

The static gates walked fixed folders inside the repository and ignored `MODULE_PATHS`, so a
module developer whose module lived elsewhere was told every gate passed when none had read
it; `check --module` with a typo did the same. Every gate now walks `gate_scope.scan_roots()`
(the product roots plus the configured ones), and `check --module` refuses a name
`gate_scope.find_module` cannot place.
"""

import os
import tempfile

from fullfinity.engine import config as config_module
from fullfinity.engine.testing import TestCase


class TestGatesScanConfiguredRoots(TestCase):
    def _external_module(self, identifier="probe_external_module"):
        folder = tempfile.mkdtemp()
        module = os.path.join(folder, identifier)
        os.makedirs(module)
        with open(os.path.join(module, "manifest.yaml"), "w") as fh:
            fh.write(f"name: Probe\nidentifier: {identifier}\ncategory: module_category_tools\n")
        original = config_module.GLOBAL_CONFIG
        config_module.GLOBAL_CONFIG = dict(original or {})
        config_module.GLOBAL_CONFIG["MODULE_PATHS"] = ["fullfinity/modules", folder]
        self.addCleanup(lambda: setattr(config_module, "GLOBAL_CONFIG", original))
        return folder, module

    async def test_a_configured_root_is_scanned(self):
        from fullfinity.engine.gate_scope import MODULE_ROOTS, module_dirs, scan_roots

        folder, module = self._external_module()
        roots = scan_roots(".")
        self.assertEqual(roots[: len(MODULE_ROOTS)], MODULE_ROOTS)
        self.assertIn(folder, roots, "a configured root outside the repository is not scanned")
        self.assertEqual(roots.count("fullfinity/modules"), 1, "a root listed twice is scanned twice")
        self.assertIn(module, list(module_dirs(".")))

    async def test_find_module_places_it_and_refuses_a_typo(self):
        from fullfinity.engine.gate_scope import find_module

        _folder, module = self._external_module()
        self.assertEqual(find_module("probe_external_module", "."), module)
        self.assertIsNone(find_module("probe_externl_module", "."))

    async def test_the_manifest_gate_reads_it(self):
        from fullfinity.engine.manifest_gate import check_manifests

        _folder, module = self._external_module()
        with open(os.path.join(module, "manifest.yaml"), "w") as fh:
            fh.write("name: Probe\nidentifier: probe_external_module\ncategory: not_a_category\n")
        violations = check_manifests(".", only_module="probe_external_module")
        self.assertTrue(
            any("not_a_category" in v for v in violations),
            f"the manifest gate never read a module in a configured root: {violations}",
        )

    async def test_a_module_of_ones_own_says_who_built_it_and_may_skip_the_icon(self):
        """To the people using a server every tile in Apps is the product, so a module someone
        else built must name its publisher. The icon binds only modules we ship (Apps gives any
        other a default), and a licence key is how a module outside the product states its
        licence (fullfinity/fullfinity#327)."""
        from fullfinity.engine.manifest_gate import check_manifests

        _folder, module = self._external_module()
        path = os.path.join(module, "manifest.yaml")
        base = ("name: Probe\nidentifier: probe_external_module\ncategory: module_category_tools\n"
                "requires_engine: 1\nlicense: MIT\n")
        with open(path, "w") as fh:
            fh.write(base + "publisher: Acme Consulting\n")
        self.assertEqual(check_manifests(".", only_module="probe_external_module"), [])
        with open(path, "w") as fh:
            fh.write(base)
        self.assertTrue(any("'publisher'" in v for v in check_manifests(".", only_module="probe_external_module")))

    async def test_a_shipped_module_still_needs_them(self):
        from fullfinity.engine.manifest_gate import _first_party

        self.assertTrue(_first_party("fullfinity/modules/core/manifest.yaml", "."))
        _folder, module = self._external_module()
        self.assertFalse(_first_party(os.path.join(module, "manifest.yaml"), "."))


class TestAppsSaysWhoBuiltAModule(TestCase):
    """To the people using a server every tile in Apps is the product, so a module somebody else
    built says so: "by <publisher>" and a Custom badge; ours says neither (fullfinity/fullfinity#327)."""

    async def test_ours_and_theirs_read_differently(self):
        from fullfinity.engine.base import get_model

        Module = get_model("Module")
        core = await Module.filter(identifier="core").first()
        await core._compute_made_by()
        self.assertEqual((core.first_party, core.made_by, core.custom_label), (True, "", ""))

        core.path = os.path.join(tempfile.mkdtemp(), "acme_module")
        core.publisher = "Acme Consulting"
        await core._compute_made_by()
        self.assertEqual((core.first_party, core.made_by, core.custom_label),
                         (False, "by Acme Consulting", "Custom"))
