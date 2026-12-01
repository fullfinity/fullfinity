# SPDX-License-Identifier: Apache-2.0
"""`client_notice()` — telling the user what their request did, on the response.

What must hold:

* inside a request a notice is kept, with its title, colour and copy text;
* outside one (a job, the CLI) there is nobody to tell, and it is dropped — not raised;
* a colour outside the `notify` vocabulary is a developer mistake, and raises;
* the header value is ASCII, whatever script the message is in — a header cannot carry more;
* one request shows a handful at most.
"""

import json

from fullfinity.engine.client_notice import (
    client_notice,
    client_notices_ctx,
    encode_client_notices,
)
from fullfinity.engine.testing import TestCase


class ClientNoticeTest(TestCase):
    def _collect(self, *calls):
        notices = []
        token = client_notices_ctx.set(notices)
        try:
            for args, kwargs in calls:
                client_notice(*args, **kwargs)
        finally:
            client_notices_ctx.reset(token)
        return notices

    async def test_a_notice_is_kept_inside_a_request(self):
        notices = self._collect((("Link ready",), {"title": "Done", "color": "green", "copy": "https://x/1"}))
        self.assertEqual(notices, [{"message": "Link ready", "color": "green", "title": "Done", "copy": "https://x/1"}])

    async def test_outside_a_request_it_is_dropped(self):
        token = client_notices_ctx.set(None)
        try:
            client_notice("Nobody to tell")  # must not raise
        finally:
            client_notices_ctx.reset(token)

    async def test_an_unknown_colour_raises(self):
        with self.assertRaises(ValueError):
            self._collect((("x",), {"color": "purple"}))

    async def test_the_header_is_ascii_in_any_script(self):
        value = encode_client_notices([{"message": "تم إنشاء الرابط", "color": "blue"}])
        value.encode("ascii")
        self.assertEqual(json.loads(value)[0]["message"], "تم إنشاء الرابط")
        self.assertIsNone(encode_client_notices([]))

    async def test_a_request_shows_a_handful_at_most(self):
        notices = self._collect(*[((f"n{i}",), {}) for i in range(20)])
        self.assertEqual(len(notices), 5)
