# SPDX-License-Identifier: Apache-2.0
"""Preferences — the signed-in person's own settings, and the boundary that keeps it safe.

Before this existed, everything about a user lived on the admin Users screen, so an ordinary
employee could not change their own timezone and a per-user integration had nowhere to be
connected from.

The security shape is the point of these tests. The obvious implementation — a record rule
letting a user write their own `User` row — is unsafe: `groups` is an ordinary writable field,
`field.groups` is enforced only by `Configuration.action_save` and not by the ORM, and a
view-level gate hides a widget without stopping an API call. So a user could POST themselves
into any group. Instead this is a transient model whose writable surface is exactly the fields
it declares, written to `env.user_id` and nowhere else — which is what the last two tests pin.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase


class PreferencesTest(TestCase):
    async def setUp(self):
        # The harness leaves `user_id` unset; these tests are entirely about acting AS a
        # signed-in person, so they stand one up and restore the context afterwards.
        self.env = env_ctx.get()
        self._orig_user_id = self.env.user_id
        self.me = (await get_model("User").create(
            name="Preferences Owner", email="prefs.owner@example.com", timezone="UTC"
        ))[0]
        self.env.user_id = self.me.id

    async def tearDown(self):
        self.env.user_id = self._orig_user_id

    async def _profile(self):
        UserProfile = get_model("UserProfile")
        defaults = await UserProfile._default_get({})
        return UserProfile(**defaults), defaults

    async def test_loads_the_signed_in_users_own_values(self):
        _, defaults = await self._profile()
        self.assertEqual(defaults.get("name"), self.me.name)
        self.assertEqual(defaults.get("email"), self.me.email)

    async def test_saving_writes_back_to_the_users_own_record(self):
        profile, _ = await self._profile()
        profile.name = "Renamed By Preferences"
        profile.timezone = "Europe/London"
        await profile.action_save()

        user = await get_model("User").filter(id=self.me.id).first()
        self.assertEqual(user.name, "Renamed By Preferences")
        self.assertEqual(user.timezone, "Europe/London")

    async def test_saving_closes_the_preferences_dialog(self):
        """Preferences opens as a wizard, and a wizard stays open after a plain notification
        (that is for wizards that produce several files in a row). Saving is finished work,
        so the result says `close` — otherwise the panel sits there with the changes still in
        it, reading as a save that never finished."""
        profile, _ = await self._profile()
        profile.timezone = "Europe/London"
        result = await profile.action_save()
        self.assertEqual(result["type"], "notify")
        self.assertIs(result.get("close"), True)

    async def test_group_membership_is_not_part_of_the_writable_surface(self):
        """The escalation this design exists to prevent: `groups` is not a declared field, so
        a payload naming it has nowhere to land."""
        UserProfile = get_model("UserProfile")
        self.assertNotIn("groups", UserProfile._fields)
        self.assertNotIn("active", UserProfile._fields)
        self.assertNotIn("hashed_password", UserProfile._fields)

    async def test_saving_cannot_be_pointed_at_another_user(self):
        """`action_save` resolves the target from the session, not from anything the caller
        supplies — so there is no field to aim it elsewhere."""
        other = await get_model("User").create(
            name="Someone Else", email="someone.else@example.com", timezone="UTC"
        )
        before = other[0].name

        profile, _ = await self._profile()
        profile.name = "Should Only Touch Me"
        await profile.action_save()

        unchanged = await get_model("User").filter(id=other[0].id).first()
        self.assertEqual(unchanged.name, before)
