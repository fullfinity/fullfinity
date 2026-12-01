# SPDX-License-Identifier: Apache-2.0
"""Guard: a route with no ``WebPage`` row uses ``_create_dynamic_page``, never its own shim.

``_build_render_context`` is an open extension point — any module may override it and read
attributes off the page it is handed — so "what a page-like object must answer" is a contract
with a single definition (``DynamicPage`` in ``core/routes/web.py``). A route that hand-rolls
its own stand-in freezes that contract at the day it was written, and the next attribute added
to the renderer takes it out with a 500 that nothing else sees.

That has now happened twice: a ``translated()`` added for per-record SEO translation broke the
storefront, and later the events pages, whose shim declared ``meta_title`` (truthy, so the
renderer called ``translated()`` on it) and answered ``None`` for the method — ``'NoneType'
object is not callable`` on every visit to ``/events``.

Pinned here, statically (no DB): no module outside ``core/routes/web.py`` builds a page-like
object of its own. The other half of the contract — that ``DynamicPage`` answers every field
the renderer translates off a page — is pinned beside that renderer, in the website module's
``test_dynamic_page_translation_contract``.
"""

import ast
import glob
import os

import fullfinity
from fullfinity.engine.testing import TestCase

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))
CONTRACT_FILE = "fullfinity/modules/core/routes/web.py"
# The attributes that mark a class as "standing in for a page" — assigning either means the
# object is built to be handed to the render pipeline.
PAGE_MARKERS = {"meta_title", "meta_description"}


class TestDynamicPageContract(TestCase):
    async def test_no_module_rolls_its_own_page_stand_in(self):
        offenders = []
        files = glob.glob(os.path.join(REPO_ROOT, "fullfinity/modules/**/*.py"), recursive=True)
        files += glob.glob(os.path.join(REPO_ROOT, "fullfinity/enterprise/**/*.py"), recursive=True)
        for path in files:
            rel = os.path.relpath(path, REPO_ROOT)
            if rel == CONTRACT_FILE or "/tests/" in rel:
                continue
            try:
                tree = ast.parse(open(path, encoding="utf-8").read())
            except Exception:
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.ClassDef):
                    continue
                assigned = {
                    target.attr
                    for sub in ast.walk(node)
                    if isinstance(sub, ast.Assign)
                    for target in sub.targets
                    if isinstance(target, ast.Attribute)
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "self"
                }
                if assigned & PAGE_MARKERS:
                    offenders.append(f"{rel}:{node.lineno} ({node.name})")

        self.assertEqual(
            offenders,
            [],
            "these classes stand in for a page instead of calling self._create_dynamic_page(...): "
            + ", ".join(offenders),
        )
