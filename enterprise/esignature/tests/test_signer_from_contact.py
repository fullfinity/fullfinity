# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A signer's name and email come from the contact picked, on every path.

They used to be filled by a form effect, with a partial copy in `create`, so a signer added
through the API with a contact and a typed name kept no email unless it was typed too, and
re-pointing an existing signer at another contact left the old person's address on it — the
signing link would have gone to the wrong inbox.

Run with:
    ./fullfinity-server -c config.yaml test --module esignature -k test_signer_from_contact
"""
import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

from fullfinity.enterprise.esignature.tests.test_signed_documents_private import company_for


class SignerFromContactTest(TestCase):
    async def setUp(self):
        self.company = await company_for(self.env)
        self.request = (await get_model("SignatureRequest").create(
            name="Signer contact test", company=self.company.id))[0]
        self.Signer = get_model("SignatureSigner")

    async def _contact(self, name, email=None):
        tag = uuid.uuid4().hex[:6]
        vals = {"name": f"{name} {tag}"}
        if email:
            vals["email"] = f"{tag}.{email}"
        return (await get_model("Contact").create(**vals))[0]

    async def test_created_with_only_a_contact(self):
        ada = await self._contact("Ada", "ada@test.example")
        signer = (await self.Signer.create(request=self.request.id, contact=ada.id))[0]
        self.assertEqual((signer.name, signer.email), (ada.name, ada.email))

    async def test_typed_values_are_kept(self):
        ada = await self._contact("Ada", "ada@test.example")
        signer = (await self.Signer.create(
            request=self.request.id, contact=ada.id, name="Dr. Ada", email="legal@test.example"))[0]
        self.assertEqual((signer.name, signer.email), ("Dr. Ada", "legal@test.example"))

    async def test_a_contact_without_email_keeps_the_typed_one(self):
        nomail = await self._contact("No Mail")
        signer = (await self.Signer.create(
            request=self.request.id, contact=nomail.id, email="typed@test.example"))[0]
        self.assertEqual((signer.name, signer.email), (nomail.name, "typed@test.example"))

    async def test_changing_the_contact_follows_it(self):
        ada = await self._contact("Ada", "ada@test.example")
        bob = await self._contact("Bob", "bob@test.example")
        signer = (await self.Signer.create(request=self.request.id, contact=ada.id))[0]
        await signer.update(contact=bob.id)
        fresh = await self.Signer.filter(id=signer.id).first()
        self.assertEqual((fresh.name, fresh.email), (bob.name, bob.email))

    async def test_picking_the_contact_on_the_form(self):
        ada = await self._contact("Ada", "ada@test.example")
        on_form = await self.Signer.new({"request": self.request.id, "contact": ada.id})
        on_form, _changed = await on_form.trigger_ui_effects("contact")
        self.assertEqual((on_form.name, on_form.email), (ada.name, ada.email))
