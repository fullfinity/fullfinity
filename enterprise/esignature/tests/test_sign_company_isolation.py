# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A document's roles, signers, fields and log belong to the document's company.

`SignatureRequest` declared a company, but its children did not, and a model without one
is not isolated at all: a user whose selection was company A read every company's signer
names, emails and signing IPs, roles and placed fields (managers have no record rule to
narrow them). The field editor also saved roles by whatever id the browser sent, so a
draft's save could rename and recolour another document's role — sent or completed, any
company — and link fields to it.

Now each child follows its document's company, the editor accepts only the document's own
roles, and roles and fields are frozen with the document once it is sent (the signer's
values excepted).

Run: ./fullfinity-server -c config.yaml test --module esignature -k test_sign_company_isolation
"""
import base64
import json

import fitz

from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.testing import TestCase

from fullfinity.enterprise.esignature.tests.test_signed_documents_private import (
    build_request, company_for,
)


class _Request:
    headers: dict = {}
    cookies: dict = {}
    client = None

    def __init__(self, body=None):
        self._body = body or {}

    async def json(self):
        return json.loads(json.dumps(self._body))


async def draft_request(company, name="Draft doc"):
    doc = fitz.open()
    doc.new_page()
    b64 = "t.pdf;application/pdf;base64," + base64.b64encode(doc.tobytes()).decode()
    req = (await get_model("SignatureRequest").create(
        name=name, document=b64, company=company.id))[0]
    role = (await get_model("SignatureRole").create(request=req.id, name="Customer", sequence=1))[0]
    return req, role


class TestSignChildrenFollowTheirCompany(TestCase):
    async def setUp(self):
        self.company = await company_for(self.env)
        self.other = (await get_model("Company").create(name="Other Sign Co"))[0]

    async def test_another_companys_signers_and_roles_are_not_readable(self):
        # "Mine" is the role user's own company — the one act_as_role selects for them.
        manager = await self.role_user("esignature_manager")
        await manager.fetch_related("default_company")
        self.assertNotEqual(manager.default_company_id, self.other.id)
        mine, _ = await build_request(manager.default_company, name="Ours")
        theirs, _ = await build_request(self.other, name="Theirs")
        # Both owned by the manager, so the record rules (own requests) admit both and the
        # only difference left between them is the company.
        for req in (mine, theirs):
            await req.update(user=manager.id)

        async with self.act_as_role("esignature_manager"):
            for model in ("SignatureSigner", "SignatureRole", "SignatureField", "SignatureLog"):
                Model = get_model(model)
                self.assertGreater(
                    await Model.filter(request=mine.id).count(), 0,
                    f"{model}: the user's own company's rows vanished too",
                )
                self.assertEqual(
                    await Model.filter(request=theirs.id).count(), 0,
                    f"{model}: rows of another company's document are readable",
                )


class TestFieldEditorKeepsToItsOwnDocument(TestCase):
    async def setUp(self):
        self.company = await company_for(self.env)

    def _controller(self):
        from fullfinity.enterprise.esignature.routes.sign import SignController
        return SignController()

    async def test_another_documents_role_is_not_renamed(self):
        draft, own_role = await draft_request(self.company)
        _, foreign_role = await draft_request(self.company, name="Someone else's")

        await self._controller().prepare_save(_Request({
            "roles": [{"id": own_role.id, "name": "Customer"},
                      {"id": foreign_role.id, "name": "Hijacked", "color": "#000000"}],
            "fields": [],
        }), draft.id)

        foreign = await get_model("SignatureRole").filter(id=foreign_role.id).first()
        self.assertEqual(foreign.name, "Customer", "a draft's save renamed another document's role")

    async def test_a_field_cannot_be_linked_to_another_documents_role(self):
        draft, own_role = await draft_request(self.company)
        _, foreign_role = await draft_request(self.company, name="Someone else's")

        with self.assertRaises(UserError):
            await self._controller().prepare_save(_Request({
                "roles": [{"id": own_role.id, "name": "Customer"}],
                "fields": [{"role_id": foreign_role.id, "type": "Signature", "page": 0}],
            }), draft.id)
        self.assertEqual(
            await get_model("SignatureField").filter(role=foreign_role.id).count(), 0)

    async def test_own_and_new_roles_still_save(self):
        draft, own_role = await draft_request(self.company)

        await self._controller().prepare_save(_Request({
            "roles": [{"id": own_role.id, "name": "Client"}, {"id": -1, "name": "Witness"}],
            "fields": [{"role_id": own_role.id, "type": "Signature", "page": 0},
                       {"role_id": -1, "type": "Signature", "page": 0}],
        }), draft.id)

        roles = await get_model("SignatureRole").filter(request=draft.id).all()
        self.assertEqual(sorted(r.name for r in roles), ["Client", "Witness"])
        self.assertEqual(await get_model("SignatureField").filter(request=draft.id).count(), 2)


class TestSentDocumentSetupIsFrozen(TestCase):
    async def setUp(self):
        self.company = await company_for(self.env)

    async def test_a_sent_documents_role_cannot_be_edited(self):
        req, _ = await build_request(self.company, name="Sent one")
        role = (await get_model("SignatureRole").filter(request=req.id).all())[0]

        async with self.act_as_role("esignature_manager"):
            with self.assertRaises(Exception):
                await role.update(name="Renamed after sending")

        role = await get_model("SignatureRole").filter(id=role.id).first()
        self.assertNotEqual(role.name, "Renamed after sending")
