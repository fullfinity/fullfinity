# SPDX-License-Identifier: Apache-2.0
"""The "View Online" link outbound mail carries.

Core resolves one portal link per send by asking `Message._resolve_portal_link()`; the
portal answers it with a magic-link token so the customer can open the live document
without an account. These pin both halves: which messages earn a link, and that resending
hands back the same URL instead of minting a fresh one every time.

They live in `sales` rather than `portal` because the behaviour only exists where a real
portal-published document does — `sales` depends on both `portal` and `invoicing`, so its
graph has a `SaleOrder`, its `PortalAction`, and a usable `Contact`.

Run with:
    ./fullfinity-server -c config.yaml test --module sales -k test_portal_email_link
"""

from datetime import datetime, timedelta

from fullfinity.engine.base import get_model
from fullfinity.engine.middleware import set_param
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import utc_now

BASE_URL = "https://erp.example.com"


class PortalLinkTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Contact = get_model("Contact")
        cls.customer = await Contact.create(
            name="Portal Link Customer", entity_type="Company", is_customer=True
        )
        cls.other_customer = await Contact.create(
            name="Portal Link Customer B", entity_type="Company", is_customer=True
        )

    async def _message(self, **vals):
        """An outbound email Message anchored to a record, as the composer creates it."""
        defaults = dict(
            content="<p>Body</p>",
            name="Subject",
            delivery_channel="Email",
            direction="Outbound",
            message_type="Message",
            recipients='["link@example.com"]',
            send_state="Queued",
        )
        defaults.update(vals)
        return (await get_model("Message").create(**defaults))[0]

    async def _set_base_url(self, value):
        """Pin the install's public URL the way a live server does — the `base_url` Param.

        Not the `BASE_URL` config key: that is a per-*server* file, so nothing sets it on a
        stock install, and reading it instead of the Param is exactly why the link went
        missing from every quote and invoice. Writing the Param here keeps the test on the
        resolution path a real send takes.
        """
        await set_param("base_url", value)


class TestWhichMessagesEarnALink(PortalLinkTestBase):
    async def test_an_unanchored_message_gets_no_link(self):
        """A password reset is about no record at all — there is nothing to link to."""
        msg = await self._message()
        self.assertIsNone(await msg._resolve_portal_link())

    async def test_a_model_not_published_to_the_portal_gets_no_link(self):
        """Only models a module published via PortalAction are reachable by a customer."""
        msg = await self._message(model="Company", document=1)
        self.assertIsNone(await msg._resolve_portal_link())

    async def test_a_deleted_record_gets_no_link(self):
        """The row can go away between queueing and the cron delivering it."""
        msg = await self._message(model="SaleOrder", document=99999999)
        self.assertIsNone(await msg._resolve_portal_link())

    async def test_a_quote_resolves_a_magic_link_for_its_customer(self):
        """The case the whole feature exists for."""
        order = (await get_model("SaleOrder").create(contact=self.customer.id))[0]
        msg = await self._message(model="SaleOrder", document=order.id)

        await self._set_base_url(BASE_URL)
        url = await msg._resolve_portal_link()

        self.assertIsNotNone(url, "a quote to a named customer must resolve a link")
        self.assertIn("/portal/access/", url)
        self.assertTrue(url.startswith("http"), "an inbox cannot follow a relative link")

        # The token handed out is this customer's, on this document.
        token = url.rsplit("/", 1)[-1]
        access = await get_model("PortalAccess").filter(token=token).first()
        self.assertEqual(access.model, "SaleOrder")
        self.assertEqual(access.record_id, order.id)
        self.assertEqual(access.contact_id, self.customer.id)

    async def test_no_base_url_means_no_link(self):
        """A relative href is useless in an inbox, so nothing is emitted rather than a stub."""
        order = (await get_model("SaleOrder").create(contact=self.customer.id))[0]
        msg = await self._message(model="SaleOrder", document=order.id)

        await self._set_base_url("")
        self.assertIsNone(await msg._resolve_portal_link())

    async def test_the_same_quote_keeps_one_link_across_resends(self):
        """End to end: emailing the same quote twice advertises the same URL."""
        order = (await get_model("SaleOrder").create(contact=self.customer.id))[0]

        await self._set_base_url(BASE_URL)
        first = await (await self._message(model="SaleOrder", document=order.id))._resolve_portal_link()
        second = await (await self._message(model="SaleOrder", document=order.id))._resolve_portal_link()

        self.assertEqual(first, second)


class TestBaseUrlResolution(PortalLinkTestBase):
    """Where the install's public URL comes from.

    The auto-detected `base_url` Param is the source; the `BASE_URL` config key is only the
    fallback for a process that has never served a request. Reading the config key alone is
    the bug this pins: nothing sets it on a stock install, so every quote and invoice went
    out with no "View Online" button at all.
    """

    async def test_the_auto_detected_param_is_what_produces_the_link(self):
        from fullfinity.engine.middleware import get_base_url

        await self._set_base_url("https://books.example.com/")
        self.assertEqual(
            await get_base_url(), "https://books.example.com",
            "the per-database Param must resolve, with no trailing slash",
        )

    async def test_the_config_key_is_only_a_fallback(self):
        from fullfinity.engine import config
        from fullfinity.engine.middleware import get_base_url

        original = config.GLOBAL_CONFIG.get("BASE_URL")
        config.GLOBAL_CONFIG["BASE_URL"] = "https://from-the-config-file.example.com"
        try:
            await self._set_base_url("")
            self.assertEqual(await get_base_url(), "https://from-the-config-file.example.com")

            await self._set_base_url("https://what-the-server-answers-on.example.com")
            self.assertEqual(
                await get_base_url(), "https://what-the-server-answers-on.example.com",
                "one config file cannot be right for every database it serves — the Param wins",
            )
        finally:
            if original is None:
                config.GLOBAL_CONFIG.pop("BASE_URL", None)
            else:
                config.GLOBAL_CONFIG["BASE_URL"] = original


class TestTokenReuse(PortalLinkTestBase):
    """One token per (document, contact) — a resend must not mint a second URL."""

    async def test_resending_returns_the_same_token(self):
        PortalAccess = get_model("PortalAccess")

        first = await PortalAccess.get_or_create_token("SaleOrder", 4242, self.customer)
        second = await PortalAccess.get_or_create_token("SaleOrder", 4242, self.customer)

        self.assertEqual(
            first.id, second.id,
            "a resend must hand back the live token, or the link in the customer's earlier "
            "email points at a different row than the one we just told them about",
        )

    async def test_resending_pushes_the_expiry_out(self):
        PortalAccess = get_model("PortalAccess")

        access = await PortalAccess.get_or_create_token("SaleOrder", 4243, self.customer)
        await access.update(expires_at=utc_now() + timedelta(days=1))

        refreshed = await PortalAccess.get_or_create_token("SaleOrder", 4243, self.customer)
        self.assertEqual(access.id, refreshed.id)
        self.assertGreater(
            refreshed.expires_at, utc_now() + timedelta(days=30),
            "a resend should extend the window it just advertised",
        )

    async def test_a_revoked_token_is_never_revived(self):
        """Reusing a revoked row would silently undo a deliberate revoke."""
        PortalAccess = get_model("PortalAccess")

        revoked = await PortalAccess.get_or_create_token("SaleOrder", 4244, self.customer)
        await revoked.revoke()

        fresh = await PortalAccess.get_or_create_token("SaleOrder", 4244, self.customer)
        self.assertNotEqual(revoked.id, fresh.id)
        self.assertTrue(fresh.is_active)

    async def test_an_expired_token_is_replaced_not_resurrected(self):
        PortalAccess = get_model("PortalAccess")

        stale = await PortalAccess.get_or_create_token("SaleOrder", 4245, self.customer)
        await stale.update(expires_at=utc_now() - timedelta(days=1))

        fresh = await PortalAccess.get_or_create_token("SaleOrder", 4245, self.customer)
        self.assertNotEqual(stale.id, fresh.id)

    async def test_each_contact_gets_its_own_token(self):
        """Two customers on the same document must not share one revocable link."""
        PortalAccess = get_model("PortalAccess")

        mine = await PortalAccess.get_or_create_token("SaleOrder", 4246, self.customer)
        theirs = await PortalAccess.get_or_create_token("SaleOrder", 4246, self.other_customer)

        self.assertNotEqual(mine.id, theirs.id)
