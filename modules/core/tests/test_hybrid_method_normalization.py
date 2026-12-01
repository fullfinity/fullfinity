# SPDX-License-Identifier: Apache-2.0
"""A `@Model.method` invoked classmethod-style with a SINGLE record receives a list.

The `/api/execute` endpoint runs every action classmethod-style with one instance
(`method(instance)`) — never a wrapped list. So the `records` a `@Model.method` body
receives must be a one-element list, so the near-universal `records[0]` (and `for record
in records`) both work, mirroring the instance-style call `record.method()`. Before the fix
a bare record slipped through and `records[0]` raised "'X' object is not subscriptable"
(the Products → View Sales button, and every other action doing `records[0]`).

Run with:
    ./fullfinity-server -c config.yaml test --module core -k "hybrid_method"
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, Model
from fullfinity.engine.models import RecordList


class HybridMethodNormalizationTest(TestCase):
    async def setUp(self):
        Contact = get_model("Contact")
        self.contact = (await Contact.create(name="Hybrid Method Co"))[0]

    async def test_classmethod_style_single_instance_is_listified(self):
        """Model.some_action(instance) → the body sees [instance], so records[0] works."""
        Contact = get_model("Contact")
        seen = {}

        @Model.method
        async def _probe(cls, records):
            seen["is_list"] = isinstance(records, list)
            seen["len"] = len(records)
            # The exact access that used to raise on a bare record.
            seen["first_id"] = records[0].id
            return records[0].id

        # Bind it as the endpoint does: getattr(model_class, name) then call(instance).
        Contact._probe = _probe
        try:
            method = getattr(Contact, "_probe")
            result = await method(self.contact)
        finally:
            del Contact._probe

        self.assertTrue(seen["is_list"])
        self.assertEqual(seen["len"], 1)
        self.assertEqual(seen["first_id"], self.contact.id)
        self.assertEqual(result, self.contact.id)

    async def test_classmethod_style_recordlist_passes_through(self):
        """A real RecordList (bulk call) is untouched — not wrapped into [[...]]."""
        Contact = get_model("Contact")
        other = (await Contact.create(name="Hybrid Method Co 2"))[0]
        captured = {}

        @Model.method
        async def _probe(cls, records):
            captured["len"] = len(records)
            captured["ids"] = [r.id for r in records]
            return len(records)

        Contact._probe = _probe
        try:
            rl = RecordList([self.contact, other])
            result = await getattr(Contact, "_probe")(rl)
        finally:
            del Contact._probe

        self.assertEqual(captured["len"], 2)
        self.assertEqual(set(captured["ids"]), {self.contact.id, other.id})
        self.assertEqual(result, 2)

    async def test_instance_style_still_works(self):
        """record.method() keeps its existing behavior (body sees [record])."""
        Contact = get_model("Contact")
        captured = {}

        @Model.method
        async def _probe(cls, records):
            captured["len"] = len(records)
            # Instance-style unwraps the return (`result[0]`), so return the records.
            return records

        Contact._probe = _probe
        try:
            result = await self.contact._probe()
        finally:
            del Contact._probe

        self.assertEqual(captured["len"], 1)
        self.assertEqual(result.id, self.contact.id)
