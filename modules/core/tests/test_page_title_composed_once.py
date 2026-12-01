# SPDX-License-Identifier: Apache-2.0
"""Guard: a public page's browser-tab title is composed in ONE place — `_page_title`.

The web controller's `_page_title(page, context)` answers it for every page: "Page | Site",
"Page | Section | Site", or "Typed title | Site" for a title someone typed into the record's SEO
settings (the website module's `automatic_page_title`). A route says only what its page IS — `name=`, `section=`,
and `meta_title=` read from a record's own SEO field.

Every route used to write the title itself, and nothing failed when one got it wrong: the
route-drawn page defaulted its title to its bare name, so the help center, blog, courses,
forum, events, booking and survey pages had no site name while builder pages did, and the
routes that wanted one each spelled it differently ("Cart | Site", "Article — Help Center",
"Category - Blog", "Lesson — Course"). So this scans every `routes/` file and refuses any
write of ``meta_title`` whose value is not a record field read or `_page_title(...)` itself:
no literal, no f-string, no ``t()``, no bare name.
"""

import ast
import glob
import os

import fullfinity
from fullfinity.engine.testing import TestCase

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))
ROUTE_GLOBS = (
    "fullfinity/modules/*/routes/**/*.py",
    "fullfinity/enterprise/*/routes/**/*.py",
    "custom/*/routes/**/*.py",
)


def _allowed(value):
    """A record's own SEO field (``product.website_meta_title``), nothing, or the composer."""
    if isinstance(value, ast.Attribute):
        return True
    if isinstance(value, ast.Constant) and value.value is None:
        return True
    if isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute):
        return value.func.attr == "_page_title"
    if isinstance(value, ast.IfExp):
        return _allowed(value.body) and _allowed(value.orelse)
    if isinstance(value, ast.BoolOp):
        return all(_allowed(v) for v in value.values)
    return False


def offending_title_writes(tree):
    """Line numbers where a route writes ``meta_title`` from something other than a record."""
    lines = []
    for node in ast.walk(tree):
        # f(..., meta_title=<value>)
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg == "meta_title" and not _allowed(kw.value):
                    lines.append(kw.value.lineno)
        # {"meta_title": <value>}
        elif isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values):
                if isinstance(k, ast.Constant) and k.value == "meta_title" and not _allowed(v):
                    lines.append(v.lineno)
        # context["meta_title"] = <value>   /   page.meta_title = <value>
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                is_key = (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.slice, ast.Constant)
                    and target.slice.value == "meta_title"
                )
                # `self.meta_title = meta_title` is the page object storing its own argument.
                is_attr = (
                    isinstance(target, ast.Attribute)
                    and target.attr == "meta_title"
                    and not (isinstance(target.value, ast.Name) and target.value.id == "self")
                )
                if (is_key or is_attr) and not _allowed(node.value):
                    lines.append(node.lineno)
    return lines


class TestPageTitleComposedOnce(TestCase):
    async def test_routes_never_compose_a_page_title(self):
        offenders = []
        for pattern in ROUTE_GLOBS:
            for path in glob.glob(os.path.join(REPO_ROOT, pattern), recursive=True):
                with open(path, encoding="utf-8") as fh:
                    tree = ast.parse(fh.read())
                rel = os.path.relpath(path, REPO_ROOT)
                offenders += [f"{rel}:{n}" for n in offending_title_writes(tree)]
        self.assertEqual(
            offenders,
            [],
            "A route wrote a page title itself. Give the page its `name=` (and `section=` when "
            "it sits inside an app, e.g. section=t(\"Help Center\")) and leave the title to "
            "`_page_title`, which adds the site name the same way on every page. `meta_title=` "
            "is only for a title someone typed into a record's SEO field. Offending sites:\n  "
            + "\n  ".join(offenders),
        )

    async def test_the_gate_sees_each_hand_written_form(self):
        """The scan catches every shape a hand-written title has shipped in, and passes the
        ones a correct route uses — so a green run means something."""
        wrong = [
            'page = self._create_dynamic_page(name, meta_title=name)',
            'page = self._create_dynamic_page("Cart", meta_title=f"Cart | {website.name}")',
            'page = self._create_dynamic_page("Forum", meta_title=t("Forum"))',
            'render_context["meta_title"] = name',
            'mock_page.meta_title = f"{art.title} — Help Center"',
            'self._render_in_chrome(request, path, {"name": f.name, "meta_title": t("Forum")}, "x", {})',
        ]
        right = [
            'page = self._create_dynamic_page(name, section=t("Help Center"))',
            'page = self._create_dynamic_page(p.name, meta_title=product.website_meta_title)',
            'page = self._create_dynamic_page(c.name, meta_title=c.meta_title if c else None)',
            'render_context["meta_title"] = self._page_title(page, render_context)',
            'self.meta_title = meta_title',
        ]
        for source in wrong:
            self.assertTrue(offending_title_writes(ast.parse(source)), source)
        for source in right:
            self.assertEqual(offending_title_writes(ast.parse(source)), [], source)
