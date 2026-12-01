# SPDX-License-Identifier: Apache-2.0
"""Implicit auto-install respects the enterprise license.

An enterprise addon (e.g. `project_advanced`) can be marked `implicit: true` so a licensed
customer gets it automatically when its base app is installed — without hunting the Apps menu.
The gate: `Module.install_implicit_modules` must NOT auto-install an enterprise addon onto an
UNlicensed install; it should pick it up only once a license is active. The selection rule lives
in the pure `Module._select_implicit_installable`, tested here directly (no real install needed).
"""

import os
from types import SimpleNamespace
from unittest.mock import patch

import yaml

from fullfinity.engine.testing import TestCase
from fullfinity.engine.models import get_model
from fullfinity.engine.licensing import is_enterprise_module

# The DEFINING class, not get_model()'s composed per-DB subclass: `install_implicit_modules`
# calls `immediate_install()` on records whose class is the defining one, so a patch on the
# subclass lands where nothing looks and a REAL install runs — minutes of work per suite run,
# and a failure inside it invalidates the env caches for every test that follows.
from fullfinity.modules.core.models.module import Module as DefiningModule

# Repo root = five levels up from this file (…/fullfinity/modules/core/tests/<file>).
_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), *[os.pardir] * 4))


def _implicit_modules_under(rel_dir):
    """Identifiers of every module under `rel_dir` whose manifest sets `implicit: true`."""
    root = os.path.join(_REPO_ROOT, rel_dir)
    found = []
    for entry in sorted(os.listdir(root)):
        manifest = os.path.join(root, entry, "manifest.yaml")
        if not os.path.isfile(manifest):
            continue
        data = yaml.safe_load(open(manifest)) or {}
        if data.get("implicit"):
            found.append(data.get("identifier", entry))
    return found


def _mod(identifier, dependencies, auto_install_declined=False):
    """A lightweight stand-in for a Module row (only the fields the selector reads)."""
    return SimpleNamespace(
        identifier=identifier,
        dependencies=dependencies,
        auto_install_declined=auto_install_declined,
    )


class TestImplicitLicenseGate(TestCase):
    async def test_free_implicit_module_installs_regardless_of_license(self):
        Module = get_model("Module")
        # A hypothetical free implicit module whose dep is installed — never license-gated.
        free = _mod("some_free_bridge", ["sales"])
        for licensed in (True, False):
            selected = Module._select_implicit_installable([free], {"sales"}, licensed)
            self.assertEqual([m.identifier for m in selected], ["some_free_bridge"])

    async def test_enterprise_implicit_skipped_when_unlicensed(self):
        Module = get_model("Module")
        # Real enterprise addon; its base app is installed but there's no license.
        addon = _mod("project_advanced", ["projects"])
        self.assertTrue(is_enterprise_module("project_advanced"))
        selected = Module._select_implicit_installable([addon], {"projects"}, False)
        self.assertEqual(selected, [], "unlicensed install must not pull in an enterprise addon")

    async def test_enterprise_implicit_installs_when_licensed(self):
        Module = get_model("Module")
        addon = _mod("project_advanced", ["projects"])
        selected = Module._select_implicit_installable([addon], {"projects"}, True)
        self.assertEqual([m.identifier for m in selected], ["project_advanced"])

    async def test_dependency_still_required_even_when_licensed(self):
        Module = get_model("Module")
        # Licensed, but the base app ("projects") is not installed → not eligible yet.
        addon = _mod("project_advanced", ["projects"])
        selected = Module._select_implicit_installable([addon], set(), True)
        self.assertEqual(selected, [])

    async def test_mixed_set_filters_only_the_enterprise_addon(self):
        Module = get_model("Module")
        free = _mod("some_free_bridge", ["sales"])
        addon = _mod("helpdesk_sla", ["helpdesk"])
        self.assertTrue(is_enterprise_module("helpdesk_sla"))
        selected = Module._select_implicit_installable(
            [free, addon], {"sales", "helpdesk"}, enterprise_licensed=False
        )
        self.assertEqual([m.identifier for m in selected], ["some_free_bridge"])

    async def test_declined_module_is_never_auto_installed(self):
        """A module removed on purpose stays removed. The pass runs on every install and
        every upgrade, so without this an uninstall would only last until the next deploy."""
        Module = get_model("Module")
        declined = _mod("some_free_bridge", ["sales"], auto_install_declined=True)
        for licensed in (True, False):
            selected = Module._select_implicit_installable([declined], {"sales"}, licensed)
            self.assertEqual(selected, [], "a deliberate uninstall must survive the pass")

    async def test_declining_one_module_does_not_hold_back_the_others(self):
        Module = get_model("Module")
        declined = _mod("some_free_bridge", ["sales"], auto_install_declined=True)
        wanted = _mod("another_bridge", ["sales"])
        selected = Module._select_implicit_installable([declined, wanted], {"sales"}, True)
        self.assertEqual([m.identifier for m in selected], ["another_bridge"])

    async def test_the_real_pass_skips_a_declined_module(self):
        """End to end through `install_implicit_modules`, not just the selector.

        Two synthetic rows, identical but for the flag, both eligible (their only dependency
        is `core`, which is always installed). The pass must reach for one and not the other.
        `immediate_install` is patched to record instead of install — a real install here is
        minutes of work and, on failure, poisons the env caches for every later test.
        """
        Module = get_model("Module")
        category = await Module.filter(identifier="core").prefetch_related("category").first()
        attempted = []

        async def _record(self, progress=None):
            attempted.append(self.identifier)

        for identifier, declined in (("zz_probe_wanted", False), ("zz_probe_declined", True)):
            await Module.create(
                name=identifier, identifier=identifier, description="implicit probe",
                icon="Box", path="", category=category.category.id, dependencies=["core"],
                state="Not Installed", implicit=True, auto_install_declined=declined,
            )

        with patch.object(DefiningModule, "immediate_install", _record):
            await Module.install_implicit_modules()

        self.assertIn("zz_probe_wanted", attempted, "an eligible implicit module must be installed")
        self.assertNotIn(
            "zz_probe_declined", attempted,
            "a module removed on purpose must not be dragged back by the auto-install pass",
        )

    async def test_enterprise_implicit_modules_are_all_gated(self):
        """Every `implicit: true` module living under fullfinity/enterprise/ MUST be in the
        enterprise gate list — otherwise implicit install would auto-drag it onto a FREE
        install (the bug this feature avoids). Derived from the manifests on disk (not a
        hardcoded list) so it can't rot when a module's role changes: mark an enterprise
        module implicit without gating it and this fails."""
        ungated = sorted(
            mod for mod in _implicit_modules_under("fullfinity/enterprise")
            if not is_enterprise_module(mod)
        )
        self.assertEqual(
            ungated, [],
            f"These enterprise/ modules are implicit but NOT in _ENTERPRISE_MODULES, so "
            f"they'd auto-install on a free DB: {ungated}",
        )
