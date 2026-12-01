# SPDX-License-Identifier: Apache-2.0
"""A module whose code was removed leaves the module list — and the Integrations catalog — even
when its folder is still on disk.

`git pull` deletes a removed module's tracked files but not the folder when anything untracked
is in it, and `__pycache__` always is. The cleanup used to ask whether the FOLDER existed, so
every module removed that way stayed listed forever, and its provider kept a dead tile on the
Integrations page with no code behind it. Gone means no manifest — the definition the rest of
the engine already uses.
"""

import os
import shutil
import tempfile

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class RemovedModuleCleanupTest(TestCase):
    async def test_a_folder_left_with_only_pycache_is_a_removed_module(self):
        leftover = tempfile.mkdtemp(prefix="ff_removed_module_")
        self.addCleanup(shutil.rmtree, leftover, True)
        os.makedirs(os.path.join(leftover, "__pycache__"))
        with open(os.path.join(leftover, "__pycache__", "models.cpython-314.pyc"), "wb") as f:
            f.write(b"\0")

        Module = get_model("Module")
        Integration = get_model("Integration")
        category = await get_model("ModuleCategory").filter().first()
        module = (await Module.create(
            name="Gone Provider", identifier="test_gone_provider", state="Not Installed",
            description="Removed from the code base.", path=leftover, category=category.id,
            icon="Plug",
        ))[0]
        provider = (await Integration.create(
            name="Gone Provider", identifier="test_gone_provider", module=module.id,
        ))[0]

        await Module.update_module_list()

        self.assertIsNone(await Module.filter(id=module.id).first())
        self.assertIsNone(await Integration.filter(id=provider.id).first())
        # A module whose manifest is there stays.
        self.assertIsNotNone(await Module.filter(identifier="integrations").first())
