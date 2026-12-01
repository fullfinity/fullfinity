# SPDX-License-Identifier: Apache-2.0
"""An installed module that gains a dependency must still open for the upgrade that installs it.

The dependency's models have to compose before `-u all` can run, or the build fails on the first
reference to them ("Related model X is not defined") and the database cannot be upgraded at all.
The engine closes the load set over the CURRENT on-disk manifests — and it must read them from
every module root (MODULE_PATHS), not only the product's own folders. It once read only those, so
a module living elsewhere was judged by its stale install-time dependency list and the upgrade
broke: the hub's `growth` (in `custom/`) began depending on `campaign` and `-u all` failed.
"""
import os
import shutil
import tempfile

import yaml

from fullfinity.engine import config as config_module
from fullfinity.engine.env import Env
from fullfinity.engine.testing import TestCase


class TestUpgradeLoadsNewDependencies(TestCase):
    def _module_root_with(self, identifier, dependencies):
        root = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        os.makedirs(os.path.join(root, identifier))
        with open(os.path.join(root, identifier, "manifest.yaml"), "w") as fh:
            yaml.safe_dump({"name": identifier, "identifier": identifier,
                            "category": "module_category_tools", "dependencies": dependencies}, fh)
        config = config_module.GLOBAL_CONFIG
        had_key, saved = "MODULE_PATHS" in config, config.get("MODULE_PATHS")
        config["MODULE_PATHS"] = list(saved or []) + [root]

        def restore():
            # Put back what was there — including NOTHING. Writing the saved None back left the
            # key present, and get_config returns a present None instead of its default, so every
            # later test in the run that listed modules got None (CI leaves MODULE_PATHS unset).
            if had_key:
                config["MODULE_PATHS"] = saved
            else:
                config.pop("MODULE_PATHS", None)

        self.addCleanup(restore)
        return os.path.join(root, identifier)

    def test_a_module_outside_the_product_folders_gets_its_new_dependency_loaded(self):
        path = self._module_root_with("zz_outside_module", ["core", "campaign"])
        # The row as it was installed: before `campaign` was a dependency.
        installed = [{"name": "modules/core", "identifier": "core", "dependencies": []},
                     {"name": path, "identifier": "zz_outside_module", "dependencies": ["core"]}]
        loaded = Env._expand_dependency_closure(None, installed)
        self.assertIn("campaign", {m["identifier"] for m in loaded})

    def test_nothing_is_added_when_every_dependency_is_installed(self):
        path = self._module_root_with("zz_settled_module", ["core"])
        installed = [{"name": "modules/core", "identifier": "core", "dependencies": []},
                     {"name": path, "identifier": "zz_settled_module", "dependencies": ["core"]}]
        loaded = Env._expand_dependency_closure(None, installed)
        self.assertEqual([m["identifier"] for m in loaded], ["core", "zz_settled_module"])

    def test_an_installed_module_is_loaded_from_where_the_disk_has_it(self):
        """The stored path is written by the module list, which an upgrade applies only AFTER
        the schema sync this composition is for. A module that moved directory in the release
        must still be found — the disk answers where it lives, and what it depends on."""
        path = self._module_root_with("zz_moved_module", ["core"])
        installed = [{"name": "modules/core", "identifier": "core", "dependencies": []},
                     {"name": "/nowhere/zz_moved_module", "identifier": "zz_moved_module",
                      "dependencies": []}]
        loaded = {m["identifier"]: m for m in Env._expand_dependency_closure(None, installed)}
        self.assertEqual(loaded["zz_moved_module"]["name"], path)
        self.assertEqual(loaded["zz_moved_module"]["dependencies"], ["core"])
