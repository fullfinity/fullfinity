# SPDX-License-Identifier: Apache-2.0
"""A page with FAQ sections carries ONE FAQPage block, built from all of them.

The FAQ section emits no structured data on purpose (a page may hold several, and search engines
want one block) and left it to "the page layer" — which never emitted it. So no FAQ on any site
had the markup that lets its answers appear directly in search results.

Run with:
    ./fullfinity-server -c config.yaml test --module website -k test_faq_structured_data
"""
import json
import re

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

from fullfinity.modules.website._template_macros import compile_template
from fullfinity.modules.website.routes.web_website import collect_faq_entries, faq_schema


class TestFaqStructuredData(TestCase):
    def test_the_entries_become_one_faqpage(self):
        schema = faq_schema([{"question": "Is it free?", "answer": "The Free edition is."},
                             {"question": "Can I self-host?", "answer": "Yes."}])
        self.assertEqual(schema["@type"], "FAQPage")
        self.assertEqual([q["name"] for q in schema["mainEntity"]], ["Is it free?", "Can I self-host?"])
        self.assertEqual(schema["mainEntity"][0]["acceptedAnswer"],
                         {"@type": "Answer", "text": "The Free edition is."})
        self.assertIsNone(faq_schema([]))

    def test_the_entries_are_in_the_words_the_visitor_sees(self):
        # The section shows t(question); a page in the visitor's language carries its own
        # translator. Markup that disagreed with the visible text would be mismatched.
        context = {"t": lambda text: f"[ar] {text}"}
        collect_faq_entries({"questions": [{"question": "Is it free?", "answer": "Yes."},
                                           {"question": "  ", "answer": "dropped"}]}, context)
        self.assertEqual(context["faq_entries"], [{"question": "[ar] Is it free?", "answer": "[ar] Yes."}])

    async def test_the_page_template_outputs_it_once_and_safely(self):
        block = await get_model("WebBlock").filter(identifier="web_base_template").first()
        template = compile_template(block.content)
        schema = faq_schema([{"question": "Does </script> break it?", "answer": "No & never."}])
        html = template.render(rendered_blocks=[], page=None, faq_schema=schema, title="T")
        found = re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)
        faq = [json.loads(body) for body in found if '"FAQPage"' in body]
        self.assertEqual(len(faq), 1)
        self.assertEqual(faq[0]["mainEntity"][0]["name"], "Does </script> break it?")
        html = template.render(rendered_blocks=[], page=None, faq_schema=None, title="T")
        self.assertNotIn("FAQPage", html)
