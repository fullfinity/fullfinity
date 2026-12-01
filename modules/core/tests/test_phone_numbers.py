# SPDX-License-Identifier: Apache-2.0
"""A phone number is stored in ONE form — E.164 — so it can be compared.

The bug this pins: phone fields stored whatever was typed, so "+1 (415) 555-0112" and
"+14155550112" were two different values for one telephone. An SMS opt-out recorded in one
spelling never suppressed the contact stored in the other, and an inbound reply (providers
report E.164) never matched the contact it came from. Nothing raised; messages simply went
to people who had unsubscribed.

`Char(phone=True)` canonicalises on the write path (a national number read in the current
company's country) and on the filter path (a number with its country code), so a write and
a lookup can never disagree. Text that does not read as a number is kept as typed, never
refused.

Also the fixture for core ledger entry 40 (`normalize_phone_numbers`).

Run: ./fullfinity-server -c config.yaml test --module core -k test_phone_numbers
"""

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.migrations import normalize_phone_numbers


class PhoneNumberBase(TestCase):
    async def _country(self, code, name):
        Country = get_model("Country")
        country = await Country.filter(code=code).first()
        if country is None:
            country = (await Country.create(name=name, code=code))[0]
        return country

    async def _company(self, name, country=None):
        return (await get_model("Company").create(name=name, country=country.id if country else None))[0]

    async def _contact(self, phone, **vals):
        return (await get_model("Contact").create(name="Phone Test", phone=phone, **vals))[0]

    async def _stored(self, contact):
        await get_model("Contact").flush("Contact")
        return await type(self).env.conn.fetchval('SELECT phone FROM "contact" WHERE id = $1', contact.id)


class TestStoredForm(PhoneNumberBase):
    async def test_an_international_number_is_stored_in_e164(self):
        contact = await self._contact("+1 (415) 555-0112")
        self.assertEqual(await self._stored(contact), "+14155550112")

    async def test_the_00_international_prefix_is_understood(self):
        contact = await self._contact("00 44 20 7946 1023")
        self.assertEqual(await self._stored(contact), "+442079461023")

    async def test_an_extension_is_kept(self):
        contact = await self._contact("+1 415 555 0112 ext. 23")
        self.assertEqual(await self._stored(contact), "+14155550112;ext=23")

    async def test_a_national_number_is_read_in_the_current_companys_country(self):
        company = await self._company("Phone AU Pty", await self._country("AU", "Australia"))
        with as_company(company.id):
            contact = await self._contact("0412 345 678", company=company.id)
        self.assertEqual(await self._stored(contact), "+61412345678")

    async def test_an_update_is_stored_in_e164_too(self):
        contact = await self._contact("+14155550112")
        await contact.update(phone="+44 20 7946 1023")
        self.assertEqual(await self._stored(contact), "+442079461023")

    async def test_empty_stays_empty(self):
        contact = await self._contact("")
        self.assertIn(await self._stored(contact), ("", None))


class TestUnreadableInputIsKept(PhoneNumberBase):
    """Nothing is refused: a website lead or a checkout address must never be lost over
    how its phone number was written. Text that does not read as a dialable number is
    stored exactly as typed; only those values miss the comparison."""

    async def test_text_that_is_not_a_number_is_stored_as_typed(self):
        contact = await self._contact("ask for Sam")
        self.assertEqual(await self._stored(contact), "ask for Sam")

    async def test_a_local_only_number_is_stored_as_typed(self):
        company = await self._company("Phone US Inc", await self._country("US", "United States"))
        with as_company(company.id):
            contact = await self._contact("555-0100", company=company.id)
        self.assertEqual(await self._stored(contact), "555-0100")

    async def test_a_national_number_without_a_known_country_is_stored_as_typed(self):
        company = await self._company("Phone Nowhere Ltd")
        with as_company(company.id):
            contact = await self._contact(" 0412 345 678 ", company=company.id)
        self.assertEqual(await self._stored(contact), "0412 345 678")


class TestComparison(PhoneNumberBase):
    async def test_a_lookup_in_another_spelling_finds_the_contact(self):
        contact = await self._contact("+14155550112")
        Contact = get_model("Contact")
        found = await Contact.filter(phone="+1 (415) 555-0112").all()
        self.assertIn(contact.id, [c.id for c in found])

    async def test_a_list_lookup_finds_every_spelling(self):
        contact = await self._contact("+1 (415) 555-0113")
        found = await get_model("Contact").filter(phone__in=["+14155550113", "+44 20 7946 1099"]).all()
        self.assertIn(contact.id, [c.id for c in found])

    async def test_a_search_fragment_still_searches(self):
        contact = await self._contact("+14155550114")
        found = await get_model("Contact").filter(phone__icontains="5550114").all()
        self.assertIn(contact.id, [c.id for c in found])


class TestExistingRows(PhoneNumberBase):
    """Ledger entry 40: rows written before `phone=True` are rewritten once."""

    async def test_legacy_spellings_are_rewritten_and_non_numbers_left_as_typed(self):
        env = type(self).env
        typed = await self._contact("+14155550117")
        not_a_number = await self._contact("+14155550118")
        await get_model("Contact").flush("Contact")
        await env.conn.execute('UPDATE "contact" SET phone = $1 WHERE id = $2', "+1 (415) 555-0117", typed.id)
        await env.conn.execute('UPDATE "contact" SET phone = $1 WHERE id = $2', "ask for Sam", not_a_number.id)

        await normalize_phone_numbers(env)

        self.assertEqual(await env.conn.fetchval('SELECT phone FROM "contact" WHERE id = $1', typed.id), "+14155550117")
        self.assertEqual(
            await env.conn.fetchval('SELECT phone FROM "contact" WHERE id = $1', not_a_number.id), "ask for Sam"
        )

    async def test_a_second_run_changes_nothing(self):
        env = type(self).env
        await self._contact("+14155550119")
        await get_model("Contact").flush("Contact")
        await normalize_phone_numbers(env)
        before = await env.conn.fetch('SELECT id, phone FROM "contact" ORDER BY id')
        await normalize_phone_numbers(env)
        self.assertEqual(before, await env.conn.fetch('SELECT id, phone FROM "contact" ORDER BY id'))


class TestRegistryNamesPhoneFields(TestCase):
    """The client draws a phone field with the phone widget (country picker, click-to-call)
    because the model registry says it IS one. Without the flag every phone field falls back
    to a plain text box, silently."""

    async def test_a_phone_field_is_flagged_and_a_plain_char_is_not(self):
        from fullfinity.engine.env import Env

        registry = Env._model_registry.get(type(self).env.db_name) or {}
        fields = (registry.get("Contact") or {}).get("fields") or {}
        self.assertTrue(fields["phone"].get("phone"), "Contact.phone must reach the client as a phone field")
        self.assertFalse(fields["email"].get("phone"))
