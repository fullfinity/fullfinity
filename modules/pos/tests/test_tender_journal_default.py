# SPDX-License-Identifier: Apache-2.0
"""A tender type gets the journal its takings post to on every path, not a required blank.

`journal` is `required=True`, and the answer is resolvable — `Journal.resolve_default` already
knows the company's Bank and Cash journals. It is an editable stored compute over `kind`: a
tender created through the API, an import or the form arrives with the journal of its kind; a
kind change re-resolves it — but only over a journal the model would have chosen itself, so a
deliberate pick is never moved.

Run with:
    ./fullfinity-server -c config.yaml test --module pos -k tender_journal
"""

from fullfinity.engine.base import as_company, get_model

# ABSOLUTE: the runner loads a test file with no parent package, so a relative import raises
# at load time — and the run still reports OK, with only the exit code dissenting.
from fullfinity.modules.pos.tests.test_pos_cash_sale import PosTestBase


class TenderJournalDefaultTest(PosTestBase):
    async def _journal_of(self, journal_type):
        return await get_model("Journal").resolve_default(self.company.id, journal_type)

    async def _new(self, vals=None):
        """A new tender as the form opens it, for a user acting for THIS test's company.

        The resolution reads the tender's company, which defaults to the company being acted
        for — in production the one the person works in. The suite's fixture company is not
        the admin's default, so without pinning it the resolver would look in a company with
        no journals and the test would measure the fixture rather than the behaviour.
        """
        with as_company(self.company.id):
            return await self.PosTenderType.new(vals or {})

    async def _create(self, **vals):
        with as_company(self.company.id):
            return (await self.PosTenderType.create(name="Test Tender", company=self.company.id, **vals))[0]

    async def _journal_type(self, tender):
        return (await get_model("Journal").filter(id=tender.journal_id).first()).type

    async def test_a_new_tender_opens_with_a_journal(self):
        tender = await self._new()
        self.assertTrue(tender.journal_id, "a required, resolvable field opened blank")

    async def test_the_default_follows_the_default_kind(self):
        """`kind` defaults to Cash, so a drawer journal is what opens."""
        self.assertEqual(await self._journal_type(await self._new()), "Cash")

    async def test_a_seeded_kind_gets_that_kinds_journal(self):
        """Asserted on the journal TYPE — WHICH Bank journal wins when a company has several is
        `resolve_default`'s business, not this contract's."""
        self.assertEqual(await self._journal_type(await self._new({"kind": "Card"})), "Bank")

    async def test_created_without_a_journal_gets_its_kinds(self):
        """The API / import path: no form ever ran, and the required journal is still filled."""
        self.assertEqual(await self._journal_type(await self._create(kind="Card")), "Bank")
        self.assertEqual(await self._journal_type(await self._create(kind="Cash")), "Cash")

    async def test_an_explicit_journal_is_never_overridden(self):
        misc = await self._journal_of("Miscellaneous")
        if not misc:
            self.skipTest("no Misc journal in this database")
        tender = await self._create(kind="Card", journal=misc.id)
        self.assertEqual(tender.journal_id, misc.id)

    async def test_changing_the_kind_re_resolves_the_journal(self):
        """The case a create-time default cannot cover — and the one that would otherwise
        leave a Cash journal on a Card tender. On the form and through the API alike."""
        cash, bank = await self._journal_of("Cash"), await self._journal_of("Bank")
        if not cash or not bank or cash.id == bank.id:
            self.skipTest("this database has no distinct Cash and Bank journals")
        tender = await self._create(kind="Cash", journal=cash.id)

        with as_company(self.company.id):
            on_form = await self.PosTenderType.new({"id": tender.id, "kind": "Card"}, False)
            on_form, _changed = await on_form.trigger_ui_effects("kind")
        self.assertEqual(await self._journal_type(on_form), "Bank")

        with as_company(self.company.id):
            await tender.update(kind="Card")
        self.assertEqual(await self._journal_type(await self.PosTenderType.filter(id=tender.id).first()), "Bank")

    async def test_a_deliberate_journal_survives_a_kind_change(self):
        """Once someone picks a journal, changing the kind must not move their takings."""
        misc, bank = await self._journal_of("Miscellaneous"), await self._journal_of("Bank")
        if not misc or not bank or misc.id == bank.id:
            self.skipTest("this database has no distinct Misc and Bank journals")
        tender = await self._create(kind="Cash", journal=misc.id)
        with as_company(self.company.id):
            await tender.update(kind="Card")
        fresh = await self.PosTenderType.filter(id=tender.id).first()
        self.assertEqual(fresh.journal_id, misc.id, "a hand-picked journal was overwritten")

    async def test_every_kind_maps_to_a_journal_type(self):
        """A kind with no mapping falls back to Bank/Cash, but a kind this module SHIPS
        should say which it means — the fallback is for kinds other modules contribute."""
        for kind in self.PosTenderType._fields["kind"].choices:
            self.assertIn(kind, self.PosTenderType._KIND_JOURNAL, kind)
