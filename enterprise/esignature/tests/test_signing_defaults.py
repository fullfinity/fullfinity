# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The two Sign defaults on the Setup screen do what they say.

"Default Validity" and "Reminder Cadence" were shown on the settings form and read by
nothing: a new request had no expiry date unless someone typed one, and no signer was ever
reminded automatically. Both are pinned here.

Run with:
    ./fullfinity-server -c config.yaml test --module esignature -k test_signing_defaults
"""
import base64
from datetime import date, datetime, timedelta, timezone

import fitz

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.testing import TestCase

from fullfinity.enterprise.esignature.tests.test_signed_documents_private import company_for


def _pdf_b64():
    doc = fitz.open()
    doc.new_page()
    return "t.pdf;application/pdf;base64," + base64.b64encode(doc.tobytes()).decode()


class SigningDefaultsTest(TestCase):
    async def setUp(self):
        self.company = await company_for(self.env)
        self.Request = get_model("SignatureRequest")

    async def _configure(self, **values):
        with as_company(self.company.id):
            conf = await get_model("Configuration").new(values)
            await conf.action_save()

    async def _sent_request(self):
        req = (await self.Request.create(
            name="Reminder Test", document=_pdf_b64(), company=self.company.id))[0]
        role = (await get_model("SignatureRole").create(request=req.id, name="Signer"))[0]
        await get_model("SignatureField").create(request=req.id, role=role.id, field_type="Signature")
        signer = (await get_model("SignatureSigner").create(
            request=req.id, role=role.id, name="Pat Signer", email="pat@test.example"))[0]
        await req.action_send()
        return req, signer

    async def test_new_request_expires_after_default_validity(self):
        await self._configure(esignature_default_expiration_days=14)
        req = (await self.Request.create(name="Validity", company=self.company.id))[0]
        self.assertEqual(req.expiration_date, date.today() + timedelta(days=14))

    async def test_a_chosen_expiry_date_stands(self):
        await self._configure(esignature_default_expiration_days=14)
        chosen = date.today() + timedelta(days=3)
        req = (await self.Request.create(
            name="Chosen", company=self.company.id, expiration_date=chosen))[0]
        self.assertEqual(req.expiration_date, chosen)

    async def test_templates_and_zero_validity_get_no_expiry(self):
        template = (await self.Request.create(
            name="Template", company=self.company.id, is_template=True))[0]
        self.assertIsNone(template.expiration_date)
        await self._configure(esignature_default_expiration_days=0)
        req = (await self.Request.create(name="Never", company=self.company.id))[0]
        self.assertIsNone(req.expiration_date)

    async def test_reminder_goes_out_once_the_cadence_has_passed(self):
        await self._configure(esignature_reminder_days=3)
        req, signer = await self._sent_request()

        # Just invited: nothing is due yet.
        await self.Request.cron_remind()
        signer = await get_model("SignatureSigner").filter(id=signer.id).first()
        self.assertIsNone(signer.reminded_at)

        # Four days later it is.
        await signer.update(sent_at=datetime.now(timezone.utc) - timedelta(days=4))
        await self.Request.cron_remind()
        signer = await get_model("SignatureSigner").filter(id=signer.id).first()
        self.assertIsNotNone(signer.reminded_at)
        events = [l.event for l in await get_model("SignatureLog").filter(request=req.id).all()]
        self.assertIn("Reminded", events)

        # …and not again the next day: the cadence counts from the last reminder.
        reminded_at = signer.reminded_at
        await self.Request.cron_remind()
        signer = await get_model("SignatureSigner").filter(id=signer.id).first()
        self.assertEqual(signer.reminded_at, reminded_at)

    async def test_zero_cadence_sends_no_reminders(self):
        await self._configure(esignature_reminder_days=0)
        _req, signer = await self._sent_request()
        await signer.update(sent_at=datetime.now(timezone.utc) - timedelta(days=30))
        await self.Request.cron_remind()
        signer = await get_model("SignatureSigner").filter(id=signer.id).first()
        self.assertIsNone(signer.reminded_at)
