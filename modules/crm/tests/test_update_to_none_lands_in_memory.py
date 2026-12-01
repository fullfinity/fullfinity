# SPDX-License-Identifier: Apache-2.0
"""Clearing a field must land on the record in hand, not only in the database.

`update(field=None)` persisted — the row went NULL — but the record kept returning its
OLD value, while writing a NON-None value to the same field landed correctly. The cause
was a guard meant to stop a resolved relation being downgraded to its bare id:

    getattr(_existing, "id", None) == value

A datetime/date/Decimal/dict in the slot also answers None to `.id`, so on a clear that
read `None == None`, matched, and skipped the write. A relation never hit it (a resolved
record's id is a real int, so a clear compared `5 == None` and applied) — which is exactly
why only non-None writes ever looked right.

The failure shape is the dangerous one: nothing raises, and code that clears a field and
then branches on it silently takes the pre-clear branch.

Run with:
    ./fullfinity-server -c config.yaml test --module crm -k test_update_to_none
"""

from datetime import datetime
from decimal import Decimal

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase


class TestClearingAFieldLandsInMemory(TestCase):
    async def _lead(self, **vals):
        CrmLead = get_model("CrmLead")
        lead = await CrmLead.create(name="Clear-To-None", **vals)
        return lead[0] if not hasattr(lead, "id") else lead

    async def test_clearing_a_datetime_updates_the_record_in_hand(self):
        """A datetime has no `.id`, so it was the shape the guard mismatched on."""
        lead = await self._lead(date_deadline=datetime(2026, 1, 1, 12, 0))
        self.assertIsNotNone(lead.date_deadline)

        await lead.update(date_deadline=None)

        self.assertIsNone(
            lead.date_deadline,
            "the field was cleared in the database but the record still reads the old value",
        )

    async def test_clearing_a_decimal_updates_the_record_in_hand(self):
        """Same guard, same miss — every non-relational object answers None to `.id`."""
        lead = await self._lead(opportunity_amount=1234)
        self.assertEqual(Decimal(str(lead.opportunity_amount or 0)), Decimal("1234"))

        await lead.update(opportunity_amount=None)

        self.assertFalse(
            lead.opportunity_amount,
            "the amount was cleared in the database but the record still reads the old value",
        )

    async def test_clearing_a_char_reads_the_same_as_a_fresh_load(self):
        """Char.from_db_value maps NULL to "" by design, so a cleared Char reads "" — not
        None. What matters is that it no longer reads the PRE-CLEAR value, and that the
        record agrees with one loaded fresh from the row."""
        CrmLead = get_model("CrmLead")
        lead = await self._lead(email_from="before@example.com")

        await lead.update(email_from=None)

        fresh = await CrmLead.filter(id=lead.id).first()
        self.assertFalse(lead.email_from)
        self.assertEqual(lead.email_from, fresh.email_from)

    async def test_writing_a_non_none_value_still_lands(self):
        """The control: normal writes were never broken, so a fix must not regress them."""
        lead = await self._lead(email_from="before@example.com")
        await lead.update(email_from="after@example.com")
        self.assertEqual(lead.email_from, "after@example.com")

    async def test_the_database_agrees_after_a_clear(self):
        """Memory and the row must say the same thing — a fix that only patched memory
        while leaving the row set would pass the tests above and be worse than the bug.

        The write is deferred, so flush it before reading the row with raw SQL (which
        knows nothing about pending writes)."""
        CrmLead = get_model("CrmLead")
        lead = await self._lead(date_deadline=datetime(2026, 1, 1, 12, 0))
        await lead.update(date_deadline=None)
        await CrmLead.flush()

        row = await env_ctx.get().conn.fetchrow(
            f'SELECT date_deadline FROM "{CrmLead._table_name}" WHERE id = $1', lead.id
        )
        self.assertIsNone(row["date_deadline"])
        self.assertIsNone(lead.date_deadline)


class TestClearingARelationLandsInMemory(TestCase):
    """A relation is stored twice in memory: the resolved record under the FIELD name and
    the key under `<field>_id`. A write only names the key column, so the two can disagree."""

    async def _lead_with_contact(self):
        CrmLead = get_model("CrmLead")
        Contact = get_model("Contact")
        contact = (await Contact.create(name="Rel Clear Contact", is_customer=True))[0]
        lead = await CrmLead.create(name="Rel Clear", contact=contact.id)
        lead = lead[0] if not hasattr(lead, "id") else lead
        await lead.fetch_related("contact")
        return lead, contact

    async def test_clearing_a_resolved_m2o_clears_the_resolved_record(self):
        lead, contact = await self._lead_with_contact()
        self.assertEqual(lead.contact.name, "Rel Clear Contact")

        await lead.update(contact=None)

        self.assertFalse(
            lead.contact,
            "the relation was cleared but the record still hands back the old related record",
        )

    async def test_clearing_a_resolved_m2o_clears_the_key(self):
        lead, contact = await self._lead_with_contact()
        await lead.update(contact=None)
        self.assertFalse(lead.contact_id, "the FK key still reads the old id after a clear")

    async def test_the_two_spellings_agree_after_a_clear(self):
        """`contact` and `contact_id` are two views of one fact; they must not disagree."""
        lead, contact = await self._lead_with_contact()
        await lead.update(contact=None)
        resolved_id = lead.contact.id if lead.contact else None
        self.assertEqual(resolved_id, lead.contact_id or None)

    async def test_repointing_a_resolved_m2o_updates_the_resolved_record(self):
        """Not a clear: moving to a DIFFERENT target must also refresh what's resolved."""
        lead, contact = await self._lead_with_contact()
        Contact = get_model("Contact")
        other = (await Contact.create(name="Other Contact", is_customer=True))[0]

        await lead.update(contact=other.id)

        self.assertEqual(lead.contact_id, other.id)
        await lead.fetch_related("contact")
        self.assertEqual(lead.contact.name, "Other Contact")


class TestClearingACollectionLandsInMemory(TestCase):
    """M2M/O2M never reach the scalar write path — they are applied as commands against a
    join table. So the scalar fix says nothing about them; they need their own coverage."""

    async def test_clearing_a_m2m_empties_it_in_memory(self):
        CrmLead = get_model("CrmLead")
        CrmTag = get_model("CrmTag")
        tag = (await CrmTag.create(name="Clear M2M Tag"))[0]

        lead = await CrmLead.create(name="M2M Clear", tags=[["link", [tag.id]]])
        lead = lead[0] if not hasattr(lead, "id") else lead
        await lead.fetch_related("tags")
        self.assertEqual(len(lead.tags or []), 1)

        await lead.update(tags=[["unlink", [tag.id]]])
        await lead.fetch_related("tags")

        self.assertEqual(
            len(lead.tags or []), 0,
            "the link was removed but the record still lists the old tag",
        )

    async def test_clearing_a_o2o_clears_the_resolved_record(self):
        """User.contact is a OneToOne — the same two-spelling storage as a M2O."""
        User = get_model("User")
        Contact = get_model("Contact")
        contact = (await Contact.create(name="O2O Clear Contact", is_customer=True))[0]

        user = await User.create(
            name="O2O Clear User", email="o2o.clear@example.com", contact=contact.id
        )
        user = user[0] if not hasattr(user, "id") else user
        await user.fetch_related("contact")
        self.assertEqual(user.contact.name, "O2O Clear Contact")

        await user.update(contact=None)

        self.assertFalse(
            user.contact,
            "the one-to-one was cleared but the record still hands back the old target",
        )
        self.assertFalse(user.contact_id)
