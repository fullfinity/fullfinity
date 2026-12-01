# SPDX-License-Identifier: Apache-2.0
"""`html_to_text` / `text_preview` — the text of an HTML message, for a feed row.

The Inbox used to cut a message's MARKUP to 300 characters on the server and strip tags on
the client. A cut that lands inside a tag leaves `<table style="width: 100%; border-col` with
no `>` for the stripper to find, so a transcript email's layout table showed as prose in the
feed. Strip first, then cut — and do it in one place, so the feed, the unread-threads
snippet and the push notification agree on what a message "says".

Run with:
    ./fullfinity-server -c config.yaml test --module core -k text_preview
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import html_to_text, text_preview


class TextPreviewTest(TestCase):
    async def test_tags_go_and_entities_decode(self):
        self.assertEqual(html_to_text("<p>a &amp; b</p>"), "a & b")
        self.assertEqual(html_to_text("<p>One</p><div>Two<br>Three</div>"), "One\nTwo\nThree")

    async def test_stylesheet_and_head_are_not_prose(self):
        html = "<html><head><style>p{color:red}</style></head><body><p>Hello</p></body></html>"
        self.assertEqual(html_to_text(html), "Hello")

    async def test_a_cut_never_leaves_the_tail_of_a_tag(self):
        body = "<p>Hi Rajith, here is a copy of the conversation.</p>" + '<table style="width: 100%; border-collapse: collapse">' + "<tr><td>row</td></tr>" * 50 + "</table>"
        preview = text_preview(body, 60)
        self.assertNotIn("<", preview)
        self.assertNotIn("style", preview)
        self.assertTrue(preview.startswith("Hi Rajith, here is a copy of the conversation. row"))
        self.assertTrue(preview.endswith("…"))
        self.assertLessEqual(len(preview), 61)

    async def test_an_unterminated_tag_is_still_stripped(self):
        self.assertEqual(text_preview('<table style="width: 100%; border-col'), "")

    async def test_a_preview_is_one_line(self):
        self.assertEqual(text_preview("<p>one</p><p>two</p>"), "one two")

    async def test_nothing_in_nothing_out(self):
        self.assertEqual(text_preview(None), "")
        self.assertEqual(text_preview(""), "")
        self.assertEqual(text_preview("plain"), "plain")
