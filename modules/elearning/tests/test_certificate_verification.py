# SPDX-License-Identifier: Apache-2.0
"""The "Verify at" address on a course certificate answers.

Every course certificate prints "Verify at <site>/verify/<token>", and nothing served that
address: whoever was handed the PDF to check it reached a "not found" page. The address is a
public route now, showing whether the certificate is genuine and still valid.

Run: ./fullfinity-server -c config.yaml test --module elearning -k test_certificate_verification
"""

from datetime import timedelta

from fullfinity.engine.base import get_model
from fullfinity.engine.utils import utc_now
from fullfinity.modules.elearning.routes.course import CourseControllerWebsite, elearning_jinja_env
from fullfinity.modules.elearning.tests.test_progression import ElearningTestBase


class TestCertificateVerification(ElearningTestBase):
    async def test_the_printed_address_is_a_public_route(self):
        enrollment = await self._enroll(await self._course(), await self._contact("Verified"))
        printed = (await enrollment.report_certificate_data())["verification_url"]
        info = CourseControllerWebsite.certificate_verify._route_info
        self.assertEqual(info.path, "/verify/{token}")
        self.assertEqual(info.auth, "public")
        self.assertEqual(printed, f"/verify/{enrollment.public_token}")

    async def _page(self, enrollment):
        ctx = await enrollment.report_certificate_data() if enrollment else {}
        return elearning_jinja_env.get_template("certificate_verify.jinja").render(
            enrollment=enrollment, **ctx)

    async def test_a_held_certificate_reads_valid(self):
        enrollment = await self._enroll(await self._course(title="Forklift Safety"),
                                        await self._contact("Holder Person"))
        await enrollment.update(state="Certified", certified_on=utc_now(),
                                certificate_expires_on=utc_now() + timedelta(days=300))
        enrollment = await get_model("Enrollment").filter(id=enrollment.id).first()
        html = await self._page(enrollment)
        self.assertIn("genuine and valid", html)
        self.assertIn("Holder Person", html)
        self.assertIn("Forklift Safety", html)

    async def test_an_expired_certificate_says_so(self):
        enrollment = await self._enroll(await self._course(), await self._contact("Lapsed"))
        await enrollment.update(state="Expired", certified_on=utc_now() - timedelta(days=400))
        enrollment = await get_model("Enrollment").filter(id=enrollment.id).first()
        self.assertIn("has expired", await self._page(enrollment))

    async def test_an_unknown_token_matches_nothing(self):
        self.assertIn("No certificate matches", await self._page(None))
