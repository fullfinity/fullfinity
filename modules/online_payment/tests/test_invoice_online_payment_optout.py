# SPDX-License-Identifier: Apache-2.0
"""Turning online payment off for invoices — per document, and per company.

The invoice-side twin of the quote opt-out in `sale_online_payment`. A live gateway is a
fact about the business, not about any one bill: plenty of invoices settle on account, by
transfer, or on credit terms already agreed, and a card button on those is wrong — and, on
a large balance, expensive. Two independent switches say no, and both are enforced in the
model, because the portal exposes `action_pay_online` in `allowed_actions` and a customer
can POST to it without ever seeing a page.

Run with:
    ./fullfinity-server -c config.yaml test --module online_payment -k optout
"""

from fullfinity.engine.base import get_model, UserError

from fullfinity.modules.online_payment.tests.test_online_payment import OnlinePaymentTestBase


class InvoiceOnlinePaymentOptOutTest(OnlinePaymentTestBase):
    """The two switches that gate `FinancialDocument.can_pay_online`."""

    async def _set_master(self, enabled: bool):
        """Set the master switch for THIS suite's company.

        Written straight to CompanyConfig rather than through the settings form: the
        setting is company_scoped, so a form save lands on whichever company the acting
        user defaults to, while the invoice resolves it against its OWN company. Naming the
        company makes the test assert the production path instead of that coincidence.
        """
        await get_model("CompanyConfig").set_value(
            "offer_online_payment_on_invoices", enabled, self.company.id
        )

    async def _reload(self, doc):
        return await get_model("FinancialDocument").filter(id=doc.id).first()

    # -- the computed flag ----------------------------------------------------

    async def test_an_invoice_that_opts_out_cannot_pay_online(self):
        invoice = await self.create_posted_invoice()
        await invoice.update(allow_online_payment=False)
        invoice = await self._reload(invoice)

        await invoice.compute_can_pay_online()
        self.assertFalse(invoice.can_pay_online)

    async def test_opting_one_invoice_out_leaves_the_next_one_alone(self):
        """The whole point of per-invoice: it must not behave like a global switch."""
        opted_out = await self.create_posted_invoice()
        await opted_out.update(allow_online_payment=False)

        ordinary = await self.create_posted_invoice()
        await ordinary.compute_can_pay_online()
        self.assertTrue(ordinary.can_pay_online)

    async def test_invoices_offer_online_payment_by_default(self):
        """Additive default: nothing changes for a business that wants it everywhere.

        The field is new on an existing model, so the additive migration backfills every
        invoice already in the database from this default. A default of False would have
        silently switched online payment off for every customer on upgrade.
        """
        invoice = await self.create_posted_invoice()
        self.assertTrue(invoice.allow_online_payment)

    async def test_the_company_master_switch_turns_it_off_everywhere(self):
        invoice = await self.create_posted_invoice()
        await self._set_master(False)
        try:
            await invoice.compute_can_pay_online()
            self.assertFalse(invoice.can_pay_online)
        finally:
            await self._set_master(True)

    async def test_an_ordinary_invoice_can_still_pay_online(self):
        """The guard against a gate that says no to everything."""
        invoice = await self.create_posted_invoice()
        await invoice.compute_can_pay_online()
        self.assertTrue(invoice.can_pay_online)

    # -- enforcement, not decoration -----------------------------------------

    async def test_pay_online_is_refused_when_the_invoice_opted_out(self):
        """The portal allowlists this method, so hiding the button is not enough — a
        customer can POST straight to /portal/invoices/<id>/action/action_pay_online."""
        invoice = await self.create_posted_invoice()
        await invoice.update(allow_online_payment=False)
        invoice = await self._reload(invoice)

        with self.assertRaises(UserError):
            await invoice.action_pay_online()

    async def test_pay_online_is_refused_when_the_company_switched_it_off(self):
        invoice = await self.create_posted_invoice()
        await self._set_master(False)
        try:
            with self.assertRaises(UserError):
                await invoice.action_pay_online()
        finally:
            await self._set_master(True)

    async def test_a_staff_payment_link_is_not_blocked_by_the_opt_out(self):
        """Creating a payment link is an explicit decision about this one invoice, taken by
        someone who can see both switches — so it deliberately overrides them. Without this,
        turning the portal button off would also remove the fallback a collections clerk
        uses to chase that exact invoice."""
        invoice = await self.create_posted_invoice()
        await invoice.update(allow_online_payment=False)
        invoice = await self._reload(invoice)

        result = await invoice.action_create_payment_link()
        self.assertEqual(result["type"], "wizard")

    # -- the switch has to be reachable when it matters ----------------------

    async def test_the_switch_can_be_flipped_on_a_posted_invoice(self):
        """`invoicing` freezes a Posted document, and the pay button only exists ON a Posted
        document — so without an exemption the one moment you would want to turn online
        payment off is the one moment the record refuses the edit.

        Runs de-elevated on purpose. Every other test here inherits the ambient test
        `elevate()`, which bypasses `_controlled_edits` entirely, so they would pass just as
        happily with the freeze in force and the switch unusable in the actual product.
        """
        invoice = await self.create_posted_invoice()
        self.assertEqual(invoice.state, "Posted")

        # Fetched elevated (a fixture read), written de-elevated — the freeze is checked at
        # WRITE time, so this is the half that has to run as the role.
        async with self.act_as_role("invoicing_admin"):
            await invoice.update(allow_online_payment=False)

        self.assertFalse((await self._reload(invoice)).allow_online_payment)

    async def test_the_rest_of_a_posted_invoice_stays_frozen(self):
        """The exemption must be one field wide. A rule that unfroze the document would let
        a posted invoice's amounts drift away from the journal entry behind them."""
        invoice = await self.create_posted_invoice()

        async with self.act_as_role("invoicing_admin"):
            with self.assertRaises(UserError):
                await invoice.update(reference="edited after posting")

    # -- the per-invoice switch only exists where it can decide something -----

    async def test_the_invoice_switch_is_hidden_when_the_company_switched_it_off(self):
        """The company setting is a master, so with it off the per-invoice switch cannot
        turn anything on. Leaving it on screen invites a user to flip it and then wonder
        why no pay button appeared for the customer."""
        from fullfinity.engine.action_builder import fetch_config_values, _filter_arch_by_visible_setting

        arch = {
            "content": [{
                "type": "field",
                "name": "allow_online_payment",
                "properties": {"visible_setting": "Q(offer_online_payment_on_invoices=True)"},
            }]
        }

        await self._set_master(False)
        try:
            values = await fetch_config_values({"offer_online_payment_on_invoices"})
            gated = _filter_arch_by_visible_setting(arch, values)
        finally:
            await self._set_master(True)

        # A gated FIELD node is kept but forced hidden rather than removed, so the value
        # still has somewhere to live on the client.
        self.assertFalse(
            gated["content"][0]["properties"].get("visible", False),
            "the per-invoice switch must not render while the company master switch is off",
        )

    async def test_the_invoice_switch_shows_when_the_company_offers_online_payment(self):
        from fullfinity.engine.action_builder import fetch_config_values, _filter_arch_by_visible_setting

        arch = {
            "content": [{
                "type": "field",
                "name": "allow_online_payment",
                "properties": {"visible_setting": "Q(offer_online_payment_on_invoices=True)"},
            }]
        }

        await self._set_master(True)
        values = await fetch_config_values({"offer_online_payment_on_invoices"})
        gated = _filter_arch_by_visible_setting(arch, values)

        self.assertNotEqual(
            gated["content"][0]["properties"].get("visible"), False,
            "with online payment offered, the per-invoice opt-out must be reachable",
        )
