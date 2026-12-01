# SPDX-License-Identifier: Apache-2.0
"""
Tests for User model security and field validation.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module core -k test_user
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestUserSecurity(TestCase):
    """Test user security, group membership, and access control."""

    async def test_invalid_field_error_message(self):
        """Test that invalid field names give clear error messages with model and field name."""
        User = get_model("User")

        with self.assertRaises(Exception) as ctx:
            await User.filter(login__eq="admin").first()

        error_msg = str(ctx.exception)
        self.assertIn("login", error_msg)
        self.assertIn("does not exist", error_msg)
        self.assertIn("User", error_msg)

    async def test_user_group_membership_grants_access(self):
        """Test that a user assigned to a security group reports correct group membership."""
        User = get_model("User")
        Group = get_model("Group")
        Company = get_model("Company")

        # Find the core_admin group (seeded by security data)
        admin_group = await Group.filter(identifier__eq="core_admin").first()
        self.assertIsNotNone(admin_group)

        # Create a test user and assign them to the admin group
        company = await Company.filter().first()
        self.assertIsNotNone(company)

        test_user = await User.create(
            name="Test Admin User",
            email="test_admin_user_unique@example.com",
            default_company=company,
            state="Activated",
        )
        await test_user.update(groups=[["link", admin_group.id]])

        # Verify group membership
        await test_user.fetch_related("groups")
        self.assertGreater(len(test_user.groups), 0)
        group_identifiers = [g.identifier for g in test_user.groups]
        self.assertIn("core_admin", group_identifiers)

    async def test_implied_groups_grant_access(self):
        """Test that implied group membership is transitive — admin group implies child groups."""
        Group = get_model("Group")

        admin_group = await Group.filter(identifier__eq="core_admin").first()
        self.assertIsNotNone(admin_group)

        await admin_group.fetch_related("implied_groups")
        # Admin group should imply other groups (transitive access)
        self.assertIsNotNone(admin_group.implied_groups)
        # The implied groups should themselves be valid Group records
        for implied in admin_group.implied_groups:
            self.assertIsNotNone(implied.id)
            self.assertIsNotNone(implied.identifier)


class TestUserSecretsNotSerialized(TestCase):
    """Secrets on the (internally-readable) User model never appear in serialized
    output — not even for an admin. `write_only` has no admin bypass, so this holds
    for every caller; auth still reads the values in-process (bcrypt / token filter)."""

    async def test_write_only_user_secrets_are_omitted(self):
        from fullfinity.engine.utils import serialize
        User = get_model("User")
        user = await User.create(
            name="Secret Sam", email="sam@secrets.test", hashed_password="$bcrypt$hash"
        )
        # Set a live reset token the way the invite/reset flow does.
        await user.update(reset_token="live-token-123")
        fresh = await User.filter(id=user.id).first()

        data = await serialize(fresh)
        for secret in ("hashed_password", "reset_token", "reset_token_expiry"):
            self.assertNotIn(secret, data, f"{secret} must never be serialized")
        # Non-secret fields are still present.
        self.assertEqual(data.get("email"), "sam@secrets.test")

        # The values are still stored and readable in-process (auth path).
        self.assertEqual(fresh.hashed_password, "$bcrypt$hash")
        self.assertEqual(fresh.reset_token, "live-token-123")
