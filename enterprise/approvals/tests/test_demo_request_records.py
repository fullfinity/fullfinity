# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The demo approval requests are about real demo contacts.

They used to carry `record_id: 1` — the archived System contact — because a data file could not
name a record by identifier for a model-plus-id reference, so every one read "Contact #1
(deleted)". The loader's `@ref:<Model>:<identifier>` token resolves the id at import.
"""
from fullfinity.engine.base import get_model, get_param
from fullfinity.engine.testing import TestCase


class TestDemoRequestRecords(TestCase):
    async def test_each_demo_request_points_at_its_named_contact(self):
        if await get_param("demo") != "true":
            self.skipTest("demo data is not loaded")
        expected = {
            "demo_approval_req_pending": "demo_vendor_ironbark_supply",
            "demo_approval_req_approved": "demo_customer_aurora_consulting",
            "demo_approval_req_rejected": "demo_vendor_nexgen_tech",
            "demo_approval_req_cancelled": "demo_customer_summit_works",
        }
        Request = get_model("ApprovalRequest")
        Contact = get_model("Contact")
        for request_ident, contact_ident in expected.items():
            request = await Request.filter(identifier=request_ident).first()
            contact = await Contact.filter(identifier=contact_ident).first()
            self.assertEqual(request.record_id, contact.id, request_ident)
            self.assertEqual(request.record_name, contact.name, request_ident)

    async def test_an_unknown_reference_fails_the_import(self):
        import os
        import tempfile

        path = os.path.join(tempfile.mkdtemp(), "bad_ref.yaml")
        with open(path, "w") as f:
            f.write(
                "- data_type: ApprovalRequest\n"
                "  identifier: test_bad_ref_request\n"
                "  model: Contact\n"
                '  record_id: "@ref:Contact:no_such_contact"\n'
            )
        module = await get_model("Module").filter(identifier="approvals").first()
        with self.assertRaises(Exception) as caught:
            await module.import_view(path, set(), [])
        self.assertIn("no_such_contact", str(caught.exception))
