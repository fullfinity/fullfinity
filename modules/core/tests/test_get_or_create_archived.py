# SPDX-License-Identifier: Apache-2.0
"""An ARCHIVED record counts as existing, so `get_or_create` returns it instead of duplicating.

Archivable models filter to `active=True` by default. That default is right nearly everywhere and
exactly wrong in a lookup that decides whether to INSERT: the query answers "nothing here" for a
record that is plainly there, and a second row appears for a key that already had one — leaving it
owned by two records, one hidden, with the caller working on whichever it just built.

It shipped as install hooks that rebuilt a website menu entry a site had deliberately hidden. Each
upgrade re-created the link (the archived one being invisible to the check), the site's own
takeover archived the new one again, and a dead row accumulated per upgrade — while the visible
symptom was a nav item that would not stay hidden.

Contact is the model under test because it carries no unique constraint on `email`: with one, the
database would have refused the duplicate and the bug would have surfaced as a crash rather than
as silent divergence. Both failure modes are covered below.

Run: ./fullfinity-server -c config.yaml test --module core -k GetOrCreateArchived
"""

import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class GetOrCreateArchivedTest(TestCase):
    def _email(self):
        return f"archived_{uuid.uuid4().hex[:10]}@example.com"

    async def _rows(self, email):
        """Every row for this key, hidden ones included — the ordinary filter cannot see the
        duplicates this test exists to catch."""
        return await get_model("Contact").filter(email=email).include_archived().all()

    async def test_returns_the_archived_record_rather_than_creating_a_second(self):
        Contact = get_model("Contact")
        email = self._email()
        original = (await Contact.create(name="Archived Co", email=email))[0]
        await original.update(active=False)

        found, created = await Contact.get_or_create(email=email, defaults={"name": "Fresh Co"})

        self.assertFalse(created, "it created a duplicate for a key that already had a record")
        self.assertEqual(found.id, original.id)
        self.assertEqual(len(await self._rows(email)), 1, "a second row exists for one key")

    async def test_the_record_comes_back_still_archived(self):
        """It reports what is there; it does not quietly resurrect it. Un-archiving is the
        caller's decision to make, and now a decision they CAN make — before this they were
        handed a different record and never learned the first one existed."""
        Contact = get_model("Contact")
        email = self._email()
        original = (await Contact.create(name="Archived Co", email=email))[0]
        await original.update(active=False)

        found, _ = await Contact.get_or_create(email=email, defaults={"name": "Fresh Co"})
        self.assertFalse(found.active)

    async def test_defaults_do_not_overwrite_the_archived_record(self):
        """`defaults` apply only on create, and finding an archived record is not a create."""
        Contact = get_model("Contact")
        email = self._email()
        original = (await Contact.create(name="Original Name", email=email))[0]
        await original.update(active=False)

        found, _ = await Contact.get_or_create(email=email, defaults={"name": "Fresh Co"})
        self.assertEqual(found.name, "Original Name")

    async def test_repeated_calls_never_accumulate_rows(self):
        """The accumulation this bug caused: once per upgrade, forever."""
        Contact = get_model("Contact")
        email = self._email()
        original = (await Contact.create(name="Archived Co", email=email))[0]
        await original.update(active=False)

        for _ in range(4):
            await Contact.get_or_create(email=email, defaults={"name": "Fresh Co"})

        self.assertEqual(len(await self._rows(email)), 1)

    async def test_an_active_record_is_still_returned_unchanged(self):
        """The ordinary path must be untouched by the archived handling."""
        Contact = get_model("Contact")
        email = self._email()
        original = (await Contact.create(name="Live Co", email=email))[0]

        found, created = await Contact.get_or_create(email=email, defaults={"name": "Fresh Co"})
        self.assertFalse(created)
        self.assertEqual(found.id, original.id)

    async def test_a_missing_record_is_still_created(self):
        Contact = get_model("Contact")
        email = self._email()

        found, created = await Contact.get_or_create(email=email, defaults={"name": "Brand New"})
        self.assertTrue(created)
        self.assertEqual(found.name, "Brand New")
        self.assertTrue(found.active)
