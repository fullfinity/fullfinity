# SPDX-License-Identifier: Apache-2.0
"""Every Jinja environment a module builds for its own pages escapes what it prints.

Unescaped output fails silently: a page that prints a visitor's `<script>` renders fine and
runs it. Blog and eLearning shipped with no escaping at all (visitor comments went out as
live HTML), and seven more modules used `select_autoescape()`, which looks right and escapes
nothing for `.jinja` files. Pinned: the tree is clean, and the gate can see both spellings —
a scanner that quietly matches nothing would look identical to a clean tree.
"""

import os
import tempfile
import textwrap

import fullfinity
from fullfinity.engine.autoescape_gate import check_autoescape
from fullfinity.engine.testing import TestCase

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))


class TestAutoescapeGate(TestCase):
    async def test_tree_is_clean(self):
        self.assertEqual(check_autoescape(REPO_ROOT), [])

    def _scan(self, source, subdir="fullfinity/modules/demo_mod/routes"):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, subdir)
            os.makedirs(path)
            with open(os.path.join(path, "pages.py"), "w") as fh:
                fh.write(textwrap.dedent(source))
            return check_autoescape(root)

    async def test_flags_missing_and_select_autoescape(self):
        found = self._scan(
            """
            from jinja2 import Environment, FileSystemLoader, select_autoescape
            a = Environment(loader=FileSystemLoader("t"))
            b = Environment(loader=FileSystemLoader("t"), autoescape=select_autoescape())
            c = Environment(loader=FileSystemLoader("t"), autoescape=False)
            """
        )
        self.assertEqual(len(found), 3, found)

    async def test_accepts_autoescape_true_and_skips_tests(self):
        self.assertEqual(
            self._scan('from jinja2 import Environment\nenv = Environment(autoescape=True)\n'), []
        )
        self.assertEqual(
            self._scan(
                'from jinja2 import Environment, select_autoescape\n'
                'env = Environment(autoescape=select_autoescape(["html", "jinja"]))\n'
            ),
            [],
        )
        self.assertEqual(
            self._scan("from jinja2 import Environment\nenv = Environment()\n",
                       subdir="fullfinity/modules/demo_mod/tests"),
            [],
        )
