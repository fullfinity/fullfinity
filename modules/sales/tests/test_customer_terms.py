# SPDX-License-Identifier: Apache-2.0
"""A customer's pricelist, payment terms and tax rule reach the order on EVERY path.

They used to be filled in by the order form's customer effect alone, so a quote raised
from a contact, a CRM opportunity, the shop or the API carried none of them — a
zero-rated or reverse-charged customer quoted with ordinary tax. They are editable
computes now: derived wherever an order is made, kept when somebody chooses otherwise.
(The opportunity path is pinned in sale_crm, the cart in ecommerce.)
"""

from fullfinity.engine.base import get_model, get_user_company
from fullfinity.engine.testing import TestCase


class CustomerTermsTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        PaymentTerm = get_model("PaymentTerm")
        TaxRule = get_model("TaxRule")

        cls.company = await get_user_company(None)
        await cls.company.fetch_related("currency")
        cls.terms = await PaymentTerm.create(name="Customer Terms 45")
        cls.other_terms = await PaymentTerm.create(name="Customer Terms 10")
        cls.rule = await TaxRule.create(name="Customer Zero Rating", company=cls.company.id)
        cls.pricelist = await Pricelist.create(
            name="Customer Negotiated", currency=cls.company.currency.id
        )
        cls.customer = await Contact.create(
            name="Terms Customer Ltd",
            entity_type="Company",
            pricelist=cls.pricelist.id,
            customer_payment_terms=cls.terms.id,
            tax_rule=cls.rule.id,
        )
        # A person at the account: the account's terms are the ones that apply.
        cls.buyer = await Contact.create(
            name="Terms Buyer", entity_type="Person", parent=cls.customer.id
        )
        cls.plain = await Contact.create(name="Terms Walk-in")

    def expected(self):
        return (self.pricelist.id, self.terms.id, self.rule.id)

    @staticmethod
    def carried(order):
        return (order.pricelist_id, order.payment_terms_id, order.tax_rule_id)


class TestEveryPathCarriesTheCustomersTerms(CustomerTermsTestBase):
    async def test_created_through_the_api(self):
        order = (await get_model("SaleOrder").create(contact=self.buyer.id))[0]
        self.assertEqual(self.carried(order), self.expected())
        await order.fetch_related("pricelist")
        self.assertEqual(order.currency_id, self.pricelist.currency_id)

    async def test_created_from_the_contact(self):
        SaleOrder = get_model("SaleOrder")
        await get_model("Contact").action_create_quote([self.buyer])
        order = await SaleOrder.filter(contact=self.buyer.id).order_by("id DESC").first()
        self.assertEqual(self.carried(order), self.expected())

    async def test_keyed_on_the_form(self):
        order = await get_model("SaleOrder").new({})
        order.contact = self.buyer
        await order.trigger_ui_effects("contact")
        self.assertEqual(self.carried(order), self.expected())

    async def test_a_customer_with_no_terms_gets_the_company_defaults(self):
        SaleOrder = get_model("SaleOrder")
        order = (await SaleOrder.create(contact=self.plain.id))[0]
        default = await SaleOrder.get_default_pricelist()
        default_terms = await get_model("PaymentTerm").for_contact(None, "Sale", self.company.id)
        self.assertEqual(
            self.carried(order),
            (default.id, default_terms.id if default_terms else None, None),
        )

    async def test_the_companys_default_terms_reach_an_order(self):
        """The configured default reached only a new invoice opened in the form."""
        CompanyConfig = get_model("CompanyConfig")
        await CompanyConfig.set_value(
            "default_customer_payment_terms", self.other_terms.id, self.company.id
        )
        order = (await get_model("SaleOrder").create(contact=self.plain.id))[0]
        self.assertEqual(order.payment_terms_id, self.other_terms.id)


class TestChosenTermsStand(CustomerTermsTestBase):
    async def test_terms_given_at_create_are_kept(self):
        order = (
            await get_model("SaleOrder").create(
                contact=self.buyer.id, payment_terms=self.other_terms.id, tax_rule=None
            )
        )[0]
        self.assertEqual(order.payment_terms_id, self.other_terms.id)
        self.assertIsNone(order.tax_rule_id)
        self.assertEqual(order.pricelist_id, self.pricelist.id)

    async def test_an_edit_survives_saving_the_same_customer(self):
        """The form re-submits the customer on every save."""
        order = (await get_model("SaleOrder").create(contact=self.buyer.id))[0]
        await order.update(payment_terms=self.other_terms.id)
        await order.update(contact=self.buyer.id, origin="Re-saved")
        reread = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertEqual(reread.payment_terms_id, self.other_terms.id)

    async def test_another_customer_brings_their_own_terms(self):
        SaleOrder = get_model("SaleOrder")
        order = (await SaleOrder.create(contact=self.buyer.id))[0]
        await order.update(payment_terms=self.other_terms.id)
        await order.update(contact=self.plain.id)
        reread = await SaleOrder.filter(id=order.id).first()
        default = await SaleOrder.get_default_pricelist()
        default_terms = await get_model("PaymentTerm").for_contact(None, "Sale", self.company.id)
        self.assertEqual(
            self.carried(reread),
            (default.id, default_terms.id if default_terms else None, None),
        )
        await order.update(contact=self.buyer.id)
        reread = await SaleOrder.filter(id=order.id).first()
        self.assertEqual(self.carried(reread), self.expected())

    async def test_a_chosen_pricelist_given_by_id_resolves_as_a_record(self):
        """The guard puts a chosen relation back by id; it must still read as a record."""
        default = await get_model("SaleOrder").get_default_pricelist()
        order = (
            await get_model("SaleOrder").create(contact=self.buyer.id, pricelist=default.id)
        )[0]
        await order.fetch_related("pricelist", "currency")
        self.assertEqual(order.pricelist.id, default.id)
        self.assertEqual(order.currency_id, default.currency_id)

    async def test_a_blank_pricelist_is_derived_not_kept(self):
        """Pricelist is required: an import's empty column means "no value", not NULL."""
        order = (await get_model("SaleOrder").create(contact=self.buyer.id, pricelist=None))[0]
        self.assertEqual(order.pricelist_id, self.pricelist.id)

    async def test_terms_chosen_on_a_form_save_are_kept(self):
        """The generic create endpoint (form save, import) once stripped every computed
        field — including the ones a user may choose."""
        from fullfinity.engine.api.api import create_record

        await create_record(
            "SaleOrder",
            {"contact": self.buyer.id, "payment_terms": self.other_terms.id, "origin": "Form Save"},
        )
        order = await get_model("SaleOrder").filter(origin="Form Save").first()
        self.assertEqual(order.payment_terms_id, self.other_terms.id)
        self.assertEqual(order.pricelist_id, self.pricelist.id)

    async def test_terms_changed_on_a_form_save_are_kept(self):
        """A form save re-submits the customer with the field the user changed; the update
        endpoint stripped every computed field, editable ones included."""
        from fullfinity.engine.api.api import update_record

        order = (await get_model("SaleOrder").create(contact=self.buyer.id))[0]
        await update_record(
            "SaleOrder",
            order.id,
            {"contact": self.buyer.id, "payment_terms": self.other_terms.id, "tax_rule": None},
        )
        reread = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertEqual((reread.payment_terms_id, reread.tax_rule_id), (self.other_terms.id, None))

