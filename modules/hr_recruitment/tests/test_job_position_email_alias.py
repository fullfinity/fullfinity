# SPDX-License-Identifier: Apache-2.0
"""A job position's email alias: an application by email becomes an applicant, the CV kept.

The applicant is the SENDER — "Application for Sales Manager" is a subject line, not a person.

Run: ./fullfinity-server -c config.yaml test --module hr_recruitment -k test_job_position_email_alias
"""
import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestJobPositionEmailAlias(TestCase):
    async def test_an_application_becomes_an_applicant_with_the_cv(self):
        alias = f"careers-{uuid.uuid4().hex[:6]}"
        sender = f"jane-{uuid.uuid4().hex[:6]}@example.test"
        await get_model("Contact").create(name="Jane Doe", email=sender)
        job = (await get_model("JobPosition").create(name="Sales Manager", email_alias=alias))[0]

        route, applicant = await get_model("EmailRoute").route_inbound(
            [f"{alias}@example.test"], sender, "Application for Sales Manager", "Please find my CV.",
            attachments=[("jane-cv.pdf", b"%PDF-1.4 cv")])

        self.assertIsNotNone(route)
        applicant = await get_model("Applicant").filter(id=applicant.id).first()
        self.assertEqual((applicant.name, applicant.email, applicant.job_position_id),
                         ("Jane Doe", sender, job.id))
        files = await get_model("Attachment").filter(model="Applicant", record=applicant.id).all()
        self.assertTrue(any(f.name == "jane-cv.pdf" for f in files), "the CV is kept on the applicant")
