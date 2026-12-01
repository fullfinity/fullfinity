# SPDX-License-Identifier: Apache-2.0
"""The generic write API decides which of a body's keys may reach the ORM.

Two rules, and the second one is the load-bearing claim:

  - a field that is `readonly` or computed-without-a-setter is not writable through
    the API at all (business logic that legitimately sets one goes through the ORM)
  - the columns the ORM owns on an EXISTING record — its primary key, its `identifier`
    (the stable cross-reference key data files and other records point at) and its
    audit trail — are not writable on an UPDATE

The second rule exists because those are ordinary writable fields: the data loader
authors them at create time, so nothing in the field definitions stops an edit from
re-keying or back-dating a record. A client that echoes a serialized record back into a
save — which the form did, carrying `id: 0` from an unsaved record and the timestamps as
it received them — would do exactly that, silently.

Create is deliberately NOT restricted the same way: importing records with their own
external key and original timestamps is what a data migration does. Only the primary key
is refused on both paths, being an autoincrement column.
"""

from fullfinity.engine.api.api import _strip_uneditable_fields
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class ApiWriteBoundaryTest(TestCase):
    async def test_update_refuses_identity_and_audit_columns(self):
        """An edit cannot re-key or back-date the record it is editing."""
        Contact = get_model("Contact")
        vals = {
            "name": "Renamed",
            "id": 0,
            "identifier": "Contact_smuggled",
            "created_date": "2001-01-01T00:00:00Z",
            "updated_date": "2001-01-01T00:00:00Z",
            "created_by": 1,
            "updated_by": 1,
        }
        _strip_uneditable_fields(Contact, vals, operation="update")
        self.assertEqual(vals, {"name": "Renamed"})

    async def test_create_still_authors_identity_columns(self):
        """An import/data migration authors the external key and the original timestamps."""
        Contact = get_model("Contact")
        vals = {
            "name": "Imported",
            "identifier": "Contact_external_key",
            "created_date": "2001-01-01T00:00:00Z",
        }
        _strip_uneditable_fields(Contact, vals, operation="create")
        self.assertEqual(
            vals,
            {
                "name": "Imported",
                "identifier": "Contact_external_key",
                "created_date": "2001-01-01T00:00:00Z",
            },
        )

    async def test_primary_key_is_refused_on_create_too(self):
        """`id` is autoincrement — a body carrying one got it from somewhere else."""
        Contact = get_model("Contact")
        vals = {"name": "Imported", "id": 0}
        _strip_uneditable_fields(Contact, vals, operation="create")
        self.assertEqual(vals, {"name": "Imported"})

    async def test_computed_and_readonly_fields_still_stripped(self):
        """The original rule is unchanged: display_name is computed with no setter."""
        Contact = get_model("Contact")
        vals = {"name": "Kept", "display_name": "Spoofed"}
        _strip_uneditable_fields(Contact, vals, operation="update")
        self.assertEqual(vals, {"name": "Kept"})

    async def test_an_update_through_the_endpoint_leaves_the_key_intact(self):
        """End to end: the record keeps its identifier and creation date across a save."""
        from fullfinity.engine.api.api import update_record

        Contact = get_model("Contact")
        created = await Contact.create(name="Write Boundary Subject")
        record = created[0]
        original_identifier = record.identifier
        original_created = record.created_date

        await update_record(
            class_name="Contact",
            record_id=record.id,
            request_body={
                "name": "Write Boundary Renamed",
                "identifier": "Contact_smuggled",
                "created_date": "2001-01-01T00:00:00Z",
            },
        )

        reloaded = await Contact.filter(id=record.id).first()
        self.assertEqual(reloaded.name, "Write Boundary Renamed")
        self.assertEqual(reloaded.identifier, original_identifier)
        self.assertEqual(reloaded.created_date, original_created)
