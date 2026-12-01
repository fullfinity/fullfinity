# SPDX-License-Identifier: Apache-2.0
"""New users get their groups from a template, and self-registration is gated.

Two things used to be true at once: `/auth/signup` ignored the `allow_signup` setting
entirely, and a user created with no groups got none — so the endpoint was open and minted
accounts that could log in but reach nothing. Groups now come from a template an admin
controls, and self-registration is only ever allowed to mint a PORTAL account.

Also the fixture for the `narrow_default_user_template` data migration (ledger id 17):
the template shipped granting core_admin back when nothing read it, so an existing database
must be re-pointed at core_internal before the prefill starts using it.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, get_param
from fullfinity.modules.core.migrations import narrow_default_user_template


class TestDefaultUserTemplate(TestCase):
    async def test_template_ships_without_admin(self):
        """A fresh install's Default User Template must not grant administrator access."""
        User = get_model("User")

        template = await User.filter(identifier="core_default_user").include_archived().first()
        self.assertIsNotNone(template, "core_default_user template is missing")

        await template.fetch_related("groups")
        identifiers = {group.identifier for group in (template.groups or [])}
        self.assertNotIn(
            "core_admin",
            identifiers,
            "the Default User Template grants core_admin — every new user would be an admin",
        )
        self.assertIn("core_internal", identifiers)

    async def _template_group_ids(self):
        User = get_model("User")
        template = await User.filter(identifier="core_default_user").include_archived().first()
        await template.fetch_related("groups")
        return {group.id for group in (template.groups or [])}

    async def test_new_user_form_prefills_from_template(self):
        """The New User form starts from the template rather than from nothing.

        Asserted through Model.new — the path that actually builds a new record for the
        form — not the _default_get classmethod, which runs first and best-effort and
        can't evaluate an instance-bound default.
        """
        User = get_model("User")
        expected = await self._template_group_ids()

        instance = await User.new({})
        prefilled = instance._data.get("groups") or []
        self.assertTrue(prefilled, "New User form prefills no groups at all")
        self.assertEqual({group.id for group in prefilled}, expected)

    async def test_form_payload_with_empty_groups_still_defaults(self):
        """The real form posts every field in the view, so groups arrives as [].

        That empty list must not count as "the user cleared this" on a record that doesn't
        exist yet — otherwise the form suppresses its own default and prefills nothing,
        which is exactly what happened in the running app while the model-layer test
        (which called new({}) with no payload) stayed green.
        """
        User = get_model("User")
        expected = await self._template_group_ids()

        instance = await User.new({"name": "", "groups": []}, True, ctx={})
        prefilled = instance._data.get("groups") or []
        self.assertEqual(
            {group.id for group in prefilled},
            expected,
            "an empty groups list in the new-record payload suppressed the default",
        )

    async def test_clearing_groups_on_a_saved_user_is_respected(self):
        """The other side of it: on an existing record, empty means empty."""
        User = get_model("User")

        user = await User.create(
            name="Clear Groups User",
            email="clear-groups@example.com",
            timezone="UTC",
            hashed_password="x",
        )
        user = user[0] if not hasattr(user, "id") else user

        instance = await User.new({"id": user.id, "groups": []}, True, ctx={})
        self.assertFalse(
            instance._data.get("groups"),
            "deliberately clearing groups on a saved user re-applied the default",
        )

    async def test_created_user_actually_gets_the_template_groups(self):
        """And it survives the save — a default in the wrong shape is dropped silently."""
        User = get_model("User")
        expected = await self._template_group_ids()

        user = await User.create(
            name="Template Groups User",
            email="template-groups@example.com",
            timezone="UTC",
            hashed_password="x",
        )
        user = user[0] if not hasattr(user, "id") else user
        await user.fetch_related("groups")

        self.assertEqual(
            {group.id for group in (user.groups or [])},
            expected,
            "a user created without explicit groups did not receive the template's groups",
        )

    async def test_created_user_is_not_an_administrator(self):
        """The guard that matters: a programmatic create must not mint an admin."""
        User = get_model("User")

        user = await User.create(
            name="Not An Admin",
            email="not-an-admin@example.com",
            timezone="UTC",
            hashed_password="x",
        )
        user = user[0] if not hasattr(user, "id") else user
        await user.fetch_related("groups")
        identifiers = {group.identifier for group in (user.groups or [])}

        self.assertNotIn("core_admin", identifiers, "a plain User.create() produced an administrator")
        self.assertNotIn("core_access_management", identifiers)

    async def test_explicit_groups_still_win(self):
        """The default is a starting point, not an override."""
        User = get_model("User")
        Group = get_model("Group")
        portal = await Group.filter(identifier="core_portal").first()

        user = await User.create(
            name="Explicit Groups User",
            email="explicit-groups@example.com",
            timezone="UTC",
            hashed_password="x",
            groups=[["link", [portal.id]]],
        )
        user = user[0] if not hasattr(user, "id") else user
        await user.fetch_related("groups")

        self.assertEqual({g.identifier for g in (user.groups or [])}, {"core_portal"})

    async def test_migration_narrows_an_admin_granting_template(self):
        """Fixture for ledger id 17 — an existing DB's admin template is re-pointed."""
        User = get_model("User")
        Group = get_model("Group")
        env = self.env

        template = await User.filter(identifier="core_default_user").include_archived().first()
        admin_group = await Group.filter(identifier="core_admin").first()

        # Put the template back in its old (pre-migration) shape. Granting
        # `core_admin` also materialises the groups it implies
        # (core_access_management, core_multi_company, and core_internal beneath
        # them) — `sync_implied_groups` runs on save — so assert the grant landed
        # rather than that it is the only group, which it can never be.
        await template.update(groups=[["set", [admin_group.id]]])
        await template.fetch_related("groups")
        self.assertIn("core_admin", {g.identifier for g in template.groups})

        await narrow_default_user_template(env)

        template = await User.filter(identifier="core_default_user").include_archived().first()
        await template.fetch_related("groups")
        identifiers = {group.identifier for group in (template.groups or [])}
        # The migration's contract is "drop administrative access, re-point at
        # core_internal" — not "end up with exactly one row". Which groups accompany
        # core_internal depends on the implied-group closure, and that grows with the
        # modules installed, so an equality assertion here passes on a core-only
        # install and fails on a full one.
        self.assertIn("core_internal", identifiers, "migration did not re-point the template")
        self.assertNotIn(
            "core_admin", identifiers,
            "migration left the template granting administrator access",
        )
        for administrative in ("core_access_management", "core_multi_company"):
            self.assertNotIn(
                administrative, identifiers,
                f"migration left the template granting {administrative}",
            )

    async def test_migration_leaves_a_customised_template_alone(self):
        """An install that already tailored the template keeps its own choice."""
        User = get_model("User")
        Group = get_model("Group")
        env = self.env

        template = await User.filter(identifier="core_default_user").include_archived().first()
        portal = await Group.filter(identifier="core_portal").first()
        await template.update(groups=[["set", [portal.id]]])

        await narrow_default_user_template(env)

        template = await User.filter(identifier="core_default_user").include_archived().first()
        await template.fetch_related("groups")
        identifiers = {group.identifier for group in (template.groups or [])}
        self.assertEqual(identifiers, {"core_portal"}, "migration overwrote a customised template")


class TestSignupGrantsPortalOnly(TestCase):
    async def test_portal_template_param_resolves(self):
        """The signup path reads the portal template — it must exist and be portal-only."""
        User = get_model("User")

        template_id = await get_param("default_portal_user_id")
        self.assertIsNotNone(template_id, "default_portal_user_id param is not registered")

        template = await User.filter(id=int(template_id)).include_archived().first()
        self.assertIsNotNone(template, "portal user template is missing")

        await template.fetch_related("groups")
        identifiers = {group.identifier for group in (template.groups or [])}
        self.assertEqual(
            identifiers,
            {"core_portal"},
            f"self-registration would grant {identifiers} — it may only ever mint a portal user",
        )
        self.assertNotIn("core_internal", identifiers)
        self.assertNotIn("core_admin", identifiers)

    async def test_signup_is_disabled_by_default(self):
        """allow_signup ships off, and the endpoint must honour it (it used to ignore it)."""
        Configuration = get_model("Configuration")

        self.assertFalse(
            await Configuration.get_config("allow_signup"),
            "self-registration is enabled out of the box",
        )
