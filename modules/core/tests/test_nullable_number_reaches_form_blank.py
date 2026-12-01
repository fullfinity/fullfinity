# SPDX-License-Identifier: Apache-2.0
"""A `nullable` number reaches the form BLANK — and a 0 someone entered reaches it as 0.

`nullable=True` says blank is a value of its own: a coordinate not geocoded, a registered
wage not set (so contributions follow the contract's own pay), a variant price that
inherits the product's. The ORM kept it blank, but everything that hands a record to the
browser turned it into 0 — `serialize` (record, list and flat-row paths alike) and
`Model.new` for a new record's form. So the form showed $0.00 for "not set", and someone
who then typed 0 because the box already said 0 changed what the value meant, silently.

Contact's latitude is the example: 0° is a real latitude (the equator), not "unknown".

Run: ./fullfinity-server -c config.yaml test --module core -k nullable_number_reaches_form_blank
"""

from fullfinity.engine.api.api import build_record_payload
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import serialize, serialize_flat_rows


class NullableNumberReachesFormBlankTest(TestCase):
    async def _contacts(self):
        Contact = get_model("Contact")
        unset = (await Contact.create(name="Not geocoded", email="nullable-num-1@t.test"))[0]
        zero = (await Contact.create(name="On the equator", email="nullable-num-2@t.test", latitude=0.0))[0]
        return unset, zero

    async def test_the_form_payload_keeps_blank_apart_from_zero(self):
        unset, zero = await self._contacts()
        blank = await build_record_payload("Contact", unset.id, ["latitude"], as_dict=True)
        entered = await build_record_payload("Contact", zero.id, ["latitude"], as_dict=True)
        self.assertIsNone(blank["latitude"])
        self.assertEqual(entered["latitude"], 0.0)

    async def test_the_list_paths_keep_blank_apart_from_zero(self):
        await self._contacts()
        Contact = get_model("Contact")
        query = Contact.filter(email__startswith="nullable-num-").order_by("id ASC")
        fields = ["id", "name", "latitude"]
        full = await serialize(await query.all(), fields)
        flat = await serialize_flat_rows(query, Contact, fields)
        self.assertIsNotNone(flat, "stored scalars only — the flat path must engage")
        for rows in (full, flat):
            self.assertEqual([row["latitude"] for row in rows], [None, 0.0])

    async def test_a_new_records_form_starts_blank(self):
        on_form = await get_model("Contact").new({"name": "New"}, False)
        self.assertIsNone(on_form.latitude)
