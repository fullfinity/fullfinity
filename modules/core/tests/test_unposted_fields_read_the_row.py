# SPDX-License-Identifier: Apache-2.0
"""ENGINE: a field the form did not send must still answer from the row.

A ui-effect record is built from what the browser posted, and the browser posts what the form
displays. Plenty of fields are never displayed: ones with a `default=` that only the backend
manages, flags set during create/update, values a bridge maintains. An effect reading one of
those is not doing anything exotic — it is asking about the record it was handed.

The engine already understands this for RELATIONS: it loads the keys a payload omitted,
because "a payload carrying an id refers to a real ROW, so a relation it never mentioned must
still be resolvable from it". That reasoning is about the payload, not about relations, and it
holds word for word for stored scalars. They were simply never included, so they come back
empty — and empty is indistinguishable from a real empty, which is why this goes unnoticed:
`if self.some_flag:` is quietly False for a record whose row says otherwise, and no error is
raised anywhere.

The distinction the engine must keep is between OMITTED and CLEARED: a field the payload never
mentioned reads from the row, while one the payload sent as empty stays empty.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class UnpostedFieldsReadTheRowTest(TestCase):

    async def _contact(self):
        return (await get_model("Contact").create(
            name="Unposted Probe Ltd",
            entity_type="Company",
            street="12 Stored Street",
        ))[0]

    async def test_a_scalar_the_payload_omitted_answers_from_the_row(self):
        Contact = get_model("Contact")
        stored = await self._contact()

        # The shape a ui-effect builds: the id, plus only what the form displays.
        form = await Contact.new({"id": stored.id, "name": "Unposted Probe Ltd"},
                                 init_mode=False)

        self.assertEqual(
            form.street, "12 Stored Street",
            "a field the form never sent read as empty — an effect branching on it takes the "
            "wrong path for a record whose row says otherwise",
        )

    async def test_a_scalar_the_payload_CLEARED_stays_cleared(self):
        """The other half, and the reason this cannot simply always reload.

        Omitted and cleared are opposite statements. If a reload overrode a deliberate clear,
        the user's edit would be silently undone.
        """
        Contact = get_model("Contact")
        stored = await self._contact()

        form = await Contact.new(
            {"id": stored.id, "name": "Unposted Probe Ltd", "street": ""}, init_mode=False
        )

        self.assertEqual(form.street, "", "a field the form cleared must stay cleared")

    async def test_a_relation_the_payload_omitted_still_answers(self):
        """Already true — pinned so a change to the scalar path cannot cost us the relation one."""
        Contact = get_model("Contact")
        parent = (await Contact.create(name="Unposted Parent Ltd"))[0]
        child = (await Contact.create(name="Unposted Child", parent=parent.id))[0]

        form = await Contact.new({"id": child.id, "name": "Unposted Child"}, init_mode=False)
        await form.fetch_related("parent")

        self.assertIsNotNone(form.parent, "a relation the payload omitted must resolve")
        self.assertEqual(form.parent.id, parent.id)
