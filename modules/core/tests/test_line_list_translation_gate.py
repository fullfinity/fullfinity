# SPDX-License-Identifier: Apache-2.0
"""A setting that holds a list as lines is translated WHOLE, then split.

The catalogue files a shipped default as one string, newlines and all, so `t()` on each line
of a split looks up keys that were never filed: every footer link, plan feature and tick list
rendered in English in every language, with the translation sitting in the catalogue. Nothing
raised, and the English page looked right. Pinned both ways: the tree is clean, and the scan
sees the mistake while leaving a correct template and a split of identifiers alone.

Run: ./fullfinity-server -c config.yaml test --module core -k line_list_translation
"""

import os
import tempfile

import fullfinity
from fullfinity.engine.i18n_gate import scan_line_lists_translated_per_line
from fullfinity.engine.testing import TestCase

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))


def _scan(source: str) -> list:
    with tempfile.TemporaryDirectory() as root:
        folder = os.path.join(root, "fullfinity", "modules", "demo_mod", "templates")
        os.makedirs(folder)
        with open(os.path.join(folder, "section.jinja"), "w") as fh:
            fh.write(source)
        found = scan_line_lists_translated_per_line(root)
    return [lineno for hits in found.values() for lineno, _ in hits]


class TestLineListTranslationGate(TestCase):
    async def test_tree_is_clean(self):
        self.assertEqual(scan_line_lists_translated_per_line(REPO_ROOT), {})

    async def test_sees_each_line_translated(self):
        self.assertEqual(
            _scan(
                "{# for line in x.split('\\n') with t(line) in a comment is not code #}\n"
                "{% for line in settings.points.split('\\n') %}<li>{{ t(line) }}</li>{% endfor %}\n"
            ),
            [2],
        )

    async def test_sees_a_translated_part_of_a_line(self):
        self.assertEqual(
            _scan(
                "{%- for line in (column.links_text or '').split('\\n') %}\n"
                "{%- set parts = line.split('|') %}\n"
                "<a href=\"{{ parts[1] }}\">{{ t(parts[0].strip()) }}</a>\n"
                "{%- endfor %}\n"
            ),
            [1],
        )

    async def test_sees_a_list_set_then_iterated(self):
        self.assertEqual(
            _scan(
                "{%- set lines = (s.features_text or '').split('\\n') | map('trim') | list %}\n"
                "{% for line in lines %}<li>{{ t(line) }}</li>{% endfor %}\n"
            ),
            [1],
        )

    async def test_leaves_a_whole_translation_and_identifier_splits_alone(self):
        self.assertEqual(
            _scan(
                "{% for line in t(settings.points).split('\\n') %}<li>{{ line }}</li>{% endfor %}\n"
                "{% for line in t(column.links_text or '').split('\\n') %}{{ line }}{% endfor %}\n"
                "{%- set wanted = settings.category_order.split('\\n') | map('trim') | list %}\n"
                "{% for url in (row.sources or '').split('\\n') %}<a href=\"{{ url }}\">x</a>{% endfor %}\n"
            ),
            [],
        )
