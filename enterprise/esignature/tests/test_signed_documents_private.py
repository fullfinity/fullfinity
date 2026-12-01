# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Executed contracts and signature images are private.

Both used to be stored as PUBLIC attachments, and `/filestore/<action>/<id>` (no login)
serves any public attachment to whoever names its id — ids are sequential, so every executed
contract and every signer's signature was one enumeration away. Now:

- the signed PDF and each signature image are stored private;
- an anonymous filestore request for them is refused;
- a signer gets the PDF only through the token-checked `/sign/<token>/document` route, and
  only once the request is complete;
- the completion email links each signer to that route (never to the filestore);
- `migrations.make_signed_documents_private` (ledger `data` id=1) flips the rows written
  before the fix — this file is that entry's fixture.

Run with:
    ./fullfinity-server -c config.yaml test --module esignature -k test_signed_documents_private
"""
import base64
from unittest import mock

import fitz
from fastapi import HTTPException

from fullfinity.engine.base import MissingError, get_model, get_user_company
from fullfinity.engine.testing import TestCase

from fullfinity.enterprise.esignature.migrations import make_signed_documents_private
from fullfinity.enterprise.esignature.models import _pdf_overlay as ov


class _Request:
    headers: dict = {}
    cookies: dict = {}
    client = None


async def build_request(company, *, signers=1, mode="All at once", name="Privacy test"):
    """A sent request with one Signature field per signer."""
    SignatureRequest = get_model("SignatureRequest")
    doc = fitz.open()
    doc.new_page()
    b64 = "t.pdf;application/pdf;base64," + base64.b64encode(doc.tobytes()).decode()
    req = (await SignatureRequest.create(
        name=name, signing_mode=mode, document=b64,
        company=company.id if company else None))[0]
    people = []
    for n in range(signers):
        role = (await get_model("SignatureRole").create(
            request=req.id, name=f"Signer {n + 1}", sequence=n + 1))[0]
        await get_model("SignatureField").create(
            request=req.id, role=role.id, field_type="Signature",
            page=0, pos_x=0.1, pos_y=0.1 + n * 0.2, width=0.2, height=0.05)
        people.append((await get_model("SignatureSigner").create(
            request=req.id, role=role.id, name=f"Signer {n + 1}",
            email=f"signer{n + 1}@test.example", signing_order=n + 1))[0])
    await req.action_send()
    req = await SignatureRequest.filter(id=req.id).first()
    return req, people


async def sign_as(req, signer):
    req = await get_model("SignatureRequest").filter(id=req.id).first()
    await req.fetch_related("fields")
    values = {str(f.id): base64.b64encode(ov.render_signature_text(signer.name)).decode()
              for f in req.fields if f.role_id == signer.role_id}
    await req.submit_signature(signer, values, ip="198.51.100.7")
    return await get_model("SignatureRequest").filter(id=req.id).first()


async def company_for(env):
    company = await get_user_company(env.user) if env.user else None
    return company or await get_model("Company").filter().first()


class SignedDocumentsArePrivate(TestCase):
    async def setUp(self):
        self.company = await company_for(self.env)
        self.Attachment = get_model("Attachment")

    def _sign_controller(self):
        from fullfinity.enterprise.esignature.routes.sign import SignController
        return SignController()

    async def _completed(self):
        req, (signer,) = await build_request(self.company)
        req = await sign_as(req, signer)
        self.assertEqual(req.state, "Completed")
        return req, signer

    async def test_signed_pdf_and_signature_images_are_stored_private(self):
        req, _ = await self._completed()
        pdf = await self.Attachment.filter(id=req.signed_document).first()
        self.assertFalse(pdf.is_public, "the executed contract is a public attachment")

        await req.fetch_related("fields")
        images = [f.value_signature for f in req.fields if f.value_signature]
        self.assertTrue(images, "no signature image was captured")
        for att in await self.Attachment.filter(id__in=images).all():
            self.assertFalse(att.is_public, "a signer's signature image is a public attachment")

    async def test_anonymous_filestore_request_is_refused(self):
        from fullfinity.modules.core.routes.attachment import AttachmentController

        req, _ = await self._completed()
        with self.assertRaises(HTTPException) as caught:
            await AttachmentController().get_attachment_file(
                _Request(), "view", req.signed_document)
        self.assertEqual(caught.exception.status_code, 401)

    async def test_signer_gets_the_pdf_through_their_token(self):
        req, signer = await self._completed()
        response = await self._sign_controller().sign_document(_Request(), signer.access_token)
        self.assertEqual(response.media_type, "application/pdf")
        self.assertTrue(response.body.startswith(b"%PDF"), "the token route did not serve the PDF")

    async def test_token_route_serves_nothing_before_completion(self):
        _, (signer,) = await build_request(self.company)
        with self.assertRaises(MissingError):
            await self._sign_controller().sign_document(_Request(), signer.access_token)

    async def test_completion_email_links_each_signer_to_their_token_route(self):
        EmailMessage = get_model("EmailMessage")
        sent = []

        async def _capture(*args, **kwargs):
            sent.append(kwargs)

        req, (signer,) = await build_request(self.company)
        with mock.patch.object(EmailMessage, "queue_email", _capture):
            await sign_as(req, signer)

        completion = [m for m in sent if signer.email in (m.get("contact_emails") or [])]
        self.assertTrue(completion, "the signer was not sent the completed document")
        for message in sent:
            self.assertNotIn("/filestore/", message["body"], "an email links the raw filestore")
        self.assertIn(f"/sign/{signer.access_token}/document", completion[-1]["body"])

    async def test_migration_makes_existing_rows_private(self):
        """The `data` ledger entry: rows written public before the fix become private; any
        other public attachment is left alone, and a second run changes nothing."""
        png = base64.b64encode(ov.render_signature_text("Legacy")).decode()
        legacy_pdf = await self.Attachment.create_from_file(
            png, "legacy-signed.pdf", model="SignatureRequest", record=999999001,
            field="signed_document", is_public=True)
        legacy_sig = await self.Attachment.create_from_file(
            png, "legacy-signature.png", model="SignatureField", record=999999002,
            field="value_signature", is_public=True)
        unrelated = await self.Attachment.create_from_file(
            png, "product-photo.png", model="Product", record=999999003,
            field="image", is_public=True)

        await make_signed_documents_private(self.env)
        await make_signed_documents_private(self.env)  # idempotent

        # Read the column itself: the hook writes behind the ORM, as a migration does.
        rows = {r["id"]: r["is_public"] for r in await self.env.conn.fetch(
            "SELECT id, is_public FROM attachment WHERE id = ANY($1::int[])",
            [legacy_pdf, legacy_sig, unrelated])}
        self.assertFalse(rows[legacy_pdf])
        self.assertFalse(rows[legacy_sig])
        self.assertTrue(rows[unrelated], "an unrelated public attachment was changed")
