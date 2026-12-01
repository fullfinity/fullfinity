# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A signer fills one of ITS document's roles, and Send says how to fix a missing one.

The Role picker searched every document's roles, so a list of "Company, Company, Employer,
Company" offered other documents' roles beside this one's. A signer put on one of those got
no fields to fill, and Send then reported this document's own role as unassigned, without
saying where to fix it. Sending also answered with an empty notification.

Run with:
    ./fullfinity-server -c config.yaml test --module esignature -k test_signer_roles
"""
import base64

import fitz

from fullfinity.engine.base import ValidationError, UserError, get_model, get_user_company
from fullfinity.engine.testing import TestCase


class SignerRolesTest(TestCase):
    async def setUp(self):
        self.company = await get_user_company(self.env.user) if self.env.user else None
        if self.company is None:
            self.company = await get_model("Company").filter().first()

    async def _request(self, name="Roles test"):
        doc = fitz.open()
        doc.new_page()
        b64 = "t.pdf;application/pdf;base64," + base64.b64encode(doc.tobytes()).decode()
        req = (await get_model("SignatureRequest").create(
            name=name, document=b64, company=self.company.id if self.company else None))[0]
        role = (await get_model("SignatureRole").create(request=req.id, name="Company"))[0]
        await get_model("SignatureField").create(
            request=req.id, role=role.id, field_type="Signature", required=True,
            page=0, pos_x=0.1, pos_y=0.1, width=0.2, height=0.05)
        return req, role

    async def test_the_role_pickers_offer_this_documents_roles(self):
        self.assertEqual(get_model("SignatureSigner")._fields["role"].filter, "Q(request=_parent.id)")
        self.assertEqual(get_model("SignatureField")._fields["role"].filter, "Q(request=request)")

    async def test_a_signer_cannot_take_another_documents_role(self):
        req, _role = await self._request()
        _other, other_role = await self._request("Another document")
        with self.assertRaises(ValidationError):
            await get_model("SignatureSigner").create(
                request=req.id, role=other_role.id, name="Pat", email="pat@test.example")

    async def test_send_names_the_unfilled_role_and_where_to_fix_it(self):
        req, _role = await self._request()
        second = (await get_model("SignatureRole").create(request=req.id, name="Company 2"))[0]
        await get_model("SignatureSigner").create(
            request=req.id, role=second.id, name="Pat", email="pat@test.example")
        req = await get_model("SignatureRequest").filter(id=req.id).first()
        with self.assertRaises(UserError) as caught:
            await req.action_send()
        self.assertIn("Company", str(caught.exception))
        self.assertIn("Signers tab", str(caught.exception))

    async def test_send_reports_what_it_did(self):
        req, role = await self._request()
        await get_model("SignatureSigner").create(
            request=req.id, role=role.id, name="Pat", email="pat@test.example")
        req = await get_model("SignatureRequest").filter(id=req.id).first()
        result = await req.action_send()
        self.assertEqual(result["type"], "notify")
        self.assertEqual(result["color"], "green")
        self.assertTrue(result["message"])
        self.assertNotIn("notification", result)
