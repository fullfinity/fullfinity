# SPDX-License-Identifier: Apache-2.0
"""Dropping a section in the builder must not delete the page it lands on.

Adding a section doesn't reload the preview — the builder renders the fragment and posts it
into the iframe, where the `section-add` handler in `web_base_template.jinja` inserts it.
That handler used to start by clearing `<main>` whenever the page had no `[data-section-id]`
nodes, on the assumption that a section-less page contains nothing but the "No sections yet"
placeholder.

That assumption holds for an empty website page and for nothing else. A blog post's body is
its article — title, breadcrumb, tags, share row, sidebar — none of which are sections, so
dropping one section on a post erased the entire post. It looked like a rendering bug in the
preview; it was the preview deleting the page.

So the placeholder is now identified by a marker and removed by identity. These are
source-level checks: the handler is JavaScript embedded in a Jinja template served out of the
database, with no DOM to drive here — but the two halves of the contract (who emits the
marker, who removes it) live in two different modules and must not drift apart.
"""

import os
import re

from fullfinity.engine.testing import TestCase

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
_BASE_TEMPLATE = os.path.join(_ROOT, "modules/core/templates/web_base_template.jinja")
_WEB_WEBSITE = os.path.join(_ROOT, "modules/website/routes/web_website.py")

_MARKER = "data-builder-placeholder"


def _read(path):
    with open(path) as fh:
        return fh.read()


def _section_add_handler(source):
    """The body of the `section-add` branch, up to the next `event.data.type` branch."""
    start = source.find("event.data.type === 'section-add'")
    if start == -1:
        return None
    rest = source[start + 1 :]
    end = rest.find("event.data.type ===")
    return rest[:end] if end != -1 else rest


class TestSectionInsertOnlyRemovesThePlaceholder(TestCase):
    def test_the_placeholder_carries_its_marker(self):
        source = _read(_WEB_WEBSITE)
        self.assertIn(
            _MARKER,
            source,
            f"the builder's empty-page placeholder no longer carries {_MARKER!r}, so the "
            f"preview cannot tell it apart from real page content — it will either leave "
            f"the placeholder sitting above the first added section or go back to clearing "
            f"the page to get rid of it.",
        )

    def test_the_handler_removes_the_placeholder_by_marker(self):
        handler = _section_add_handler(_read(_BASE_TEMPLATE))
        self.assertIsNotNone(handler, "the `section-add` message handler is gone")
        self.assertIn(
            _MARKER,
            handler,
            f"the section-add handler no longer looks for {_MARKER!r}; whatever it does "
            f"instead to clear the placeholder is operating on content it cannot identify.",
        )

    def test_the_handler_never_clears_the_container(self):
        """The regression itself: one assignment that deleted a whole blog post."""
        handler = _section_add_handler(_read(_BASE_TEMPLATE))
        self.assertIsNotNone(handler, "the `section-add` message handler is gone")

        wipes = re.findall(r"\.innerHTML\s*=\s*['\"]{2}", handler)
        self.assertEqual(
            wipes,
            [],
            "the section-add handler empties its container's innerHTML. Every page whose "
            "content is not made of sections — a blog post, a product page, a course "
            "lesson — is destroyed in the preview the moment a section is dropped on it. "
            "Remove the placeholder node itself instead.",
        )


class TestASectionLandsWhereItWillBeSaved(TestCase):
    def test_a_post_body_declares_itself_the_sections_root(self):
        """A blog post renders its sections into its article, not into <main> — without the
        marker the preview drops a new section below the tags and sidebar, somewhere it will
        never appear once saved."""
        post_template = os.path.join(_ROOT, "modules/blog/templates/blog_post.jinja")
        if not os.path.exists(post_template):
            self.skipTest("blog module not present in this install")

        source = _read(post_template)
        self.assertIn(
            "data-sections-root",
            source,
            "the blog post template no longer marks the element that holds post_content, "
            "so a newly added section previews in the wrong place on every post",
        )

    def test_the_handler_honours_the_sections_root(self):
        handler = _section_add_handler(_read(_BASE_TEMPLATE))
        self.assertIsNotNone(handler, "the `section-add` message handler is gone")
        self.assertIn(
            "data-sections-root",
            handler,
            "the section-add handler ignores a template's declared sections root and will "
            "insert into <main> regardless",
        )
