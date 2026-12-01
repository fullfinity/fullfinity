# SPDX-License-Identifier: Apache-2.0
"""Installing, updating or removing an app must tell the client to BOOT AGAIN.

A module operation rewrites the database's model registry, its menus, its views and its
access rules. The running client caches all of that for the lifetime of the page — its
model registry is memoized on exactly this promise, and the sidebar applies its menu data
once and never re-applies it. So the ordinary "refetch this view's records" answer is
wrong here: it leaves the tab rendering the old application against the new database, and
the change only appears if the user happens to press F5.

That is what these methods used to do. They returned ``None``, which the client reads as
"succeeded, nothing to do but refetch" — so the Apps screen updated the module card and
nothing else. This pins the fix: each of the three returns an ``app_reload`` action.

The real install/update/uninstall is not exercised here (it is minutes of work and is
covered elsewhere); what is pinned is that the entry points the Apps buttons call hand the
client the reload instruction once the operation returns.
"""

from unittest.mock import patch

# The DEFINING class, not get_model()'s composed per-DB subclass. These entry points call
# the module-global `Module` (their own defining class), so a patch on the subclass lands
# somewhere nothing looks and the real install/update/uninstall runs -- minutes of work per
# suite run, and a failure inside it invalidates the env caches for every test that follows.
# Importing the class is the only way to name the object the patch has to reach.
from fullfinity.modules.core.models.module import Module as DefiningModule

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


async def _noop(*args, **kwargs):
    return None


class ModuleOperationClientReloadTest(TestCase):
    async def _module(self, state):
        Module = get_model("Module")
        module = await Module.filter(state=state).order_by("id ASC").first()
        if module is None:
            self.skipTest(f"no module in state {state!r} to drive the entry point with")
        return module

    def _assert_app_reload(self, result, operation):
        assert isinstance(result, dict), (
            f"{operation} returned {result!r}; the client reads a falsy result as "
            f"'refetch this view', which cannot pick up new models, menus or views"
        )
        assert result.get("type") == "app_reload", (
            f"{operation} returned type {result.get('type')!r}; only 'app_reload' boots the "
            f"client — 'reload' just refetches the current view's records"
        )
        assert result.get("notify"), f"{operation} must say what happened once the client is back"

    async def test_install_tells_the_client_to_boot_again(self):
        module = await self._module("Not Installed")
        with patch.object(DefiningModule, "install_modules", _noop):
            result = await module.immediate_install()
        self._assert_app_reload(result, "Module.immediate_install")

    async def test_update_tells_the_client_to_boot_again(self):
        module = await self._module("Installed")
        with patch.object(DefiningModule, "update_modules", _noop):
            result = await module.immediate_update()
        self._assert_app_reload(result, "Module.immediate_update")

    async def test_uninstall_tells_the_client_to_boot_again(self):
        module = await self._module("Installed")
        with patch.object(DefiningModule, "uninstall_modules", _noop):
            result = await module.immediate_uninstall()
        self._assert_app_reload(result, "Module.immediate_uninstall")

    async def test_a_settings_save_that_changes_no_app_does_not_boot_the_client(self):
        """The reload is earned by an install, not charged to every settings save.

        `action_save` returns the reload only when a toggle actually installed or removed
        an app; a plain save must stay a plain save.
        """
        Configuration = get_model("Configuration")
        config = await Configuration.new({})
        result = await config.action_save()
        assert result is None or result.get("type") != "app_reload", (
            f"saving settings that changed no app returned {result!r} — every settings "
            f"save would reload the page"
        )
