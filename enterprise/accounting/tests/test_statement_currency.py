# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A bank statement is in its bank account's currency, and its lines in the statement's —
however they arrive.

A bank feed, the import wizard and the API create statements and lines without the form,
whose effects alone used to carry the journal's currency onto the statement and the
statement's onto its lines: a statement for a foreign-currency account came out in the
company's currency, and each line booked in a currency the bank never used.
"""

import uuid
from datetime import date

from fullfinity.engine.base import elevate, get_model, get_user_company
from fullfinity.engine.testing import TestCase


class StatementCurrencyTest(TestCase):

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        tag = uuid.uuid4().hex[:4]
        cls.company = await get_user_company(None)
        await cls.company.fetch_related("currency")
        Currency = get_model("Currency")
        with elevate():
            cls.foreign = await (
                Currency.filter(name__neq=cls.company.currency.name).include_archived()
                .order_by("id ASC").first()
            )
            if not cls.foreign.active:
                await cls.foreign.update(active=True)
        Journal = get_model("Journal")
        cls.home_bank = await Journal.resolve_default(cls.company.id, "Bank")
        sequence = (await get_model("Sequence").create(
            identifier=f"fx_bank_{tag}", prefix=f"FX{tag}-", size=4, next_number=1,
        ))[0]
        cls.foreign_bank = (await Journal.create(
            name=f"FX Bank {tag}", type="Bank", company=cls.company.id,
            currency=cls.foreign.id, numbering_sequence=sequence.id,
        ))[0]

    async def _statement(self, journal, **extra):
        return (await get_model("BankStatement").create(
            name="Statement", journal=journal.id, date_from=date(2026, 1, 1),
            date_to=date(2026, 1, 31), **extra,
        ))[0]

    async def test_a_statement_and_its_lines_take_the_accounts_currency(self):
        Line = get_model("BankStatementLine")
        statement = await self._statement(self.foreign_bank)
        self.assertEqual(statement.currency_id, self.foreign.id)
        line = (await Line.create(
            statement=statement.id, date=date(2026, 1, 5), amount=25.0, description="Fee",
        ))[0]
        self.assertEqual(line.currency_id, self.foreign.id)

        home = await self._statement(self.home_bank)
        self.assertEqual(home.currency_id, self.company.currency.id)

    async def test_a_given_currency_stands_and_the_journal_rederives_it(self):
        statement = await self._statement(self.home_bank, currency=self.foreign.id)
        self.assertEqual(statement.currency_id, self.foreign.id)

        await statement.update(journal=self.foreign_bank.id)
        await statement.update(journal=self.home_bank.id)
        statement = await get_model("BankStatement").filter(id=statement.id).first()
        self.assertEqual(statement.currency_id, self.company.currency.id)

    async def test_the_form_follows_the_journal(self):
        BankStatement = get_model("BankStatement")
        statement = await self._statement(self.home_bank)
        on_form = await BankStatement.new({"id": statement.id, "journal": self.foreign_bank.id}, False)
        on_form, changed = await on_form.trigger_ui_effects("journal")
        self.assertEqual(on_form.currency.id, self.foreign.id)
        self.assertIn("currency", changed)
