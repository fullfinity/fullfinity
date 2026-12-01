# SPDX-License-Identifier: Apache-2.0
"""The page form shows every page setting, under readable captions.

The Sections tab listed its rows with no view, so its columns fell back to raw field
descriptions written as sentences ("The page this block belongs to"); and the Standalone
Page switch existed on the model but nowhere on the form.
"""

import os

import yaml

from fullfinity.engine.base import get_model
from fullfinity.engine.fields import field_label
from fullfinity.engine.testing import TestCase


def _fields(nodes):
    for node in nodes or []:
        if isinstance(node, dict):
            if node.get("type") == "field":
                yield node
            yield from _fields(node.get("content"))


class TestPageFormSurface(TestCase):
    def _form(self):
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "views", "page_views.yaml")
        with open(path) as fh:
            return next(r for r in yaml.safe_load(fh) if r.get("identifier") == "website_page_form_view")

    def test_standalone_is_on_the_form(self):
        self.assertIn("standalone", {n["name"] for n in _fields(self._form()["arch"])})

    def test_sections_list_has_its_own_view(self):
        blocks = next(n for n in _fields(self._form()["arch"]) if n["name"] == "page_blocks")
        self.assertEqual(blocks["properties"].get("view"), "website_page_section_list_view")

    def test_page_captions_are_labels_not_sentences(self):
        self.assertEqual(field_label(get_model("WebPage"), "slug"), "Slug")
        self.assertEqual(field_label(get_model("WebPageLayout"), "page"), "Page")

    def test_shipped_section_names_are_translatable(self):
        """"Contact Form", "Hero Banner"… are shipped words the builder's library shows."""
        self.assertTrue(get_model("WebsiteSectionTemplate")._fields["name"].translate)
