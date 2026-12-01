# SPDX-License-Identifier: Apache-2.0
"""Paying for a quote online — the sales x online_payment seam.

The bug this module exists to prevent: `sales` used to declare `can_pay_online` itself and
guard the compute with a registry probe for `Integration`. The probe named the wrong module —
`get_payment_integrations` is contributed by `online_payment`, while the `Integration` model
comes from `integrations` — so an install with integrations but WITHOUT online_payment passed
the guard and then raised AttributeError. `test_payment_surface_absent_without_this_bridge`
pins the structural fix: the surface lives here, so there is no probe left to get wrong.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.action_builder import resolve_inheritance
# The portal's own `visible:` evaluator — the one the detail page and the sign route both
# use. Asserting through it, rather than against the text of the expression, is what makes
# "which button leads this page" a checkable claim.
from fullfinity.modules.portal.utils.view_renderer import evaluate_node_visibility
from datetime import date, timedelta
from types import SimpleNamespace


class SaleOnlinePaymentTest(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Company = get_model("Company")
        Contact = get_model("Contact")
        Currency = get_model("Currency")
        Product = get_model("Product")
        Integration = get_model("Integration")

        cls.company = await Company.filter().first()
        cls.usd = await Currency.filter(name="USD").first() or await Currency.filter().first()
        cls.customer = await Contact.create(
            name="SOP Test Customer",
            entity_type="Company",
            is_customer=True,
            company=cls.company.id,
        )
        cls.product = await Product.create(name="SOP Widget", sale_price=250.0)
        await cls.product.fetch_related("variants")
        cls.variant = cls.product.variants[0]

        # A live payment gateway. Category + enabled are what get_payment_integrations()
        # filters on; the payment_* fields come from online_payment's Integration extension.
        cls.gateway = await Integration.create(
            name="SOP Test Gateway",
            integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"),
            enabled=True,
        )
        await cls.gateway.update(
            integration_mode="Test",
            payment_integration_type="Redirect",
            payment_display_name="SOP Test Gateway",
            payment_sequence=5,
        )

    async def _quote(self):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await SaleOrder.create(
            contact=self.customer.id,
            company=self.company.id,
            currency=self.usd.id,
            date=date.today(),
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="SOP test line",
            product_variant=self.variant.id,
            quantity=1,
            unit_price=250.0,
        )
        return await SaleOrder.filter(id=order.id).first()

    # -- the field the bridge contributes -------------------------------------

    async def test_can_pay_online_true_for_a_quote_with_a_live_gateway(self):
        order = await self._quote()
        await order.compute_can_pay_online()
        self.assertTrue(order.can_pay_online)

    async def test_can_pay_online_false_once_the_order_leaves_quote(self):
        """The flag gates a portal button that only makes sense before confirmation."""
        order = await self._quote()
        await order.update(state="Confirmed")
        order = await get_model("SaleOrder").filter(id=order.id).first()
        await order.compute_can_pay_online()
        self.assertFalse(order.can_pay_online)

    async def test_can_pay_online_false_when_no_gateway_is_enabled(self):
        """Disable EVERY payment integration, not just this suite's own — a full-suite run
        installs gateway modules that ship their own, and leaving those enabled makes the
        flag legitimately True and the assertion meaningless."""
        Integration = get_model("Integration")
        live = await Integration.providers("payments")
        for integration in live:
            await integration.update(enabled=False)
        try:
            order = await self._quote()
            await order.compute_can_pay_online()
            self.assertFalse(order.can_pay_online)
        finally:
            for integration in live:
                await integration.update(enabled=True)

    # -- the structural guarantee --------------------------------------------

    async def test_payment_surface_absent_without_this_bridge(self):
        """`sales` must not carry the payment surface — that is what made the old guard
        necessary, and what made it wrong. Read off the SHIPPED module source, not the
        composed class, since this DB has the bridge installed by definition."""
        import os
        import ast
        import fullfinity

        path = os.path.join(
            os.path.dirname(fullfinity.__file__), "modules", "sales", "models", "sale_order.py"
        )
        tree = ast.parse(open(path).read())
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "SaleOrder")
        names = set()
        for node in cls.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                names.add(node.name)
            elif isinstance(node, ast.Assign):
                names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        for moved in (
            "can_pay_online",
            "compute_can_pay_online",
            "action_pay_online",
            "action_accept_and_pay",
            "_initiate_payment_with_integration",
        ):
            self.assertNotIn(
                moved, names,
                f"`sales` declares '{moved}' again — online payment belongs to "
                f"sale_online_payment, and hosting it in `sales` reintroduces the "
                f"cross-module probe this module removed",
            )

    async def test_bridge_contributes_the_surface_onto_sale_order(self):
        """The other half: with the bridge installed the moved members ARE on SaleOrder.

        Asserted by CALLING them rather than by introspecting the composed class — a live
        call proves the contribution and its wiring to `online_payment` in one step.
        """
        order = await self._quote()
        self.assertIsNotNone(order.can_pay_online)

        result = await order.action_pay_online()
        # One gateway with one method initiates directly; more than one returns a picker.
        self.assertIn(result.get("type"), ("url", "payment_initiated", "payment_selection"))

        order = await self._quote()
        accepted = await order.action_accept_and_pay()
        self.assertIn(
            accepted.get("type"), ("url", "payment_initiated", "payment_selection", "success")
        )

    # -- the portal view seam -------------------------------------------------

    async def test_portal_detail_offers_signing_and_exactly_one_hero_either_way(self):
        """Whichever state the gateway is in, the quote offers signing AND leads with exactly
        one primary action.

        Signing is never narrowed away: `offer_online_payment_on_quotes` OFFERS a gateway, it
        does not require prepayment, and a customer who signed through Accept & Pay and then
        chose to pay later would be left with a signed quote, no confirmation and no accept
        button to return to.

        The hero is the half that was wrong, and it is why this test no longer pins the
        mechanism it used to. The bridge demoted Accept & Sign UNCONDITIONALLY while Accept &
        Pay was gated on `can_pay_online` — so on a quote with no gateway (or nothing to
        charge) the hero slot was handed to a button that never rendered, and the page offered
        Download PDF and Accept & Sign as two identical secondary buttons, leading the
        customer to neither. Installing this bridge silently removed the hero action from
        every such quote, and the assertions here passed throughout.

        Signing is therefore declared twice on complementary conditions (the arch has no
        conditional `variant`, and one button cannot be primary and secondary at once), and
        the states are checked through the SAME evaluator the page and the sign route use —
        not by pattern-matching the expressions, which is what hid the bug.
        """
        view = await get_model("UiView").filter(
            identifier="sale_order_portal_detail", inherited_view__isnull=True
        ).first()
        # `view.arch` is the base view as authored — the bridge's contribution only exists
        # after inheritance resolves, so compose through the real pipeline.
        arch = (await resolve_inheritance(view)).arch

        buttons = {}
        def walk(node):
            if isinstance(node, dict):
                if node.get("type") == "actionButton" and node.get("anchor"):
                    buttons[node["anchor"]] = node.get("properties") or {}
                for key in ("content", "arch"):
                    if key in node:
                        walk(node[key])
            elif isinstance(node, list):
                for item in node:
                    walk(item)
        walk(arch)

        self.assertIn("action_accept_and_pay", buttons, "bridge did not add Accept & Pay")
        pay_visible = str(buttons["action_accept_and_pay"].get("visible")).replace(" ", "")
        self.assertIn("can_pay_online=True", pay_visible)

        # Both gateway states, judged by the button's own rule the way the page judges it.
        for can_pay in (False, True):
            record = SimpleNamespace(state="Sent", can_pay_online=can_pay, is_expired=False)
            shown = {
                anchor: props
                for anchor, props in buttons.items()
                if evaluate_node_visibility(props.get("visible"), record)
            }
            self.assertTrue(
                [a for a, p in shown.items() if p.get("method") == "action_confirm"],
                f"can_pay_online={can_pay}: no way to accept without paying",
            )
            # Paying leads where a gateway can take the money; signing leads where it can't.
            expected_hero = "action_accept_and_pay" if can_pay else "action_confirm"
            self.assertEqual(
                [a for a, p in shown.items() if p.get("primary")],
                [expected_hero],
                f"can_pay_online={can_pay}: the page must lead with exactly one action",
            )


class PerQuoteOnlinePaymentOptOutTest(SaleOnlinePaymentTest):
    """Turning online payment off for one deal.

    A live gateway is a fact about the business, not about any one quote — plenty of deals
    settle on account, by transfer, or on credit terms, and a pay-now button on those is
    wrong. Two independent switches say no: the company's master setting and this quote's
    own opt-out. Both are enforced in the model, because the portal exposes the payment
    actions in `allowed_actions` and a customer can POST to them without ever seeing a page.
    """

    async def _set_master(self, enabled: bool):
        """Set the master switch for THIS suite's company.

        Written straight to CompanyConfig rather than through the settings form: the
        setting is company_scoped, so a form save lands on whichever company the acting
        user defaults to, while the quote resolves it against its OWN company. Naming the
        company makes the test assert the production path instead of that coincidence.
        """
        await get_model("CompanyConfig").set_value(
            "offer_online_payment_on_quotes", enabled, self.company.id
        )

    # -- the computed flag ----------------------------------------------------

    async def test_a_quote_that_opts_out_cannot_pay_online(self):
        order = await self._quote()
        await order.update(allow_online_payment=False)
        order = await get_model("SaleOrder").filter(id=order.id).first()

        await order.compute_can_pay_online()
        self.assertFalse(order.can_pay_online)

    async def test_opting_one_quote_out_leaves_the_next_one_alone(self):
        """The whole point of per-quote: it must not behave like a global switch."""
        opted_out = await self._quote()
        await opted_out.update(allow_online_payment=False)

        ordinary = await self._quote()
        await ordinary.compute_can_pay_online()
        self.assertTrue(ordinary.can_pay_online)

    async def test_quotes_offer_online_payment_by_default(self):
        """Additive default: nothing changes for a business that wants it everywhere."""
        order = await self._quote()
        self.assertTrue(
            order.allow_online_payment,
            "a new quote must default to offering online payment, or installing this "
            "bridge would silently switch every existing customer's quotes off",
        )

    async def test_the_company_master_switch_turns_it_off_everywhere(self):
        order = await self._quote()
        await self._set_master(False)
        try:
            await order.compute_can_pay_online()
            self.assertFalse(order.can_pay_online)
        finally:
            await self._set_master(True)

    # -- enforcement, not decoration -----------------------------------------

    async def test_pay_online_is_refused_when_the_quote_opted_out(self):
        """The portal allowlists this method, so hiding the button is not enough — a
        customer can POST straight to /portal/quotes/<id>/action/action_pay_online."""
        order = await self._quote()
        await order.update(allow_online_payment=False)
        order = await get_model("SaleOrder").filter(id=order.id).first()

        with self.assertRaises(UserError):
            await order.action_pay_online()

    async def test_accept_and_pay_is_refused_when_the_quote_opted_out(self):
        order = await self._quote()
        await order.update(allow_online_payment=False)
        order = await get_model("SaleOrder").filter(id=order.id).first()

        with self.assertRaises(UserError):
            await order.action_accept_and_pay()

    async def test_pay_online_is_refused_when_the_company_switched_it_off(self):
        order = await self._quote()
        await self._set_master(False)
        try:
            with self.assertRaises(UserError):
                await order.action_pay_online()
        finally:
            await self._set_master(True)

    async def test_accepting_and_signing_still_works_without_online_payment(self):
        """Opting out removes the card, not the customer's ability to accept the quote —
        that is exactly the fallback the portal's Accept & Sign button exists for."""
        order = await self._quote()
        await order.update(allow_online_payment=False)
        order = await get_model("SaleOrder").filter(id=order.id).first()

        await order.action_confirm()

        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertEqual(order.state, "Confirmed")

    # -- the per-quote switch only exists where it can decide something -------

    async def test_the_quote_switch_is_hidden_when_the_company_switched_it_off(self):
        """The company setting is a master, so with it off the per-quote switch cannot turn
        anything on. Leaving it on screen invites a salesperson to flip it and then wonder
        why no pay button appeared for the customer."""
        from fullfinity.engine.action_builder import fetch_config_values, _filter_arch_by_visible_setting

        arch = {
            "content": [{
                "type": "field",
                "name": "allow_online_payment",
                "properties": {"visible_setting": "Q(offer_online_payment_on_quotes=True)"},
            }]
        }

        await self._set_master(False)
        try:
            values = await fetch_config_values({"offer_online_payment_on_quotes"})
            gated = _filter_arch_by_visible_setting(arch, values)
        finally:
            await self._set_master(True)

        node = gated["content"][0]
        # A gated FIELD node is kept but forced hidden rather than removed, so the value
        # still has somewhere to live on the client.
        self.assertFalse(
            node["properties"].get("visible", False),
            "the per-quote switch must not render while the company master switch is off",
        )

    async def test_the_quote_switch_shows_when_the_company_offers_online_payment(self):
        from fullfinity.engine.action_builder import fetch_config_values, _filter_arch_by_visible_setting

        arch = {
            "content": [{
                "type": "field",
                "name": "allow_online_payment",
                "properties": {"visible_setting": "Q(offer_online_payment_on_quotes=True)"},
            }]
        }

        await self._set_master(True)
        values = await fetch_config_values({"offer_online_payment_on_quotes"})
        gated = _filter_arch_by_visible_setting(arch, values)

        self.assertNotEqual(
            gated["content"][0]["properties"].get("visible"), False,
            "with online payment offered, the per-quote opt-out must be reachable",
        )

    # -- "Online Payment on Quotes" governs quotations, never the webshop's checkout ------

    async def test_a_webshop_order_can_pay_with_the_quote_setting_off(self):
        order = await self._quote()
        await order.update(origin="Ecommerce")
        order = await get_model("SaleOrder").filter(id=order.id).first()
        await self._set_master(False)
        try:
            # Raised "Online payment is not available for this quote." before the fix, which
            # made every shop checkout fail once card payment was switched off on quotes.
            await order._assert_online_payment_offered()
            await order.compute_can_pay_online()
            self.assertTrue(order.can_pay_online)
        finally:
            await self._set_master(True)

    async def test_a_trade_quote_still_obeys_the_setting(self):
        order = await self._quote()
        await self._set_master(False)
        try:
            with self.assertRaises(UserError):
                await order._assert_online_payment_offered()
        finally:
            await self._set_master(True)

    async def test_a_webshop_order_still_honours_its_own_opt_out(self):
        order = await self._quote()
        await order.update(origin="Ecommerce", allow_online_payment=False)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        with self.assertRaises(UserError):
            await order._assert_online_payment_offered()

    # -- paying a quote online confirms it whether or not it was emailed first -----------

    async def _pay(self, order):
        txn = await get_model("PaymentTransaction").create(
            integration=self.gateway.id,
            document_model="SaleOrder",
            document_id=order.id,
            amount=250.0,
            currency=self.usd.id,
            contact=self.customer.id,
            company=self.company.id,
        )
        await txn[0]._confirm_sale_order()
        return await get_model("SaleOrder").filter(id=order.id).first()

    async def test_a_paid_sent_quote_is_confirmed(self):
        order = await self._quote()
        await order.update(state="Sent")  # what emailing a quote does
        order = await self._pay(order)
        # Stayed "Sent" before the fix: money taken, order unconfirmed, nothing delivered.
        self.assertEqual(order.state, "Confirmed")

    async def test_a_paid_quote_is_confirmed(self):
        order = await self._quote()
        order = await self._pay(order)
        self.assertEqual(order.state, "Confirmed")


class ExpiredQuoteCannotBePaidTest(SaleOnlinePaymentTest):
    """An expired quote's prices no longer stand, so neither paying nor accepting-and-paying
    it is allowed — refused by the model, not only by the portal hiding the button. The
    signed-in portal route used to run any allow-listed action whether or not its button was
    shown, so a customer could POST Accept & Pay on an expired quote and have it confirmed
    on payment with no signature."""

    async def _expired_quote(self):
        order = await self._quote()
        await order.update(validity_date=date.today() - timedelta(days=30))
        return await get_model("SaleOrder").filter(id=order.id).first()

    async def test_accept_and_pay_refuses_an_expired_quote(self):
        order = await self._expired_quote()
        self.assertTrue(order.is_expired)
        with self.assertRaises(UserError):
            await order.action_accept_and_pay()

    async def test_pay_online_refuses_an_expired_quote(self):
        order = await self._expired_quote()
        with self.assertRaises(UserError):
            await order.action_pay_online()

    async def test_a_current_quote_can_still_be_paid(self):
        order = await self._quote()
        await order.update(validity_date=date.today() + timedelta(days=30))
        order = await get_model("SaleOrder").filter(id=order.id).first()
        result = await order.action_pay_online()
        self.assertTrue(result)
