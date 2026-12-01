# SPDX-License-Identifier: Apache-2.0
"""`Char(url=True)`: a web address is stored with its scheme, on every write path.

A bare host (`acme.com`) gets `https://` so the link it draws as opens. Pinned on each write
path — create, a record update, a queryset update — plus what it must NOT do: rewrite a filter
value, refuse text that is not an address, or touch a plain Char beside it.

Run: ./fullfinity-server -c config.yaml test --module orm_selftest -k test_url_field
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class UrlFieldTest(TestCase):
    async def _entry(self, site, note=""):
        return (await get_model("OrmLinkList").create(site=site, note=note))[0]

    async def _column(self, record):
        await get_model("OrmLinkList").flush("OrmLinkList")
        return await type(self).env.conn.fetchval('SELECT site FROM "ormlinklist" WHERE id = $1', record.id)

    async def test_create_adds_the_scheme(self):
        self.assertEqual(await self._column(await self._entry("acme.com")), "https://acme.com")

    async def test_update_adds_the_scheme(self):
        entry = await self._entry("https://acme.com")
        await entry.update(site="www.acme.co.uk/about")
        self.assertEqual(await self._column(entry), "https://www.acme.co.uk/about")

    async def test_a_queryset_update_adds_the_scheme(self):
        entry = await self._entry("https://acme.com")
        await get_model("OrmLinkList").filter(id=entry.id).update(site="docs.acme.com")
        self.assertEqual(await self._column(entry), "https://docs.acme.com")

    async def test_an_address_with_a_scheme_is_kept(self):
        self.assertEqual(await self._column(await self._entry("http://acme.com/x")), "http://acme.com/x")

    async def test_text_that_is_not_an_address_is_stored_as_typed(self):
        self.assertEqual(await self._column(await self._entry("ask Sam for the link")), "ask Sam for the link")

    async def test_a_plain_char_beside_it_keeps_what_was_typed(self):
        entry = await self._entry("acme.com", note="acme.com")
        self.assertEqual(entry.note, "acme.com")

    async def test_a_filter_value_is_never_rewritten(self):
        entry = await self._entry("acme-filter.com")
        Links = get_model("OrmLinkList")
        self.assertIn(entry.id, [r.id for r in await Links.filter(site__icontains="acme-filter").all()])
        self.assertEqual(
            [r.id for r in await Links.filter(site="https://acme-filter.com").all()], [entry.id]
        )
