# SPDX-License-Identifier: Apache-2.0
"""`|toc` reads the headings of an already-rendered fragment, for an on-this-page rail.

A theme that wants a contents list has the article body as a string of HTML and no way to walk it
in Jinja. The two workarounds are both bad: build the rail in the browser, and it is missing from
the served page for a crawler and for anyone without JavaScript; or have the module pass headings
in, and every module that renders prose grows a feature for one theme.

Run: ./fullfinity-server -c config.yaml test --module core -k html_toc
"""

from jinja2 import Environment

from fullfinity.engine.jinja_filters import html_toc, install_display_filters
from fullfinity.engine.testing import TestCase


class TestHtmlTocFilter(TestCase):
    async def test_returns_headings_with_ids_in_document_order(self):
        markup = (
            "<p>Intro</p>"
            '<h2 id="first">What Modular Means</h2><p>a</p>'
            '<h3 id="nested">A Finer Point</h3>'
            '<h2 id="second">The Cross-Module Problem</h2>'
        )
        self.assertEqual(
            html_toc(markup),
            [
                {"level": 2, "id": "first", "text": "What Modular Means"},
                {"level": 3, "id": "nested", "text": "A Finer Point"},
                {"level": 2, "id": "second", "text": "The Cross-Module Problem"},
            ],
        )

    async def test_skips_a_heading_with_no_id(self):
        """A link needs a target.

        Inventing a slug here would emit an anchor pointing at nothing — a rail that looks right
        and goes nowhere, which is worse than a rail with one fewer entry.
        """
        markup = '<h2>Unanchored</h2><h2 id="real">Anchored</h2>'
        self.assertEqual([item["id"] for item in html_toc(markup)], ["real"])

    async def test_levels_narrows_the_depths(self):
        markup = '<h2 id="a">A</h2><h3 id="b">B</h3><h4 id="c">C</h4>'
        self.assertEqual([item["id"] for item in html_toc(markup, levels=[2])], ["a"])
        self.assertEqual([item["id"] for item in html_toc(markup, levels=(2, 3, 4))], ["a", "b", "c"])

    async def test_strips_inline_markup_from_the_text(self):
        """The rail is plain text — a `<code>` span inside a heading must not reach the anchor."""
        markup = '<h2 id="x">Why <code>async</code> <em>matters</em></h2>'
        self.assertEqual(html_toc(markup)[0]["text"], "Why async matters")

    async def test_empty_input_is_an_empty_list(self):
        """A post with no body must not raise — the template asks for the rail unconditionally."""
        for value in (None, "", "<p>No headings here.</p>"):
            self.assertEqual(html_toc(value), [])

    async def test_bound_as_a_filter_on_a_module_environment(self):
        """Reachable from a template, not just importable.

        A module builds its own Environment and gets the display filters through
        `install_display_filters`; a filter that is only importable is one every surface has to
        remember to bind, and an unbound one raises at render time on someone's page.
        """
        env = install_display_filters(Environment())
        rendered = env.from_string(
            "{% for i in body|toc %}[{{ i.id }}]{% endfor %}"
        ).render(body='<h2 id="one">One</h2><h2 id="two">Two</h2>')
        self.assertEqual(rendered, "[one][two]")
