# SPDX-License-Identifier: Apache-2.0
"""A recurring entry line is priced in the ENTRY's currency, not the product's.

`RecurringEntryLine.unit_price` is Monetary in `recurring_entry__currency`, and the product
carries its list price in whatever currency it was priced in. Copying one to the other put the
product's number on a line denominated in another — and a recurring entry is a template, so
the wrong figure is not raised once but on every generated document until someone notices.

The rate is deliberately 0.5 ("1 foreign = 0.5 home"), so a home figure DOUBLES: a ratio no
rounding produces by accident.

Run with:
    ./fullfinity-server -c config.yaml test --module invoicing -k test_recurring_entry_currency
"""

from datetime import date

from fullfinity.engine.base import elevate, get_model, get_user_company
from fullfinity.engine.testing import TestCase


class RecurringCurrencyBase(TestCase):

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Currency = get_model("Currency")
        CurrencyRate = get_model("CurrencyRate")

        cls.company = await get_user_company(None)
        await cls.company.fetch_related("currency")
        cls.home = cls.company.currency
        with elevate():
            cls.foreign = await (
                Currency.filter(name__neq=cls.home.name).include_archived().first()
            )
            if cls.foreign and not cls.foreign.active:
                await cls.foreign.update(active=True)
            existing = await CurrencyRate.filter(
                currency=cls.foreign.id, company=cls.company.id, date=date.today()
            ).first()
            if existing:
                await existing.update(rate=0.5)
            else:
                await CurrencyRate.create(
                    currency=cls.foreign.id, company=cls.company.id,
                    rate=0.5, date=date.today(),
                )

        cls.customer = (await get_model("Contact").create(name="Recurring FX Customer"))[0]
        # The line's `product` is a PRODUCT, so its price is the product's own list price,
        # in the product's currency — not a variant's.
        cls.product = (await get_model("Product").create(
            name="Recurring FX Item", sale_price=100.0,
            currency=cls.home.id, track_inventory=False,
        ))[0]
        cls.account = await get_model("Account").resolve_role(
            "default_income", company_id=cls.company.id, required=True
        )


class RecurringEntryCurrencyTest(RecurringCurrencyBase):

    async def test_the_line_price_is_stated_in_the_entrys_currency(self):
        Entry = get_model("RecurringEntry")
        Line = get_model("RecurringEntryLine")

        entry = (await Entry.create(
            name="FX Schedule", contact=self.customer.id, type="Customer Invoice",
            frequency=1, frequency_unit="Months",
            start_date=date.today(), next_date=date.today(),
            currency=self.foreign.id,
        ))[0]
        # Created the way the API, an import or an assistant creates one: the product and
        # nothing it decides. The price is the line's own compute, on every path.
        line = (await Line.create(
            recurring_entry=entry.id, quantity=1.0, account=self.account.id,
            product=self.product.id,
        ))[0]
        line = await Line.filter(id=line.id).first()

        self.assertEqual(
            line.unit_price, 200.0,
            "100.0 here means the product's list price was copied onto a line denominated in "
            "a different currency — and this is a template, so every generated document "
            "inherits it",
        )


class RecurringJournalEntryRateTest(RecurringCurrencyBase):
    """A foreign-currency recurring JOURNAL ENTRY books each occurrence at that occurrence's
    own rate — the spot rate on its transaction date — not a rate stored once, and not at par.

    Two occurrences a month apart, two different rates on file: the same 100 foreign is
    booked as 50 home the first time and 80 the second, and the foreign figure travels on
    each line as `amount_currency`."""

    async def test_each_occurrence_converts_at_its_own_dates_rate(self):
        CurrencyRate = get_model("CurrencyRate")
        Entry = get_model("RecurringEntry")
        Line = get_model("RecurringEntryLine")
        JournalLine = get_model("JournalEntryLine")
        first, second = date(2025, 3, 1), date(2025, 4, 1)
        with elevate():
            for when, rate in ((first, 0.5), (second, 0.8)):
                existing = await CurrencyRate.filter(
                    currency=self.foreign.id, company=self.company.id, date=when
                ).first()
                if existing:
                    await existing.update(rate=rate)
                else:
                    await CurrencyRate.create(
                        currency=self.foreign.id, company=self.company.id, rate=rate, date=when,
                    )
        expense = await get_model("Account").resolve_role(
            "default_expense", company_id=self.company.id, required=True
        )
        journal = await get_model("Journal").resolve_default(self.company.id, "Miscellaneous")
        entry = (await Entry.create(
            name="FX Accrual", company=self.company.id, type="Journal Entry",
            journal=journal.id, frequency=1, frequency_unit="Months",
            start_date=first, next_date=first, currency=self.foreign.id,
        ))[0]
        await Line.create([
            {"recurring_entry": entry.id, "description": "Accrued cost", "account": expense.id,
             "debit": 100.0, "credit": 0.0},
            {"recurring_entry": entry.id, "description": "Accrual", "account": self.account.id,
             "debit": 0.0, "credit": 100.0},
        ])
        entry = await Entry.filter(id=entry.id).first()

        booked = []
        for _ in range(2):
            generated = await entry.generate()
            lines = await JournalLine.filter(entry__id=generated.id).all()
            debit_line = next(line for line in lines if line.debit)
            booked.append((debit_line.debit, debit_line.amount_currency))
            self.assertEqual(
                sum(line.debit for line in lines), sum(line.credit for line in lines),
                "each occurrence must balance in the company's books",
            )
            entry = await Entry.filter(id=entry.id).first()

        self.assertEqual(
            booked, [(50.0, 100.0), (80.0, 100.0)],
            "100 foreign must be booked at each occurrence's own rate (0.5, then 0.8); "
            "(100, 100) means it posted at par",
        )
