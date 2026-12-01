# SPDX-License-Identifier: Apache-2.0
"""
Permission-refresh fan-out: a change to a user's groups, a group's membership/implied
groups, an access right, or a record rule must refresh EXACTLY the affected users' tabs —
and a no-op re-save must refresh no one.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k permission_refresh
"""

from unittest.mock import AsyncMock, patch

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class PermissionRefreshBase(TestCase):
    async def _make_user(self, email):
        User = get_model("User")
        Company = get_model("Company")
        company = await Company.filter().first()
        return await User.create(
            name="Perm Test User",
            email=email,
            default_company=company,
            state="Activated",
        )

    async def _group_ids(self, user_id):
        FkUserGroup = get_model("FkUserGroup")
        links = await FkUserGroup.filter(user__id__eq=user_id).all()
        return {link.group_id for link in links}


class TestUserGroupRefreshGate(PermissionRefreshBase):
    async def test_noop_group_resave_does_not_refresh(self):
        """Re-saving a user with the identical (materialized) group set refreshes no one."""
        Group = get_model("Group")
        user = await self._make_user("perm_noop@example.com")

        # Establish a real group set first (core_admin implies children, so this also
        # materializes implied rows — the re-save must still be seen as a no-op).
        admin = await Group.filter(identifier__eq="core_admin").first()
        await user.update(groups=[["link", admin.id]])
        current = list(await self._group_ids(user.id))
        self.assertTrue(current)

        with patch(
            "fullfinity.modules.core.models.user.refresh_permissions", new=AsyncMock()
        ) as mock:
            # Replace the group set with exactly what it already is → no effective change.
            await user.update(groups=[["set", current]])
            mock.assert_not_called()

    async def test_real_group_change_refreshes_only_that_user(self):
        """Adding a genuinely new group refreshes exactly that one user."""
        Group = get_model("Group")
        user = await self._make_user("perm_change@example.com")
        current = set(await self._group_ids(user.id))

        # A group the user does NOT already hold (directly or via implication).
        extra = await Group.filter().exclude(id__in=list(current)).first()
        self.assertIsNotNone(extra, "need a group the user doesn't hold")

        with patch(
            "fullfinity.modules.core.models.user.refresh_permissions", new=AsyncMock()
        ) as mock:
            await user.update(groups=[["set", list(current) + [extra.id]]])
            mock.assert_called_once()
            self.assertEqual(mock.call_args.kwargs.get("user_ids"), [user.id])


class TestRegistryFieldRefresh(PermissionRefreshBase):
    """A User column the access registry snapshots must invalidate it when written.

    /api/load_profile serves name/email/image/active/timezone/language straight out of that
    cache and never re-reads the row, so a write that skips the refresh leaves the app on the
    old value until the worker restarts. That is exactly how picking a new language in
    Preferences did nothing until the server was restarted.
    """

    async def test_language_change_lands_in_the_registry(self):
        """End-to-end: after the write, the cached entry carries the NEW language code."""
        Language = get_model("Language")
        user = await self._make_user("perm_language@example.com")

        # Seeded languages ship disabled (`active=False`) until an admin enables one, so the
        # lookup has to reach past the archived filter.
        arabic = await Language.filter(code__eq="ar").include_archived().first()
        self.assertIsNotNone(arabic, "core seeds an Arabic language record")

        env = type(self).env
        self.assertNotEqual(env.user_registry[user.id]["language"], "ar")

        await user.update(language=arabic.id)

        # No rebuild by hand — the write is what has to have refreshed the registry.
        self.assertEqual(env.user_registry[user.id]["language"], "ar")

    async def test_registry_field_write_refreshes_only_that_user(self):
        user = await self._make_user("perm_registry_field@example.com")

        for field, value in (("timezone", "Europe/Paris"), ("name", "Renamed")):
            with patch(
                "fullfinity.modules.core.models.user.refresh_permissions", new=AsyncMock()
            ) as mock:
                await user.update(**{field: value})
                mock.assert_called_once()
                self.assertEqual(mock.call_args.kwargs.get("user_ids"), [user.id])

    async def test_non_registry_field_write_does_not_refresh(self):
        """A refresh re-fetches the profile in every one of that user's tabs — a column the
        registry doesn't carry must not pay for it."""
        user = await self._make_user("perm_offregistry@example.com")

        with patch(
            "fullfinity.modules.core.models.user.refresh_permissions", new=AsyncMock()
        ) as mock:
            await user.update(signature="Regards,")
            mock.assert_not_called()

    async def test_groups_and_companies_refresh_once(self):
        """A save touching both group and company scope refreshes the user a single time."""
        Group = get_model("Group")
        Company = get_model("Company")
        user = await self._make_user("perm_combined@example.com")

        current = set(await self._group_ids(user.id))
        extra = await Group.filter().exclude(id__in=list(current)).first()
        self.assertIsNotNone(extra, "need a group the user doesn't hold")
        company = await Company.filter().first()

        with patch(
            "fullfinity.modules.core.models.user.refresh_permissions", new=AsyncMock()
        ) as mock:
            await user.update(
                groups=[["set", list(current) + [extra.id]]],
                allowed_companies=[["link", company.id]],
            )
            mock.assert_called_once()
            self.assertEqual(mock.call_args.kwargs.get("user_ids"), [user.id])


class TestGroupMembershipRefresh(PermissionRefreshBase):
    async def test_group_membership_change_targets_holders(self):
        """Changing a group's users refreshes the union of old + new holders, not everyone."""
        Group = get_model("Group")
        user = await self._make_user("perm_group_member@example.com")
        group = await Group.create(name="Perm Scratch Group", category="Test")

        with patch(
            "fullfinity.modules.core.models.group.refresh_permissions", new=AsyncMock()
        ) as mock:
            await group.update(users=[["link", user.id]])
            mock.assert_called_once()
            self.assertEqual(mock.call_args.kwargs.get("user_ids"), {user.id})


class TestAccessRightRefresh(PermissionRefreshBase):
    async def test_access_right_lifecycle_targets_group_holders(self):
        """Create/update/delete of an access right each refresh the holders of its group."""
        Group = get_model("Group")
        ModelRegistry = get_model("ModelRegistry")
        ModelAccess = get_model("ModelAccess")

        group = await Group.create(name="Perm ACL Group", category="Test")
        model = await ModelRegistry.filter().first()

        with patch(
            "fullfinity.modules.core.models.model_access.refresh_permissions", new=AsyncMock()
        ) as mock:
            acl = await ModelAccess.create(
                name="perm_test_acl", model=model, group=group, read_perm=True
            )
            self.assertEqual(mock.call_args.kwargs.get("group_ids"), [group.id])

            mock.reset_mock()
            await acl.update(write_perm=True)
            self.assertEqual(mock.call_args.kwargs.get("group_ids"), [group.id])

            mock.reset_mock()
            await acl.delete()
            self.assertEqual(mock.call_args.kwargs.get("group_ids"), [group.id])


class TestRecordRuleRefresh(PermissionRefreshBase):
    async def test_scoped_rule_targets_group_holders(self):
        Group = get_model("Group")
        RecordRule = get_model("RecordRule")
        group = await Group.create(name="Perm Rule Group", category="Test")

        with patch(
            "fullfinity.modules.core.models.record_rule.refresh_permissions", new=AsyncMock()
        ) as mock:
            await RecordRule.create(
                name="perm_scoped_rule", model="User", groups=[["link", group.id]]
            )
            mock.assert_called_once()
            self.assertEqual(mock.call_args.kwargs.get("group_ids"), [group.id])

    async def test_global_rule_broadcasts(self):
        """A record rule with no groups applies to everyone → broadcast, not a targeted push."""
        RecordRule = get_model("RecordRule")

        with patch(
            "fullfinity.modules.core.models.record_rule.refresh_permissions", new=AsyncMock()
        ) as mock:
            await RecordRule.create(name="perm_global_rule", model="User")
            mock.assert_called_once()
            self.assertTrue(mock.call_args.kwargs.get("broadcast"))
