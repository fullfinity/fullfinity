# SPDX-License-Identifier: Apache-2.0
"""A blank invoice opens: the new-record form computes its totals before it has any lines.

Opening Invoicing → Invoices → New builds an unsaved FinancialDocument with its defaults and
calculated fields (the form's first UI effect). Its totals walk `lines`, which a record nobody
has added a line to yet must present as empty — when it arrived as nothing at all, the form
failed with "'NoneType' object is not iterable" and no invoice could be created from the UI.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestNewInvoiceForm(TestCase):
    async def test_a_blank_customer_invoice_computes_zero_totals(self):
        invoice = await get_model("FinancialDocument").new({"type": "Customer Invoice"})
        self.assertEqual(invoice.total_amount, 0.0)
        self.assertEqual(list(invoice.lines or []), [])

    async def test_a_new_record_collection_is_empty_not_none(self):
        """The cause, pinned at the engine: defaults initialise an untouched collection, and
        it must read back as an empty set — on any model, not only an invoice."""
        entry = await get_model("JournalEntry").new({})
        self.assertIsNotNone(entry.lines)
        self.assertEqual(list(entry.lines), [])

    async def test_a_blank_vendor_bill_computes_zero_totals(self):
        bill = await get_model("FinancialDocument").new({"type": "Vendor Bill"})
        self.assertEqual(bill.total_amount, 0.0)


