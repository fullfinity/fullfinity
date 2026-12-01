# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A document filed from a record names that record the way a person reads it.

`res_model`/`res_id` are a class name and a bare id; the form shows
`linked_model_label`/`linked_record_label` instead — the model's label and the
record's display name, "(deleted)" when it is gone, and something readable when
the model's module is not installed.

Run with:
    ./fullfinity-server -c config.yaml test --module documents -k test_document_linked_labels
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.fields import model_label
from fullfinity.engine.testing import TestCase


class TestDocumentLinkedLabels(TestCase):
    async def setUp(self):
        self.Document = get_model("Document")
        self.Contact = get_model("Contact")

    async def _labels(self, docs):
        rows = await self.Document.filter(id__in=[d.id for d in docs]).order_by("id ASC").all()
        return [(r.linked_model_label, r.linked_record_label) for r in rows]

    async def test_labels_resolve_for_a_page(self):
        acme = (await self.Contact.create(name="Acme Linked Labels"))[0]
        globex = (await self.Contact.create(name="Globex Linked Labels"))[0]
        gone = (await self.Contact.create(name="Gone Linked Labels"))[0]
        gone_id = gone.id
        await gone.delete()

        docs = await self.Document.create([
            {"name": "A", "res_model": "Contact", "res_id": acme.id},
            {"name": "B", "res_model": "Contact", "res_id": globex.id},
            {"name": "C", "res_model": "Contact", "res_id": gone_id},
            {"name": "D", "res_model": "NoSuchModelInstalled", "res_id": 7},
            {"name": "E"},
        ])

        contact_label = model_label(self.Contact)
        self.assertEqual(
            await self._labels(docs),
            [
                (contact_label, "Acme Linked Labels"),
                (contact_label, "Globex Linked Labels"),
                (contact_label, "(deleted)"),
                ("No Such Model Installed", "Record #7"),
                ("", ""),
            ],
        )
