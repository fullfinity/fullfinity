# SPDX-License-Identifier: Apache-2.0
"""Guard: every SEO field the renderer translates off a page is one a dynamic page answers.

``_build_render_context`` reads the prose SEO fields through ``page.translated("…")`` so the
reader's language is applied per record. A route with no ``WebPage`` row hands it a
``DynamicPage`` instead, which answers those same fields from what its route resolved. The
two lists have to agree: translate a field ``DynamicPage`` doesn't know and every dynamic
page — shop, blog post, checkout, survey, events — loses that meta silently.

Scanned from the renderer's own source, so adding a field to it without teaching
``DynamicPage`` about it fails here rather than on the live site.
"""

import ast
import inspect
import textwrap

from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.routes.web import DynamicPage
from fullfinity.modules.website.routes.web_website import WebControllerWebsite


class TestDynamicPageTranslationContract(TestCase):
    async def test_dynamic_page_answers_every_field_the_renderer_translates(self):
        source = inspect.getsource(WebControllerWebsite._build_render_context)
        translated_fields = sorted({
            node.args[0].value
            for node in ast.walk(ast.parse(textwrap.dedent(source)))
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "translated"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "page"
            and node.args
            and isinstance(node.args[0], ast.Constant)
        })
        self.assertTrue(translated_fields, "expected the renderer to translate page SEO fields")

        page = DynamicPage("A Page", meta_description="Described.", meta_keywords="a, b")
        unanswered = [f for f in translated_fields if page.translated(f) is None]
        self.assertEqual(
            unanswered,
            [],
            "DynamicPage.translated() answers None for fields the renderer reads: "
            + ", ".join(unanswered),
        )
