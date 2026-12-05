# SPDX-License-Identifier: Apache-2.0
"""A web block belongs to the module that ships it, like a view or a menu.

A block that extends another (`inherited_block`) patches someone ELSE's page. An update used to
keep a block its module had stopped shipping, and an uninstall never removed a module's blocks,
so the extension went on drawing into that page with nothing raised — a removed customer
referral card kept appearing on every account card. These pin both exits, and that the update
and the uninstall answer from one list of module-owned types.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.models import module as module_mod

_OWNER = "__web_block_cleanup_test_owner__"


class TestWebBlockCleanup(TestCase):
    async def _block(self, identifier, module):
        return (await get_model("WebBlock").create(
            identifier=identifier, name=identifier, content="<div></div>",
            default_settings={}, module=module))[0]

    async def _exists(self, block):
        return await get_model("WebBlock").filter(id=block.id).exists()

    async def test_a_block_its_module_stopped_shipping_is_removed_on_update(self):
        dropped = await self._block("cleanup_dropped", _OWNER)
        kept = await self._block("cleanup_kept", _OWNER)
        users = await self._block("cleanup_users", None)
        owner = get_model("Module")(name=_OWNER)
        await owner._cleanup_managed_records(get_model("WebBlock"), "WebBlock", [kept.id])
        self.assertFalse(await self._exists(dropped))
        self.assertTrue(await self._exists(kept))
        self.assertTrue(await self._exists(users), "a block nobody's module ships is the user's")

    async def test_uninstall_removes_the_modules_blocks(self):
        owned = await self._block("cleanup_owned", _OWNER)
        other = await self._block("cleanup_other", "__someone_else__")
        owner = get_model("Module")(name=_OWNER, path="nowhere.on.disk")
        await owner._cleanup_module_records(None)
        self.assertFalse(await self._exists(owned))
        self.assertTrue(await self._exists(other))

    async def test_web_blocks_are_module_owned(self):
        self.assertIn("WebBlock", module_mod._MANAGED_TYPES)
