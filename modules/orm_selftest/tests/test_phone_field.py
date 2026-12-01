# SPDX-License-Identifier: Apache-2.0
"""`Char(phone=True)`: one stored form, and every path agrees on it.

A phone number is compared, so the engine stores it as E.164 and converts filter values the
same way. The paths that must agree, each pinned here: create, update, the keyword filter
compiler, the `Q(...)` compiler and an `__in` list. Text that is not a number is never
refused — it is stored as typed. The keyword compiler used to leave
scalar values raw, so `Q(number=X)` and `filter(number=X)` answered differently.

Run: ./fullfinity-server -c config.yaml test --module orm_selftest -k test_phone_field
"""

from fullfinity.engine.Q import Q
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class PhoneFieldTest(TestCase):
    async def _entry(self, number, note=""):
        return (await get_model("OrmPhoneBook").create(number=number, note=note))[0]

    async def _column(self, record):
        await get_model("OrmPhoneBook").flush("OrmPhoneBook")
        return await type(self).env.conn.fetchval('SELECT number FROM "ormphonebook" WHERE id = $1', record.id)

    async def test_create_stores_e164(self):
        entry = await self._entry("+1 (415) 555-0112")
        self.assertEqual(await self._column(entry), "+14155550112")

    async def test_update_stores_e164(self):
        entry = await self._entry("+14155550112")
        await entry.update(number="00 44 20 7946 1023")
        self.assertEqual(await self._column(entry), "+442079461023")

    async def test_a_plain_char_beside_it_keeps_what_was_typed(self):
        entry = await self._entry("+14155550113", note="+1 (415) 555-0113")
        self.assertEqual(entry.note, "+1 (415) 555-0113")

    async def test_keyword_and_q_filters_agree(self):
        entry = await self._entry("+14155550114")
        Book = get_model("OrmPhoneBook")
        by_keyword = [r.id for r in await Book.filter(number="+1 (415) 555-0114").all()]
        by_q = [r.id for r in await Book.filter(Q(number="+1 (415) 555-0114")).all()]
        self.assertEqual(by_keyword, [entry.id])
        self.assertEqual(by_q, [entry.id])

    async def test_an_in_list_compares_in_the_stored_form(self):
        entry = await self._entry("+14155550115")
        found = await get_model("OrmPhoneBook").filter(number__in=["+1 415 555 0115"]).all()
        self.assertEqual([r.id for r in found], [entry.id])

    async def test_a_search_fragment_is_not_rewritten(self):
        entry = await self._entry("+14155550116")
        found = await get_model("OrmPhoneBook").filter(number__icontains="5550116").all()
        self.assertEqual([r.id for r in found], [entry.id])

    async def test_text_that_is_not_a_number_is_kept_as_typed(self):
        entry = await self._entry("ask for Sam")
        self.assertEqual(await self._column(entry), "ask for Sam")
