# SPDX-License-Identifier: Apache-2.0
"""The click-tracking redirect goes only where the email itself pointed.

`/api/email/track/click/<id>?url=…` redirected to any address it was handed — an open redirect:
anyone could build a link under our domain that silently lands a victim on a phishing site. A
tracked link now carries a signature of its address; only a matching one redirects. Anything
else gets a page naming where it leads (so emails sent before links were signed still work).
It also decoded the address twice, mangling any link containing a '%'.

Run: ./fullfinity-server -c config.yaml test --module core -k click_tracking
"""
import re
import urllib.parse

from starlette.requests import Request

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.routes.email_tracking import EmailTrackingController


def _request(path, query):
    return Request({"type": "http", "method": "GET", "path": path,
                    "query_string": urllib.parse.urlencode(query).encode(), "headers": []})


class TestClickTrackingRedirect(TestCase):
    async def _click(self, tracking_id, query):
        controller = EmailTrackingController()
        return await controller.track_click(_request(f"/api/email/track/click/{tracking_id}", query),
                                            tracking_id)

    async def test_a_link_the_email_wrapped_redirects_to_its_address(self):
        from fullfinity.engine import config

        had, previous = "BASE_URL" in config.GLOBAL_CONFIG, config.GLOBAL_CONFIG.get("BASE_URL")
        config.GLOBAL_CONFIG["BASE_URL"] = "https://app.test.fullfinity"
        self.addCleanup(lambda: config.GLOBAL_CONFIG.__setitem__("BASE_URL", previous) if had
                        else config.GLOBAL_CONFIG.pop("BASE_URL", None))
        entry = await get_model("Message").queue_email(
            author=await self.ensure_admin_user(),
            contact_emails=["clicks@test.com"], subject="Links", body="<p>x</p>",
            tracking_identifier="click-ok-1", layout="Branded")
        target = "https://example.com/report?q=50%25+off&lang=en"
        wrapped = await entry._wrap_links_for_tracking(f'<a href="{target}">Open</a>')
        href = re.search(r'href="([^"]+)"', wrapped).group(1)
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(href).query))

        response = await self._click("click-ok-1", query)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["location"], target, "the address was altered on the way")

    async def test_a_forged_link_is_not_followed_silently(self):
        response = await self._click("click-forged", {"url": "https://evil.example/login"})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("location", response.headers)
        self.assertIn("evil.example", response.body.decode())

    async def test_an_altered_address_loses_its_signature(self):
        sig = get_model("Message").click_signature("click-alt", "https://example.com/")
        response = await self._click("click-alt", {"url": "https://evil.example/", "sig": sig})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("location", response.headers)

    async def test_a_non_web_address_gets_no_link(self):
        response = await self._click("click-js", {"url": "javascript:alert(1)"})
        self.assertNotIn('href="javascript', response.body.decode())
