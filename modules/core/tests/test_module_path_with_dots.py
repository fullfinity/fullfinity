# SPDX-License-Identifier: Apache-2.0
"""A module in a folder whose path contains a dot still has its files imported.

A module's `views/`, `data/`, `security/`, `templates/` and `demo/` folders used to be found by
writing the module path with dots and turning every dot back into a slash — so a dot already in
the path (`~/.local/…`, `/srv/acme.com/modules/…`) became a slash too, the folder was never
found, and the module installed with no screens, menus, access rights or data and no error.
Modules in the product tree and the Docker image (`/app/modules`) never have a dot in their
path, which is why nothing caught it.
"""

import os
import tempfile

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.models.module import _module_identifier_index

MENU = """\
- data_type: UiMenu
  name: Dotted Path Probe
  identifier: dotted_path_probe_menu
  sequence: 999
"""


class TestModulePathWithDots(TestCase):
    def _module_dir(self, root):
        path = os.path.join(root, "acme.com", "modules", "dotted_path_probe")
        os.makedirs(os.path.join(path, "views"))
        with open(os.path.join(path, "views", "menus.yaml"), "w") as fh:
            fh.write(MENU)
        return path

    async def test_the_identifier_index_reads_a_dotted_path(self):
        with tempfile.TemporaryDirectory() as root:
            path = self._module_dir(root)
            self.assertIn("dotted_path_probe_menu", _module_identifier_index(path))

    async def test_a_module_under_a_dotted_folder_imports_its_views(self):
        with tempfile.TemporaryDirectory() as root:
            path = self._module_dir(root)
            category = await get_model("ModuleCategory").filter(identifier="module_category_tools").first()
            module = (await get_model("Module").create(
                name="Dotted Path Probe", identifier="dotted_path_probe", path=path,
                description="Probe", category=category.id, icon="Package"))[0]
            await module.import_views()
        self.assertEqual(
            await get_model("UiMenu").filter(identifier="dotted_path_probe_menu").count(), 1)
