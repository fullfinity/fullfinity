# SPDX-License-Identifier: Apache-2.0
"""Core's install hook records who the guest, portal and template users are — and nothing
may quietly stop it running.

Three failures are pinned here, because together they took down database creation itself:

1. A file named after a lifecycle hook (`post_install.py` beside `__init__.py`) binds the
   SUBMODULE to that name on the package and shadows the function. A module is not callable,
   so the runner passed over the hook without logging a thing. Core shipped exactly such a
   file — empty apart from its licence header — and every database created in that window
   has no `default_user_template_id`, hence no default groups for a new user, hence
   "User Type is required" on the very account `create_database` makes for the admin.
2. The params the hook writes are what `User._default_group_commands` resolves against, so
   their presence is the observable half of (1).
3. `backfill_core_user_params` (ledger entry 36) repairs a database created in that window.
"""

import os

from fullfinity.engine.testing import TestCase
from fullfinity.engine.context import get_model, env_ctx
from fullfinity.engine.models import elevate

from fullfinity.modules.core.migrations import backfill_core_user_params

_HOOK_NAMES = (
    "pre_install",
    "post_install",
    "pre_data",
    "pre_update",
    "post_update",
    "pre_uninstall",
    "post_uninstall",
)

_MODULE_ROOTS = ("fullfinity/modules", "fullfinity/enterprise", "custom")


def _repo_root():
    here = os.path.dirname(os.path.abspath(__file__))            # …/core/tests
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(here))))


class HookShadowingTest(TestCase):
    async def test_no_module_ships_a_file_named_after_a_lifecycle_hook(self):
        offenders = []
        root = _repo_root()
        for relative in _MODULE_ROOTS:
            base = os.path.join(root, relative)
            if not os.path.isdir(base):
                continue
            for module_name in os.listdir(base):
                module_dir = os.path.join(base, module_name)
                if not os.path.isdir(module_dir):
                    continue
                for hook in _HOOK_NAMES:
                    candidate = os.path.join(module_dir, f"{hook}.py")
                    if os.path.exists(candidate):
                        offenders.append(os.path.relpath(candidate, root))
        self.assertEqual(
            offenders,
            [],
            "A file named after a lifecycle hook shadows the hook function in the module's "
            "__init__.py, and the runner skips it silently: " + ", ".join(offenders),
        )


class CoreUserParamsTest(TestCase):
    _PARAMS = {
        "default_guest_user_id": "core_guest_user",
        "default_portal_user_id": "core_portal_user",
        "default_user_template_id": "core_default_user",
    }

    async def _param(self, name):
        with elevate():
            row = await get_model("Params").filter(name=name).first()
            return row.value if row else None

    async def test_the_install_hook_recorded_all_three_users(self):
        """The observable proof that core's post_install actually ran on this database."""
        for name, identifier in self._PARAMS.items():
            value = await self._param(name)
            self.assertIsNotNone(value, f"{name} is missing — core's post_install did not run")
            with elevate():
                user = (
                    await get_model("User")
                    .filter(identifier=identifier)
                    .include_archived()
                    .first()
                )
            self.assertIsNotNone(user, f"{identifier} is missing from core's seed data")
            self.assertEqual(int(value), user.id, f"{name} points at the wrong account")

    async def test_a_new_user_resolves_the_template_groups(self):
        """What the template param is FOR: a user created with no groups still answers the
        mandatory User Type category, which is what create_database depends on."""
        with elevate():
            user = (
                await get_model("User").create(
                    name="Fresh Colleague",
                    email="fresh.colleague@example.test",
                    state="Activated",
                )
            )[0]
            fresh = await get_model("User").filter(id=user.id).first()
            await fresh.fetch_related("groups")
            held = {g.identifier for g in (fresh.groups or [])}
        self.assertIn("core_internal", held)

    async def test_the_backfill_restores_a_missing_param(self):
        Params = get_model("Params")
        with elevate():
            row = await Params.filter(name="default_user_template_id").first()
            expected = row.value
            await row.delete()
        self.assertIsNone(await self._param("default_user_template_id"), "fixture must start blank")

        with elevate():
            await backfill_core_user_params(env_ctx.get())

        self.assertEqual(await self._param("default_user_template_id"), expected)

    async def test_the_backfill_leaves_a_re_pointed_param_alone(self):
        """An installation that named its own template keeps it."""
        Params = get_model("Params")
        with elevate():
            row = await Params.filter(name="default_user_template_id").first()
            original = row.value
            await row.update(value="1")

        with elevate():
            await backfill_core_user_params(env_ctx.get())

        self.assertEqual(await self._param("default_user_template_id"), "1")
        with elevate():
            row = await Params.filter(name="default_user_template_id").first()
            await row.update(value=original)
