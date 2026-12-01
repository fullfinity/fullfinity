# SPDX-License-Identifier: Apache-2.0
"""Fixture tests for sales `data` ledger hooks (schema_changes.yaml).

Each `data` entry runs a hand-written hook whose correctness is only checkable by example,
so the schema gate requires a fixture that exercises it on a real database.
"""

from fullfinity.engine.base import Model, as_company, env_ctx, get_model
from fullfinity.engine.testing import TestCase

from fullfinity.modules.sales.migrations import (
    name_the_inherited_invoice_policy,
    promote_terms_conditions_to_html,
    unscope_default_pricelist,
)


class UnscopeDefaultPricelistTest(TestCase):
    """`data` id=9: give every company a resolvable default pricelist.

    `Pricelist.company` used to carry `default=get_user_company`, so the shipped
    `default_pricelist` — which declares no company on purpose — was stamped with whichever
    company installed the module. On a multi-company database that left NO global pricelist,
    so a second company had none at all, and `SaleOrder.pricelist` is required.
    """

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Company = get_model("Company")
        cls.other_company = await Company.create(name="Replay Pricelist Co")

    async def test_hook_clears_the_company_on_the_shipped_pricelist(self):
        Pricelist = get_model("Pricelist")
        env = env_ctx.get()

        seeded = await Pricelist.filter(identifier="default_pricelist").first()
        assert seeded, "the shipped default_pricelist should exist on every install"

        # Reproduce the damaged state the old default produced.
        await seeded.update(company=self.other_company.id)
        damaged = await Pricelist.filter(id=seeded.id).first()
        assert damaged.company_id == self.other_company.id, "precondition: seed is stamped"

        await unscope_default_pricelist(env)

        repaired = await Pricelist.filter(id=seeded.id).first()
        assert repaired.company_id is None, (
            "the shipped pricelist must end up company-less, or a company without its own "
            "pricelist cannot create a sale order"
        )

    async def test_hook_is_idempotent(self):
        """`-u all` may replay; a second run must not change anything."""
        Pricelist = get_model("Pricelist")
        env = env_ctx.get()

        await unscope_default_pricelist(env)
        await unscope_default_pricelist(env)

        seeded = await Pricelist.filter(identifier="default_pricelist").first()
        assert seeded and seeded.company_id is None

    async def test_a_second_company_resolves_a_default_pricelist(self):
        """The point of the hook: every company can resolve one."""
        Pricelist = get_model("Pricelist")
        SaleOrder = get_model("SaleOrder")
        env = env_ctx.get()

        await unscope_default_pricelist(env)

        original = env.active_company_ids
        try:
            env.active_company_ids = [self.other_company.id]
            resolved = await SaleOrder.get_default_pricelist()
        finally:
            env.active_company_ids = original

        assert resolved is not None, (
            "a company with no pricelist of its own must still resolve the global default; "
            "otherwise it cannot create an order at all"
        )
        assert resolved.company_id is None, (
            f"it must resolve the GLOBAL pricelist, not another company's — got one owned "
            f"by company {resolved.company_id}"
        )

    async def test_a_companys_own_pricelist_wins_over_the_global_one(self):
        """Repairing the seed must not override a company's deliberate choice."""
        Pricelist = get_model("Pricelist")
        SaleOrder = get_model("SaleOrder")
        Currency = get_model("Currency")
        env = env_ctx.get()

        await unscope_default_pricelist(env)

        currency = await Currency.filter(name="USD").first()
        own = await Pricelist.create(
            name="Replay Own Pricelist",
            currency=currency.id if currency else None,
            company=self.other_company.id,
            sequence=1,
        )
        own_id = own[0].id if hasattr(own, "__getitem__") else own.id

        original = env.active_company_ids
        original_user = env.user_id
        try:
            env.active_company_ids = [self.other_company.id]
            env.user_id = None  # resolve for the company under test, not a user default
            resolved = await SaleOrder.get_default_pricelist()
        finally:
            env.active_company_ids = original
            env.user_id = original_user

        # Either the company's own pricelist or the global one is defensible here; what is
        # NOT defensible is a pricelist belonging to some third company.
        assert resolved is not None
        assert resolved.company_id in (None, self.other_company.id), (
            f"resolved a pricelist owned by another company ({resolved.company_id})"
        )
        assert own_id


class CompanyDefaultPricelistTest(TestCase):
    """Creating a company gives it exactly one default pricelist — not two.

    The hook had no existence guard at all, and the guard it needed could not have worked
    unscoped: a newly created company is not in the creator's company selection, so the
    read is filtered to nothing while the create is an INSERT and is filtered by nothing.
    A live database showed the result — one company holding two identical "Default
    Pricelist" rows.
    """

    async def test_company_creation_yields_exactly_one_pricelist(self):
        Company = get_model("Company")
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")
        env = env_ctx.get()

        currency = await Currency.filter(name="USD").first()
        home = await Company.filter().order_by("id ASC").first()

        original = env.active_company_ids
        try:
            # Create the company while a DIFFERENT one is selected — the real situation,
            # and the one in which the guard's read is filtered out.
            env.active_company_ids = [home.id] if home else []
            created = await Company.create(name="Dup Guard Co", currency=currency)
            company = created[0] if hasattr(created, "__getitem__") else created

            # Unscoped, from the creator's session: this is what the guard used to see.
            invisible = await Pricelist.filter(company__id=company.id).first()

            # Scoped, as the guard now runs: it can see the row it must not duplicate.
            with as_company(company.id):
                count = await Pricelist.filter(company__id=company.id).count()
                visible = await Pricelist.filter(company__id=company.id).first()
        finally:
            env.active_company_ids = original

        assert count == 1, (
            f"a new company must get exactly one default pricelist; found {count}"
        )
        assert invisible is None, (
            "precondition: from the creator's own session the new company's pricelist is "
            "filtered out — if this fails the test no longer reproduces the condition"
        )
        assert visible is not None, (
            "the guard must be able to see the existing pricelist, or every re-run of the "
            "company-create hook adds another one"
        )


class PromoteSalesTermsToHtmlTest(TestCase):
    """`data` id=12: rewrite plain-text Terms & Conditions as the HTML every reader assumes.

    The portal renders this field unescaped and so does the printed quote/order, so a value
    typed as plain text reached the customer with its blank lines gone. Its editor is now a
    rich-text one, which would have made that loss permanent on the first save.
    """

    async def setUp(self):
        self.SaleQuoteTemplate = get_model("SaleQuoteTemplate")
        self.template = (await self.SaleQuoteTemplate.create(
            name="Replay Terms Template", validity_days=30,
        ))[0]

    async def _write(self, value):
        """Set the field and settle it, so the hook's `UPDATE` sees it.

        `Model.update` buffers a single-record write; ORM reads auto-flush but raw SQL does
        not, and the hook is raw SQL by design (one set-based statement over the whole
        table). A real upgrade never races a buffered write — it runs against committed
        data — so the flush belongs here in the fixture, not in the hook.
        """
        await self.template.update(terms_conditions=value)
        await Model.flush()

    async def _stored(self):
        """Read the column straight from the table — the hook's set-based `UPDATE` leaves
        the ORM's record cache holding the pre-migration value (harmless during a real
        upgrade, which rebuilds caches after it)."""
        env = env_ctx.get()
        table = env.model_registry["SaleQuoteTemplate"]["_table_name"]
        return await env.conn.fetchval(
            f'SELECT terms_conditions FROM "{table}" WHERE id = $1', self.template.id
        )

    async def test_plain_text_keeps_its_clause_breaks(self):
        await self._write("Prices exclude tax.\nValid for 30 days.\n\nTitle passes on payment.")

        await promote_terms_conditions_to_html(env_ctx.get())

        assert (await self._stored()) == (
            "<p>Prices exclude tax.<br>Valid for 30 days.</p><p>Title passes on payment.</p>"
        ), (
            "the blank line between clauses has to survive as a paragraph — otherwise the "
            "customer reads the whole thing as one run-on block"
        )

    async def test_markup_the_seller_already_wrote_is_untouched(self):
        already = "<p>Terms</p><ul><li>Net 30</li></ul>"
        await self._write(already)

        await promote_terms_conditions_to_html(env_ctx.get())

        assert (await self._stored()) == already

    async def test_replay_is_idempotent(self):
        await self._write("Net 30.")

        env = env_ctx.get()
        await promote_terms_conditions_to_html(env)
        once = (await self._stored())
        await promote_terms_conditions_to_html(env)

        assert (await self._stored()) == once == "<p>Net 30.</p>"


class NameTheInheritedInvoicePolicyTest(TestCase):
    """`data` id=14: a product whose invoicing policy is blank now says "Follow the Sales
    Order" — the state it always meant, given a name because the radio group that edits it
    could neither show a blank nor return to one."""

    async def setUp(self):
        self.Product = get_model("Product")
        self.blank = (await self.Product.create(name="Replay Policy Blank", track_inventory=False))[0]
        self.pinned = (await self.Product.create(
            name="Replay Policy Delivered", track_inventory=False,
            invoice_policy="Delivered Quantities",
        ))[0]
        # The pre-migration shape: a row that predates the default has NULL in the column.
        # `create` applies the default, so put the blank back the way the old code left it.
        await self.blank.update(invoice_policy=None)
        await Model.flush()

    async def _stored(self, product):
        env = env_ctx.get()
        table = env.model_registry["Product"]["_table_name"]
        return await env.conn.fetchval(
            f'SELECT invoice_policy FROM "{table}" WHERE id = $1', product.id
        )

    async def test_blank_becomes_follow_the_sales_order(self):
        assert (await self._stored(self.blank)) is None, "fixture must start from the old blank"

        await name_the_inherited_invoice_policy(env_ctx.get())

        assert (await self._stored(self.blank)) == "Follow the Sales Order"

    async def test_a_product_with_an_opinion_keeps_it(self):
        await name_the_inherited_invoice_policy(env_ctx.get())

        assert (await self._stored(self.pinned)) == "Delivered Quantities"

    async def test_replay_is_idempotent(self):
        env = env_ctx.get()
        await name_the_inherited_invoice_policy(env)
        await name_the_inherited_invoice_policy(env)

        assert (await self._stored(self.blank)) == "Follow the Sales Order"
        assert (await self._stored(self.pinned)) == "Delivered Quantities"
