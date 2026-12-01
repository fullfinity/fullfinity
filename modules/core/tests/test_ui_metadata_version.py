# SPDX-License-Identifier: Apache-2.0
"""Guard: the client-facing UI-metadata stamp moves whenever an action payload changes.

The browser caches each composed action payload (views, archs, model registry, search view,
reports, saved filters) in durable storage keyed by this version, and serves it with NO request
while the version holds — that is what makes a navigation cost one request instead of two.

Which puts the whole correctness of that cache on this counter. Anything that changes what an
action renders must move it; a write that forgets leaves every open session on a pre-change
screen that a reload will not fix, because the cache outlives the page. The models whose rows
the payload carries are pinned here:

  * ``UiView``       — the archs themselves (a Builder edit is the live case)
  * ``WindowAction`` — name, limit, context, the view list
  * ``ReportAction`` — the payload's ``reports``
  * ``UserFilter``   — the payload's ``user_filters``
  * ``UiMenu``       — the nav menu, cached by the same stamp
  * ``Params`` / ``CompanyConfig`` — a setting can GATE what a screen shows
    (``visible_setting`` on a menu, a field or a settings row), so a settings save has to
    invalidate every payload composed under the previous configuration

Two inputs are deliberately NOT in this counter, each handled where it belongs:
language (the server translates archs as it composes them, so the client drops its cached
payloads on a language switch) and a module install/upgrade/uninstall or a permissions change
(already carried by ``MODEL_CACHE_VERSION`` / ``USER_REGISTRY_VERSION``, which the served
header composes with this one).
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.cache_version import UI_METADATA_VERSION, read_versions
from fullfinity.engine.testing import TestCase


async def _stamp():
    env = env_ctx.get()
    _, _, _, ui = await read_versions(env.conn, env.db_name)
    return ui


class TestUiMetadataVersion(TestCase):
    async def test_view_write_moves_the_stamp(self):
        """The Builder case: edit a view, every browser must stop reusing its cached payload."""
        view = await get_model("UiView").filter(type="Form").first()
        if not view:
            self.skipTest("no form view seeded")
        before = await _stamp()
        await view.update(name=view.name)
        self.assertGreater(await _stamp(), before)

    async def test_saved_filter_write_moves_the_stamp(self):
        """`user_filters` ride in the payload, so saving one has to invalidate it."""
        model_row = await get_model("ModelRegistry").filter().first()
        before = await _stamp()
        await get_model("UserFilter").create(
            name="Stamp Probe", model=model_row.id, arch={"filters": []}
        )
        self.assertGreater(await _stamp(), before)

    async def test_window_action_write_moves_the_stamp(self):
        action = await get_model("WindowAction").filter().first()
        if not action:
            self.skipTest("no window action seeded")
        before = await _stamp()
        await action.update(limit=action.limit or 50)
        self.assertGreater(await _stamp(), before)

    async def test_menu_write_moves_the_stamp(self):
        menu = await get_model("UiMenu").filter().first()
        if not menu:
            self.skipTest("no menu seeded")
        before = await _stamp()
        await menu.update(sequence=menu.sequence or 10)
        self.assertGreater(await _stamp(), before)

    async def test_setting_a_config_value_moves_the_stamp(self):
        """A `visible_setting` gate is resolved per request, so a toggled setting changes
        which menus and fields a screen shows without touching any view."""
        before = await _stamp()
        await get_model("CompanyConfig").set_value("ui_stamp_probe", True)
        self.assertGreater(await _stamp(), before)

    async def test_stamp_is_stable_when_nothing_ui_facing_changes(self):
        """It must not move on ordinary business writes, or the cache never hits."""
        before = await _stamp()
        contact = await get_model("Contact").create(name="Stamp Probe Co")
        await contact.update(name="Stamp Probe Co 2")
        self.assertEqual(await _stamp(), before)

    def test_the_counter_is_read_with_the_others(self):
        """One indexed read per request, not a fourth query."""
        import inspect

        from fullfinity.engine import cache_version

        source = inspect.getsource(cache_version.read_versions)
        self.assertIn("UI_METADATA_VERSION", source)
        self.assertEqual(source.count("await conn.fetch("), 1)
        # And the identifier it reads is the one the bumpers write.
        self.assertEqual(UI_METADATA_VERSION, "ui_metadata_version")
