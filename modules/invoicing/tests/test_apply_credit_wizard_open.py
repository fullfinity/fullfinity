# SPDX-License-Identifier: Apache-2.0
"""Guard: the Apply Credit wizard's OPEN path.

`_get_wizard_metadata` materializes a wizard via `new(init_mode=True)` and serializes the
instance. That means a relational default must be an id or a record — a hand-built
`{"id": ..., "symbol": ...}` dict is rejected by the ManyToOne setter and makes the whole
wizard fail to open. This wizard used to build exactly such a dict for `currency`, and no
test opened it, so the breakage was invisible. These tests drive the real open path with a
real target document + credit note so the `currency` branch actually executes.
"""

from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.engine.api.api import _get_wizard_metadata
from fullfinity.modules.invoicing.tests.test_payment_workflow import PaymentTestBase


class TestApplyCreditWizardOpen(PaymentTestBase):
    async def _posted_credit_note(self, amount=200.0):
        FinancialDocument = get_model("FinancialDocument")
        cn = await FinancialDocument.create(
            type="Credit Note",
            contact=self.customer.id,
            journal=self.sale_journal.id,
            company=self.company.id,
            currency=self.usd.id,
            date=date.today(),
            due_date=date.today(),
        )
        await cn.update(
            lines=[
                [
                    "create",
                    {
                        "description": "Return",
                        "quantity": 1.0,
                        "unit_price": amount,
                        "account": self.income_account.id,
                    },
                ]
            ]
        )
        await cn.post()
        return await FinancialDocument.filter(id=cn.id).first()

    async def test_wizard_opens_with_hydrated_currency(self):
        invoice = await self._create_posted_invoice(total_line_amount=500.0, tax=False)
        credit = await self._posted_credit_note(200.0)

        # Must not raise — this is the regression: a dict assigned to the currency M2O
        # made new() throw and the wizard never opened.
        meta = await _get_wizard_metadata(
            "ApplyCreditWizard",
            {
                "default_target_document": invoice.id,
                "default_credit_document": credit.id,
            },
        )
        defaults = meta["defaults"]

        currency = defaults.get("currency")
        self.assertIsInstance(
            currency,
            dict,
            f"currency must hydrate to an object the widget can render, got {currency!r}",
        )
        self.assertEqual(currency.get("id"), self.usd.id)

        target = defaults.get("target_document")
        target_id = target.get("id") if isinstance(target, dict) else target
        self.assertEqual(target_id, invoice.id)

    async def test_wizard_open_serves_a_composed_view(self):
        """The wizard view must compose (inheritance + process_views), not come back raw."""
        invoice = await self._create_posted_invoice(total_line_amount=500.0, tax=False)
        credit = await self._posted_credit_note(200.0)

        meta = await _get_wizard_metadata(
            "ApplyCreditWizard",
            {
                "default_target_document": invoice.id,
                "default_credit_document": credit.id,
            },
        )
        self.assertIsNotNone(meta.get("view"), "wizard must return a view")
        self.assertTrue(meta["view"]["arch"], "composed wizard arch must be non-empty")
