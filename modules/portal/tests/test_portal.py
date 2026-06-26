"""
Tests for Portal module.

Covers:
- PortalAccess token generation, validation, expiration, and revocation
- ContactPortal portal_access_enabled field

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module portal -k test_portal
"""

from datetime import datetime, timedelta

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestPortalAccessToken(TestCase):
    """Test PortalAccess token generation, validation, revocation, and URL format."""

    async def _create_contact(self):
        """Helper to create a test contact."""
        Contact = get_model("Contact")
        return await Contact.create(name="Portal Test Contact")

    async def test_generate_token_creates_record(self):
        """Test that generate_token creates a PortalAccess record with correct fields."""
        PortalAccess = get_model("PortalAccess")
        contact = await self._create_contact()

        access = await PortalAccess.generate_token(
            model="SaleOrder",
            record_id=1,
            contact=contact,
            expires_days=30,
        )

        self.assertIsNotNone(access.id)
        self.assertIsNotNone(access.token)
        self.assertEqual(access.model, "SaleOrder")
        self.assertEqual(access.record_id, 1)
        self.assertTrue(access.is_active)

    async def test_generated_token_is_unique(self):
        """Test that two generate_token calls produce different tokens."""
        PortalAccess = get_model("PortalAccess")
        contact = await self._create_contact()

        access1 = await PortalAccess.generate_token(
            model="SaleOrder",
            record_id=1,
            contact=contact,
        )
        access2 = await PortalAccess.generate_token(
            model="SaleOrder",
            record_id=2,
            contact=contact,
        )

        self.assertNotEqual(access1.token, access2.token)

    async def test_token_expires_at_set_correctly(self):
        """Test that expires_at is approximately now + expires_days."""
        PortalAccess = get_model("PortalAccess")
        contact = await self._create_contact()

        before = datetime.now()
        access = await PortalAccess.generate_token(
            model="SaleOrder",
            record_id=1,
            contact=contact,
            expires_days=7,
        )
        after = datetime.now()

        self.assertIsNotNone(access.expires_at)
        expected_min = before + timedelta(days=7)
        expected_max = after + timedelta(days=7)
        self.assertGreaterEqual(access.expires_at, expected_min)
        self.assertLessEqual(access.expires_at, expected_max)

    async def test_no_expiry_when_expires_days_is_none(self):
        """Test that expires_at is None when expires_days is None."""
        PortalAccess = get_model("PortalAccess")
        contact = await self._create_contact()

        access = await PortalAccess.generate_token(
            model="SaleOrder",
            record_id=1,
            contact=contact,
            expires_days=None,
        )

        self.assertIsNone(access.expires_at)

    async def test_validate_token_returns_record(self):
        """Test that validate_token returns the PortalAccess record for a valid token."""
        PortalAccess = get_model("PortalAccess")
        contact = await self._create_contact()

        access = await PortalAccess.generate_token(
            model="SaleOrder",
            record_id=1,
            contact=contact,
            expires_days=30,
        )

        validated = await PortalAccess.validate_token(access.token)
        self.assertIsNotNone(validated)
        self.assertEqual(validated.id, access.id)

    async def test_validate_token_increments_access_count(self):
        """Test that each validate_token call increments access_count."""
        PortalAccess = get_model("PortalAccess")
        contact = await self._create_contact()

        access = await PortalAccess.generate_token(
            model="SaleOrder",
            record_id=1,
            contact=contact,
        )
        self.assertEqual(access.access_count, 0)

        validated = await PortalAccess.validate_token(access.token)
        self.assertEqual(validated.access_count, 1)

        validated2 = await PortalAccess.validate_token(access.token)
        self.assertEqual(validated2.access_count, 2)

    async def test_validate_token_updates_last_accessed(self):
        """Test that validate_token sets last_accessed to approximately now."""
        PortalAccess = get_model("PortalAccess")
        contact = await self._create_contact()

        access = await PortalAccess.generate_token(
            model="SaleOrder",
            record_id=1,
            contact=contact,
        )
        self.assertIsNone(access.last_accessed)

        before = datetime.now()
        validated = await PortalAccess.validate_token(access.token)
        self.assertIsNotNone(validated.last_accessed)
        self.assertGreaterEqual(validated.last_accessed, before)

    async def test_validate_expired_token_returns_none(self):
        """Test that an expired token returns None on validation."""
        PortalAccess = get_model("PortalAccess")
        contact = await self._create_contact()

        access = await PortalAccess.generate_token(
            model="SaleOrder",
            record_id=1,
            contact=contact,
            expires_days=1,
        )
        # Manually set expires_at to the past
        await access.update(expires_at=datetime.now() - timedelta(hours=1))

        result = await PortalAccess.validate_token(access.token)
        self.assertIsNone(result)

    async def test_validate_revoked_token_returns_none(self):
        """Test that a revoked (is_active=False) token returns None."""
        PortalAccess = get_model("PortalAccess")
        contact = await self._create_contact()

        access = await PortalAccess.generate_token(
            model="SaleOrder",
            record_id=1,
            contact=contact,
        )
        await access.update(is_active=False)

        result = await PortalAccess.validate_token(access.token)
        self.assertIsNone(result)

    async def test_validate_nonexistent_token_returns_none(self):
        """Test that a nonexistent token returns None."""
        PortalAccess = get_model("PortalAccess")

        result = await PortalAccess.validate_token("nonexistent-token-xyz-12345")
        self.assertIsNone(result)

    async def test_revoke_sets_inactive(self):
        """Test that revoke() sets is_active to False."""
        PortalAccess = get_model("PortalAccess")
        contact = await self._create_contact()

        access = await PortalAccess.generate_token(
            model="SaleOrder",
            record_id=1,
            contact=contact,
        )
        self.assertTrue(access.is_active)

        await access.revoke()
        self.assertFalse(access.is_active)

    async def test_revoked_token_cannot_be_validated(self):
        """Test that after revoke(), validate_token returns None."""
        PortalAccess = get_model("PortalAccess")
        contact = await self._create_contact()

        access = await PortalAccess.generate_token(
            model="SaleOrder",
            record_id=1,
            contact=contact,
        )
        await access.revoke()

        result = await PortalAccess.validate_token(access.token)
        self.assertIsNone(result)

    async def test_get_portal_url_format(self):
        """Test that get_portal_url returns a URL containing the token."""
        PortalAccess = get_model("PortalAccess")
        contact = await self._create_contact()

        access = await PortalAccess.generate_token(
            model="SaleOrder",
            record_id=1,
            contact=contact,
        )

        url = access.get_portal_url()
        self.assertIn(access.token, url)
        self.assertIn("/portal/access/", url)

    async def test_generate_token_with_contact_id(self):
        """Test that generate_token works when passing contact as integer ID."""
        PortalAccess = get_model("PortalAccess")
        contact = await self._create_contact()

        access = await PortalAccess.generate_token(
            model="Invoice",
            record_id=42,
            contact=contact.id,
            expires_days=15,
        )

        self.assertIsNotNone(access.id)
        self.assertIsNotNone(access.token)
        self.assertEqual(access.model, "Invoice")
        self.assertEqual(access.record_id, 42)

    async def test_token_length_sufficient(self):
        """Test that generated tokens have sufficient length for security."""
        PortalAccess = get_model("PortalAccess")
        contact = await self._create_contact()

        access = await PortalAccess.generate_token(
            model="SaleOrder",
            record_id=1,
            contact=contact,
        )

        # secrets.token_urlsafe(48) produces ~64 characters
        self.assertGreater(len(access.token), 32)


class TestContactPortal(TestCase):
    """Test ContactPortal extension fields."""

    async def test_portal_access_disabled_by_default(self):
        """Test that portal_access_enabled defaults to False on new contacts."""
        Contact = get_model("Contact")

        contact = await Contact.create(name="Default Portal Test")
        self.assertFalse(contact.portal_access_enabled)

    async def test_portal_access_enabled(self):
        """Test that portal_access_enabled can be set to True."""
        Contact = get_model("Contact")

        contact = await Contact.create(
            name="Enabled Portal Test",
            portal_access_enabled=True,
        )
        self.assertTrue(contact.portal_access_enabled)
