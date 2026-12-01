# SPDX-License-Identifier: Apache-2.0
"""Menu visibility is DERIVED from access, not restated by hand.

A menu used to be shown on its `groups` alone, so a menu whose action opened a model the user
could not read rendered, and answered the click with a permission error. Two rules fix that,
both in `filter_menus_by_access`:

- a menu whose action opens a model is shown only to users who may READ that model, decided
  against the same merged, implied-group-flattened access the engine enforces with;
- a menu is visible only if it leads somewhere — it opens something itself, or a descendant
  that does. An app whose every screen is inaccessible disappears rather than opening onto
  nothing.

The settings screen is the same principle on a second surface: every app contributes one tab
to a form every internal user may open, so a tab is shown to the holders of its contributing
module's groups (`filter_settings_tabs_by_access`).

The gate for the authoring mistakes this makes silent is static: `check --only menus`.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.routes.main import (
    filter_menus_by_access,
    menu_action_models,
    readable_models_for,
)


class MenuAccessFixture(TestCase):
    """A three-level menu tree over a model only one staged group may read."""

    async def _stage(self):
        Group = get_model("Group")
        ModelAccess = get_model("ModelAccess")
        ModelRegistry = get_model("ModelRegistry")
        UiMenu = get_model("UiMenu")
        WindowAction = get_model("WindowAction")

        group = await Group.create(name="Menu Access Reader", identifier="menu_access_reader")
        contact_model = await ModelRegistry.filter(model="Contact").first()
        await ModelAccess.create(
            name="Menu Access Reader / Contact",
            model=contact_model,
            group=group,
            read_perm=True,
        )

        action = await WindowAction.create(
            name="Menu Access Contacts",
            identifier="menu_access_contact_action",
            model=contact_model,
            modes="List",
            module="core",
        )
        # A second action onto a TRANSIENT model — a settings form, a wizard. Never
        # persisted, never granted, never access-checked.
        transient_model = await ModelRegistry.filter(model="Configuration").first()
        transient = await WindowAction.create(
            name="Menu Access Settings",
            identifier="menu_access_settings_action",
            model=transient_model,
            modes="Form",
            module="core",
        )

        root = await UiMenu.create(name="Menu Access App", identifier="menu_access_root")
        leaf = await UiMenu.create(
            name="Menu Access Contacts",
            identifier="menu_access_leaf",
            parent=root[0].id,
            action=action[0].id,
        )
        settings = await UiMenu.create(
            name="Menu Access Setup",
            identifier="menu_access_settings",
            parent=root[0].id,
            action=transient[0].id,
        )
        return {
            "group": group[0],
            "root": root[0],
            "leaf": leaf[0],
            "settings": settings[0],
            "action": action[0],
        }

    async def _menus(self, identifiers):
        UiMenu = get_model("UiMenu")
        return await (
            UiMenu.filter(identifier__in=identifiers).prefetch_related("parent", "action", "groups").all()
        )

    async def _visible(self, menus, readable, group_ids=frozenset()):
        # Each case composes a different slice of the tree, while the real caller always
        # passes the whole of it — so drop the cached map rather than reuse one built for
        # another slice.
        from fullfinity.engine.ormcache import menu_cache

        menu_cache.invalidate(self.env.db_name)
        models = await menu_action_models(self.env.db_name, menus)
        return await filter_menus_by_access(menus, set(group_ids), {}, readable, models)


class TestMenuModelAccess(MenuAccessFixture):
    async def test_leaf_hidden_without_read_access(self):
        """The menu the permission error came from is simply not shown."""
        staged = await self._stage()
        menus = await self._menus(["menu_access_root", "menu_access_leaf"])

        visible = await self._visible(menus, readable=set())
        self.assertNotIn(staged["leaf"].id, visible)

        visible = await self._visible(menus, readable={"Contact"})
        self.assertIn(staged["leaf"].id, visible)

    async def test_parent_visible_only_through_a_visible_child(self):
        """A container menu is worth showing only for what it contains."""
        staged = await self._stage()
        menus = await self._menus(["menu_access_root", "menu_access_leaf"])

        self.assertNotIn(staged["root"].id, await self._visible(menus, readable=set()))
        self.assertIn(staged["root"].id, await self._visible(menus, readable={"Contact"}))

    async def test_parent_with_its_own_action_survives(self):
        """A menu that opens something needs no children to justify itself."""
        staged = await self._stage()
        await staged["root"].update(action=staged["action"].id)
        menus = await self._menus(["menu_access_root", "menu_access_leaf"])

        visible = await self._visible(menus, readable={"Contact"})
        self.assertIn(staged["root"].id, visible)

    async def test_menu_onto_a_transient_model_is_unaffected(self):
        """A settings form or wizard carries no grant by design, so it is not judged by one.

        This is every app's Setup menu: gating it on a grant that must not exist would hide
        the settings of every installed app from everybody.
        """
        staged = await self._stage()
        menus = await self._menus(["menu_access_root", "menu_access_settings"])

        models = await menu_action_models(self.env.db_name, menus)
        self.assertNotIn(staged["settings"].id, models, "a transient model is not access-checked")

        visible = await self._visible(menus, readable=set())
        self.assertIn(staged["settings"].id, visible)
        self.assertIn(staged["root"].id, visible, "its ancestor comes with it")

    async def test_menu_whose_action_is_gone_is_hidden(self):
        """A menu left pointing at a deleted action is a dead click, not an entry point."""
        staged = await self._stage()
        await get_model("WindowAction").delete([staged["action"]])
        menus = await self._menus(["menu_access_root", "menu_access_leaf"])

        visible = await self._visible(menus, readable={"Contact"})
        self.assertNotIn(staged["leaf"].id, visible)
        self.assertNotIn(staged["root"].id, visible)

    async def test_group_gate_still_applies_on_top(self):
        """Read access does not override an explicit `groups` — both must hold."""
        staged = await self._stage()
        await staged["leaf"].update(groups=[["link", [staged["group"].id]]])
        menus = await self._menus(["menu_access_root", "menu_access_leaf"])

        self.assertNotIn(staged["leaf"].id, await self._visible(menus, readable={"Contact"}))
        visible = await self._visible(menus, readable={"Contact"}, group_ids={staged["group"].id})
        self.assertIn(staged["leaf"].id, visible)

    async def test_a_group_on_a_parent_hides_its_subtree(self):
        """Downward inheritance survives the switch to building the set upward."""
        staged = await self._stage()
        await staged["root"].update(groups=[["link", [staged["group"].id]]])
        menus = await self._menus(["menu_access_root", "menu_access_leaf"])

        visible = await self._visible(menus, readable={"Contact"})
        self.assertNotIn(staged["leaf"].id, visible)
        self.assertNotIn(staged["root"].id, visible)


class TestReadableModelsSource(MenuAccessFixture):
    async def test_readable_models_come_from_the_enforced_registry(self):
        """Visibility and enforcement read the SAME list, so they cannot disagree.

        Including the part that surprises: a `ModelAccess` with no group grants nothing at
        runtime — the access registry merges grants by the groups a user holds, and a
        group-less row belongs to none of them. Menu visibility follows that, deliberately:
        treating it as a global grant would put the menu back on screen in front of the same
        permission error this change removes.
        """
        Contact = get_model("Contact")
        ModelAccess = get_model("ModelAccess")
        ModelRegistry = get_model("ModelRegistry")
        User = get_model("User")
        Company = get_model("Company")
        Group = get_model("Group")

        group = await Group.create(name="Menu Access Nothing", identifier="menu_access_nothing")
        contact_model = await ModelRegistry.filter(model="Contact").first()
        await ModelAccess.create(
            name="Menu Access / Contact (global)",
            model=contact_model,
            read_perm=True,
        )
        # Public is the minimal answer to the mandatory User Type category — it grants
        # website pages and languages, and notably not Contact, which is what this asserts.
        public = await Group.filter(identifier="core_public").first()
        await User.create(
            name="role:menu_access_nothing",
            email="role_menu_access_nothing@test.fullfinity",
            state="Activated",
            default_company=await Company.filter().first(),
            groups=[["link", [group[0].id, public.id]]],
        )

        async with self.act_as_role("menu_access_nothing"):
            registry = self.env.user_registry.get(self.env.user_id) or {}
            readable = readable_models_for(registry)
            self.assertNotIn("Contact", readable)
            self.assertFalse(
                Contact.probe_access("read"),
                "a group-less grant is not enforced either — the two must agree",
            )


class TestAdminReach(MenuAccessFixture):
    async def test_a_module_group_reaches_the_administrator_only_when_implied(self):
        """A database links its administrator to ONE group; a module installed later grants
        nothing on its own. `core_admin.implied_groups` is what carries the module's rights to
        them — which is why a module that omits the link ships invisible to whoever installs
        it, and why the static gate checks for it.
        """
        Group = get_model("Group")
        ModelAccess = get_model("ModelAccess")
        ModelRegistry = get_model("ModelRegistry")
        UiMenu = get_model("UiMenu")
        WindowAction = get_model("WindowAction")

        # A model the administrator cannot already read — chosen against the live registry
        # rather than named, so the test keeps testing the mechanism as grants move around.
        async with self.act_as_role("core_admin"):
            admin_readable = readable_models_for(self.env.user_registry.get(self.env.user_id) or {})
        candidates = await ModelRegistry.filter(is_transient=False, is_through_table=False).all()
        target = next((m for m in candidates if m.model not in admin_readable), None)
        if target is None:
            self.skipTest("no model outside the administrator's reach to test with")

        group = await Group.create(name="Menu Admin Reach", identifier="menu_admin_reach")
        await ModelAccess.create(
            name="Menu Admin Reach / target",
            model=target,
            group=group,
            read_perm=True,
        )
        action = await WindowAction.create(
            name="Menu Admin Reach",
            identifier="menu_admin_reach_action",
            model=target,
            modes="List",
            module="core",
        )
        root = await UiMenu.create(name="Menu Admin Reach App", identifier="menu_admin_reach_root")
        leaf = await UiMenu.create(
            name="Menu Admin Reach Records",
            identifier="menu_admin_reach_leaf",
            parent=root[0].id,
            action=action[0].id,
        )
        menus = await self._menus(["menu_admin_reach_root", "menu_admin_reach_leaf"])

        async def visible_to_admin():
            async with self.act_as_role("core_admin"):
                registry = self.env.user_registry.get(self.env.user_id) or {}
                visible = await self._visible(
                    menus,
                    readable=readable_models_for(registry),
                    group_ids=set(registry.get("group_ids", [])),
                )
                return leaf[0].id in visible

        self.assertFalse(
            await visible_to_admin(),
            "an unlinked module group leaves its menus out of the administrator's reach",
        )

        admin_group = await Group.filter(identifier="core_admin").first()
        await admin_group.update(implied_groups=[["link", [group[0].id]]])

        self.assertTrue(
            await visible_to_admin(),
            "linking the module's group into core_admin is what makes its menus appear",
        )


class TestActionModelsOfASlice(MenuAccessFixture):
    async def test_a_slice_composed_first_does_not_hide_the_rest_of_the_tree(self):
        """The action-model map is cached for the database. It was the map of whatever menus
        the first caller passed, so composing a slice (as these tests do) left every OTHER
        menu reading as "opens no model" — shown to everyone. CI's role crawl, running after
        this file in its shard, then saw every app's menus offered to every role."""
        from fullfinity.engine.ormcache import menu_cache

        UiMenu = get_model("UiMenu")
        everything = await UiMenu.filter().prefetch_related("parent", "action", "groups").all()
        opening_a_model = [m for m in everything if m.action and m.action.model_id]
        self.assertGreater(len(opening_a_model), 2, "the install has menus that open models")

        menu_cache.invalidate(self.env.db_name)
        expected = await menu_action_models(self.env.db_name, everything)

        menu_cache.invalidate(self.env.db_name)
        await menu_action_models(self.env.db_name, opening_a_model[:2])
        self.assertEqual(await menu_action_models(self.env.db_name, everything), expected)


class TestMenuCompositionCost(MenuAccessFixture):
    async def test_no_per_menu_queries(self):
        """Menu composition runs on every load — its cost must not scale with the tree."""
        from fullfinity.engine.ormcache import menu_cache

        UiMenu = get_model("UiMenu")
        WindowAction = get_model("WindowAction")
        ModelRegistry = get_model("ModelRegistry")

        contact_model = await ModelRegistry.filter(model="Contact").first()
        action = await WindowAction.create(
            name="Menu Cost Action",
            identifier="menu_cost_action",
            model=contact_model,
            modes="List",
            module="core",
        )
        root = await UiMenu.create(name="Menu Cost App", identifier="menu_cost_root")
        identifiers = ["menu_cost_root"]
        for index in range(30):
            identifier = f"menu_cost_leaf_{index}"
            identifiers.append(identifier)
            await UiMenu.create(
                name=f"Menu Cost {index}",
                identifier=identifier,
                parent=root[0].id,
                action=action[0].id,
            )

        menus = await self._menus(identifiers)
        menu_cache.invalidate(self.env.db_name)

        async with self.count_queries() as queries:
            models = await menu_action_models(self.env.db_name, menus)
            await filter_menus_by_access(menus, set(), {}, {"Contact"}, models)

        self.assertEqual(len(models), 30, "every leaf resolved its model")
        self.assertLessEqual(
            len(queries),
            3,
            f"filtering 31 menus issued {len(queries)} queries — one per menu is the regression "
            f"this pins:\n" + "\n".join(queries),
        )


class TestSettingsTabAccess(TestCase):
    """A settings tab belongs to the module that contributed it."""

    TAB = "menu_tab_test"
    MODULE = "menu_tab_test_module"

    async def _stage_tab(self):
        Group = get_model("Group")
        UiView = get_model("UiView")

        group = await Group.create(
            name="Settings Tab Test",
            identifier="settings_tab_test_group",
            module=self.MODULE,
        )
        base = await UiView.filter(identifier="configuration_form_view").first()
        self.assertIsNotNone(base, "the settings form must exist")
        await UiView.create(
            name="Configuration Form — Settings Tab Test",
            identifier="configuration_form_view_settings_tab_test",
            inherited_view=base.id,
            type="Form",
            model="Configuration",
            module=self.MODULE,
            arch={
                "operations": [
                    {
                        "action": "add",
                        "target": {"type": "pageTabs"},
                        "position": "inside",
                        "value": {
                            "type": "tab",
                            "name": self.TAB,
                            "title": "Tab Test",
                            "anchor": "menu_tab_test",
                            "properties": {"icon": "Settings"},
                            "content": [],
                        },
                    }
                ]
            },
        )
        return group[0]

    def _arch(self):
        return [
            {
                "type": "pageTabs",
                "content": [
                    {"type": "tab", "name": self.TAB, "title": "Tab Test", "content": []},
                    {"type": "tab", "name": "general", "title": "General", "content": []},
                ],
            }
        ]

    async def _tabs_for(self, role_group):
        from fullfinity.engine.action_builder import filter_settings_tabs_by_access
        from fullfinity.engine.ormcache import view_cache

        view_cache.invalidate(self.env.db_name)
        arch = self._arch()
        async with self.act_as_role(role_group):
            await filter_settings_tabs_by_access(arch)
        return [tab["name"] for tab in arch[0]["content"]]

    async def test_tab_hidden_from_users_without_the_module_group(self):
        await self._stage_tab()
        self.assertNotIn(self.TAB, await self._tabs_for("core_user"))

    async def test_tab_shown_to_users_holding_the_module_group(self):
        await self._stage_tab()
        self.assertIn(self.TAB, await self._tabs_for("settings_tab_test_group"))

    async def test_a_tab_nobody_contributed_is_left_alone(self):
        """The base form's own tabs have no contributing module to derive from."""
        await self._stage_tab()
        self.assertIn("general", await self._tabs_for("core_user"))
