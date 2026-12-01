# SPDX-License-Identifier: Apache-2.0
"""No module template formats a date with `.strftime(`.

It prints the US order, English month names and UTC for every reader, and raises nothing —
it looks right to whoever wrote it. Blog, eLearning, the shop's reviews and a custom theme
all did. The gate is pinned both ways: the tree is clean, and the scan can actually see the
mistake (a scanner that matches nothing looks identical to a clean tree).
"""

import os
import tempfile

import fullfinity
from fullfinity.engine.i18n_gate import scan_template_strftime
from fullfinity.engine.testing import TestCase

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))


class TestTemplateStrftimeGate(TestCase):
    async def test_tree_is_clean(self):
        self.assertEqual(scan_template_strftime(REPO_ROOT), {})

    async def test_sees_strftime_but_not_in_comments(self):
        with tempfile.TemporaryDirectory() as root:
            folder = os.path.join(root, "fullfinity", "modules", "demo_mod", "templates")
            os.makedirs(folder)
            with open(os.path.join(folder, "page.jinja"), "w") as fh:
                fh.write(
                    "{# we used to call .strftime( here #}\n"
                    "<p>{{ post.date|date }}</p>\n"
                    "<p>{{ post.date.strftime('%b %d, %Y') }}</p>\n"
                )
            found = scan_template_strftime(root)
        self.assertEqual(list(found.values()), [[(3, "<p>{{ post.date.strftime('%b %d, %Y') }}</p>")]])
