# SPDX-License-Identifier: Apache-2.0
"""Fixture test for the purchase `data` ledger hook (schema_changes.yaml).

A `data` entry runs a hand-written hook whose correctness is only checkable by example, so
the schema gate requires a fixture that exercises it on a real database.

Run with:
    ./fullfinity-server -c config.yaml test --module purchase -k test_schema_replay
"""

from datetime import date

from fullfinity.engine.base import Model, env_ctx, get_model
from fullfinity.engine.testing import TestCase

from fullfinity.modules.purchase.migrations import promote_terms_conditions_to_html


class PromotePurchaseTermsToHtmlTest(TestCase):
    """`data` id=2: rewrite plain-text purchase terms — on the order AND in the setting that
    seeds it — as the HTML every reader assumes."""

    async def setUp(self):
        self.PurchaseOrder = get_model("PurchaseOrder")
        self.CompanyConfig = get_model("CompanyConfig")
        Contact = get_model("Contact")
        Currency = get_model("Currency")

        currency = await Currency.filter(name="USD").first() or await Currency.filter().first()
        vendor = (await Contact.create(name="Replay Terms Vendor", is_vendor=True))[0]
        self.order = (await self.PurchaseOrder.create(
            vendor=vendor.id,
            currency=currency.id,
            date=date.today(),
        ))[0]

    async def _write(self, value):
        """Set the field and settle it, so the hook's `UPDATE` sees it.

        `Model.update` buffers a single-record write; ORM reads auto-flush but raw SQL does
        not, and the hook is raw SQL by design (one set-based statement over the whole
        table). A real upgrade never races a buffered write — it runs against committed
        data — so the flush belongs here in the fixture, not in the hook.
        """
        await self.order.update(terms_conditions=value)
        await Model.flush()

    async def _stored(self):
        """Read the column straight from the table — the hook's set-based `UPDATE` leaves
        the ORM's record cache holding the pre-migration value (harmless during a real
        upgrade, which rebuilds caches after it)."""
        env = env_ctx.get()
        table = env.model_registry["PurchaseOrder"]["_table_name"]
        return await env.conn.fetchval(
            f'SELECT terms_conditions FROM "{table}" WHERE id = $1', self.order.id
        )

    async def test_plain_text_keeps_its_clause_breaks(self):
        await self._write("Delivery to the dock only.\nPack on pallets.\n\nInvoice net 30.")

        await promote_terms_conditions_to_html(env_ctx.get())

        assert (await self._stored()) == (
            "<p>Delivery to the dock only.<br>Pack on pallets.</p><p>Invoice net 30.</p>"
        ), (
            "the blank line between clauses has to survive as a paragraph — the portal and "
            "the printed order both render this field as HTML"
        )

    async def test_markup_the_buyer_already_wrote_is_untouched(self):
        already = "<p>Terms</p><ol><li>Net 30</li></ol>"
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

    async def test_a_purchase_agreements_terms_are_promoted_too(self):
        """`PurchaseAgreement.notes` is labelled Terms and holds the same prose."""
        PurchaseAgreement = get_model("PurchaseAgreement")
        Contact = get_model("Contact")
        vendor = (await Contact.create(name="Replay Agreement Vendor", is_vendor=True))[0]
        agreement = (await PurchaseAgreement.create(
            name="Replay Terms Agreement", vendor=vendor.id,
        ))[0]
        await agreement.update(notes="Volume pricing.\n\nReview quarterly.")
        await Model.flush()

        env = env_ctx.get()
        await promote_terms_conditions_to_html(env)

        table = env.model_registry["PurchaseAgreement"]["_table_name"]
        assert await env.conn.fetchval(
            f'SELECT notes FROM "{table}" WHERE id = $1', agreement.id
        ) == "<p>Volume pricing.</p><p>Review quarterly.</p>"

    async def test_the_company_default_setting_is_promoted_too(self):
        """The setting seeds every new order, so leaving it plain would keep re-introducing
        the collapsed text the hook just cleaned up."""
        env = env_ctx.get()
        await self.CompanyConfig.set_value(
            "purchase_terms_conditions",
            "Standard purchasing terms.\n\nGoods inspected on arrival.",
            env.company_id,
        )

        await promote_terms_conditions_to_html(env)

        assert await self.CompanyConfig.get_value(
            "purchase_terms_conditions", env.company_id
        ) == (
            "<p>Standard purchasing terms.</p><p>Goods inspected on arrival.</p>"
        )
