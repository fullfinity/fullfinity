# SPDX-License-Identifier: Apache-2.0
"""Web addresses (`Char(url=True)`): what is stored, and the data pass for rows stored before.

A web address someone types as a bare host is stored with its scheme, so the link it draws as
actually opens; anything that does not read as an address is stored as typed, never refused —
the stance `phone=True` takes. Also the fixture for core ledger entry 58
(`normalize_web_addresses`).
"""
from fullfinity.engine.testing import TestCase


class NormalizeUrlTest(TestCase):

    def test_a_bare_host_gets_https(self):
        from fullfinity.engine.fields import normalize_url

        self.assertEqual(normalize_url("acme.com"), "https://acme.com")
        self.assertEqual(normalize_url(" www.acme.co.uk/about "), "https://www.acme.co.uk/about")
        self.assertEqual(normalize_url("//cdn.acme.com/a.png"), "https://cdn.acme.com/a.png")

    def test_an_address_with_a_scheme_is_kept(self):
        from fullfinity.engine.fields import normalize_url

        for value in ("http://acme.com", "https://acme.com/x?y=1", "mailto:hi@acme.com"):
            self.assertEqual(normalize_url(value), value)

    def test_text_that_is_not_an_address_is_left_alone(self):
        from fullfinity.engine.fields import normalize_url

        for value in ("Acme Inc", "acme", ""):
            self.assertEqual(normalize_url(value), value)

    async def test_a_write_stores_the_normalized_address_and_a_search_does_not(self):
        from fullfinity.engine.base import get_model

        Contact = get_model("Contact")
        contact = (await Contact.create(name="Url Role Probe", website="acme-probe.com"))[0]
        contact = await Contact.filter(id=contact.id).first()
        self.assertEqual(contact.website, "https://acme-probe.com")
        found = await Contact.filter(website__icontains="acme-probe").all()
        self.assertIn(contact.id, [c.id for c in found])

    async def test_rows_stored_before_the_role_get_their_scheme(self):
        """Ledger entry 58: a website written straight to the table as a bare host — as every
        row saved before `url=True` was — is given its `https://`; a full address and text
        that is not an address are left alone; running it again changes nothing."""
        from fullfinity.engine.base import get_model
        from fullfinity.modules.core.migrations import normalize_web_addresses

        env = type(self).env
        Contact = get_model("Contact")
        rows = await Contact.create([
            {"name": "Bare Host Probe"}, {"name": "Full Url Probe"}, {"name": "Not A Url Probe"},
        ])
        table = Contact._table_name
        for record, value in zip(rows, ["bare-host-probe.com", "http://full-probe.com", "Call us"]):
            await env.conn.execute(f'UPDATE "{table}" SET website = $1 WHERE id = $2', value, record.id)
        await normalize_web_addresses(env)
        await normalize_web_addresses(env)
        stored = {
            r["id"]: r["website"]
            for r in await env.conn.fetch(
                f'SELECT id, website FROM "{table}" WHERE id = ANY($1::int[])', [r.id for r in rows]
            )
        }
        self.assertEqual(
            [stored[r.id] for r in rows],
            ["https://bare-host-probe.com", "http://full-probe.com", "Call us"],
        )
