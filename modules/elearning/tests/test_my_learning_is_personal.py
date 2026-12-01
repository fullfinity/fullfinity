# SPDX-License-Identifier: Apache-2.0
"""A learner's My Learning lists their own enrollments — not every colleague's.

The portal scopes a page to the visitor's whole company by default (the person, their
company, its other contacts): right for orders and invoices, which belong to the company.
Training records are personal, so My Learning declares `audience: Person`. Two learners at
one customer used to see each other's courses, progress and certificates.

Run: ./fullfinity-server -c config.yaml test --module elearning -k my_learning_is_personal
"""

from fullfinity.engine.base import InternalError, get_model
from fullfinity.engine.testing import TestCase


class MyLearningIsPersonalTest(TestCase):
    async def setUp(self):
        from fullfinity.modules.portal.routes.portal import PortalController

        self.ctrl = PortalController(request=None)
        Contact = get_model("Contact")
        self.customer = (await Contact.create(name="Learning Co"))[0]
        self.ada = (await Contact.create(name="Ada Learner", parent=self.customer.id))[0]
        self.ben = (await Contact.create(name="Ben Learner", parent=self.customer.id))[0]
        course = (await get_model("Course").create(title="Personal Course"))[0]
        Enrollment = get_model("Enrollment")
        self.ada_enrollment = (await Enrollment.create(course=course.id, student=self.ada.id))[0]
        self.ben_enrollment = (await Enrollment.create(course=course.id, student=self.ben.id))[0]
        documents = await self.ctrl._get_portal_documents()
        self.my_learning = next(c for c in documents.values() if c["model"] == "Enrollment")

    async def _visible(self, doc_config, contact):
        contact_ids = await self.ctrl._get_contact_ids_for_portal(contact)
        return {r.id for r in await self.ctrl._scoped_document_query(doc_config, contact_ids).all()}

    async def test_my_learning_is_scoped_to_the_person(self):
        self.assertEqual(self.my_learning["audience"], "Person")
        visible = await self._visible(self.my_learning, self.ada)
        self.assertIn(self.ada_enrollment.id, visible)
        self.assertNotIn(self.ben_enrollment.id, visible, "a colleague's enrollment is not mine")

    async def test_a_company_page_still_covers_the_company(self):
        # The same visitor, the same records, a page left at the default audience.
        company_page = {**self.my_learning, "audience": "Company"}
        visible = await self._visible(company_page, self.ada)
        self.assertTrue({self.ada_enrollment.id, self.ben_enrollment.id} <= visible)

    async def test_a_plain_list_on_a_person_page_raises(self):
        # An override of the contact list that drops who the visitor is must fail loudly:
        # falling back to the company would show every colleague's records.
        ids = list(await self.ctrl._get_contact_ids_for_portal(self.ada))
        with self.assertRaises(InternalError):
            self.ctrl._scoped_document_query(self.my_learning, ids)
