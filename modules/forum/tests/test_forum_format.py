# SPDX-License-Identifier: Apache-2.0
"""A member's post is escaped before it is formatted — so no text a member types can become
markup a visitor's browser runs.

Run: ./fullfinity-server -c config.yaml test --module forum -k test_forum_format
"""

from fullfinity.engine.testing import TestCase

from fullfinity.modules.forum.models._format import plain_excerpt, render_post_html, slugify


class TestForumFormat(TestCase):
    async def test_html_is_escaped_not_rendered(self):
        out = render_post_html('<script>alert(1)</script><img src=x onerror="alert(2)">')
        self.assertNotIn("<script", out)
        self.assertNotIn("<img", out)
        self.assertIn("&lt;script&gt;", out)

    async def test_javascript_links_are_not_linked(self):
        out = render_post_html("[click](javascript:alert(1)) and javascript:alert(2)")
        self.assertNotIn("href", out)

    async def test_attribute_breakout_in_a_url_stays_inside_the_attribute(self):
        out = render_post_html('see https://example.com/"onmouseover="alert(1)')
        # The quote is escaped, so the href attribute cannot be closed by member text.
        self.assertNotIn('"onmouseover', out)
        self.assertIn('rel="nofollow ugc noopener"', out)

    async def test_member_links_are_nofollow(self):
        out = render_post_html("Docs: https://example.com/guide.")
        self.assertIn('<a href="https://example.com/guide" rel="nofollow ugc noopener" target="_blank">', out)
        # Trailing punctuation belongs to the sentence, not the URL.
        self.assertIn("</a>.", out)

    async def test_markdown_link(self):
        out = render_post_html("Read [the guide](https://example.com/a?b=1&c=2) first")
        self.assertIn('href="https://example.com/a?b=1&amp;c=2"', out)
        self.assertIn(">the guide</a>", out)

    async def test_code_is_verbatim(self):
        out = render_post_html("Run `**not bold**` then:\n```\n<b>x</b> **y**\n```")
        self.assertIn("<code>**not bold**</code>", out)
        self.assertIn("<pre><code>&lt;b&gt;x&lt;/b&gt; **y**</code></pre>", out)

    async def test_unclosed_fence_is_still_code(self):
        out = render_post_html("```\nline one")
        self.assertIn("<pre><code>line one</code></pre>", out)

    async def test_emphasis_quotes_and_lists(self):
        out = render_post_html("**bold** and *italic*\n\n> quoted\n\n- one\n- two")
        self.assertIn("<strong>bold</strong>", out)
        self.assertIn("<em>italic</em>", out)
        self.assertIn("<blockquote><p>quoted</p></blockquote>", out)
        self.assertIn("<ul><li>one</li><li>two</li></ul>", out)

    async def test_paragraphs_and_line_breaks(self):
        out = render_post_html("a\nb\n\nc")
        self.assertEqual(out, "<p>a<br>b</p>\n<p>c</p>")

    async def test_excerpt_is_plain_and_bounded(self):
        text = "**Hello** [link](https://example.com)\n```\ncode\n```\n" + "word " * 100
        out = plain_excerpt(text, 40)
        self.assertNotIn("*", out)
        self.assertNotIn("code", out)
        self.assertTrue(out.startswith("Hello link"))
        self.assertLessEqual(len(out), 41)

    async def test_slugify(self):
        self.assertEqual(slugify("  How do I: invoice in EUR?  "), "how-do-i-invoice-in-eur")
        self.assertEqual(slugify(""), "")
