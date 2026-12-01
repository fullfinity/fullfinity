# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A signing email that fails is never reported as sent.

The invitation and the verification code were both queued inside `except Exception`, so a
mail failure left the sender told "Sent to N signers", the signer marked Sent with no link to
find, and the legal audit trail recording a verification code that never left. Now:

- sending (and reminding) fails with the reason, so nothing is claimed;
- the verification code is not logged as sent unless it was;
- the hand-off to the NEXT signer, which runs inside the previous signer's submission, keeps
  that signature and writes the failure on the request for its owner.

Run with:
    ./fullfinity-server -c config.yaml test --module esignature -k test_mail_failures
"""
import base64
from unittest import mock

import fitz

from fullfinity.engine.base import get_model, get_user_company
from fullfinity.engine.testing import TestCase

from fullfinity.enterprise.esignature.models import _pdf_overlay as ov


async def _failing_mail(*args, **kwargs):
    raise RuntimeError("SMTP relay refused the connection")


class MailFailuresAreNotHidden(TestCase):
    async def setUp(self):
        self.company = await get_user_company(self.env.user) if self.env.user else None
        if self.company is None:
            self.company = await get_model("Company").filter().first()
        self.EmailMessage = get_model("EmailMessage")

    async def _request(self, mode="All at once", signers=1):
        SignatureRequest = get_model("SignatureRequest")
        doc = fitz.open()
        doc.new_page()
        b64 = "t.pdf;application/pdf;base64," + base64.b64encode(doc.tobytes()).decode()
        req = (await SignatureRequest.create(
            name="Mail failure test", signing_mode=mode, document=b64,
            company=self.company.id if self.company else None))[0]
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
        return req, people

    async def test_send_fails_rather_than_claiming_it_sent(self):
        req, _ = await self._request()
        with mock.patch.object(self.EmailMessage, "queue_email", _failing_mail):
            with self.assertRaises(RuntimeError):
                await req.action_send()

    async def test_an_unsent_verification_code_is_not_logged_as_sent(self):
        req, (signer,) = await self._request()
        await req.action_send()
        with mock.patch.object(self.EmailMessage, "queue_email", _failing_mail):
            with self.assertRaises(RuntimeError):
                await req.send_otp(signer)
        logs = await get_model("SignatureLog").filter(
            request=req.id, detail="Verification code sent").all()
        self.assertEqual(logs, [], "the audit trail claims a code was sent that never left")

    async def test_next_signer_invite_failure_keeps_the_signature_and_says_so(self):
        req, (first, second) = await self._request(mode="In order", signers=2)
        await req.action_send()
        req = await get_model("SignatureRequest").filter(id=req.id).first()
        await req.fetch_related("fields")
        mine = [f for f in req.fields if f.role_id == first.role_id]
        values = {str(f.id): base64.b64encode(ov.render_signature_text("Signer 1")).decode()
                  for f in mine}

        with mock.patch.object(self.EmailMessage, "queue_email", _failing_mail):
            await req.submit_signature(first, values, ip="198.51.100.7")

        first = await get_model("SignatureSigner").filter(id=first.id).first()
        self.assertEqual(first.state, "Signed", "the previous signer's signature was lost")
        notes = await get_model("Message").filter(
            model="SignatureRequest", document=req.id, message_type="Note").all()
        self.assertTrue(
            any("invitation email could not be sent" in (n.content or "") for n in notes),
            "the owner was not told the next signer was never invited",
        )
