# SPDX-License-Identifier: Apache-2.0
"""No section template reads a setting whose name is also a dict attribute.

`settings` is a plain dict, and Jinja resolves `foo.bar` as `getattr(foo, "bar")` BEFORE
`foo["bar"]`. So for a setting called `items`, `settings.items` is the dict's own `.items`
method — not the merchant's data. Iterating it fails with "'builtin_function_or_method'
object is not iterable" and the section renders as an error card; a truthiness test on it is
worse, because a bound method is always truthy, so an "is it empty" guard silently passes and
the band draws blank.

The fix at the call site is `settings.get('items')`. This is a scan rather than a convention
because it was already a convention: four of the five theme packs carried a comment
explaining the trap and used `.get()`, and the fifth shipped `settings.items` anyway — a rule
that lives in a comment is kept by whoever read the comment.

Run with:
    ./fullfinity-server -c config.yaml test --module website -k DictAttributeCollision
"""

import glob
import os
import re

from fullfinity.engine.testing import TestCase

# Everything a plain dict answers to. `items`, `values`, `keys`, `get`, `copy`, `update` and
# `pop` are the plausible setting names in that set — but the whole set is the right guard,
# since which ones a template author reaches for is not for this test to guess.
_DICT_ATTRS = sorted(a for a in dir({}) if not a.startswith("_"))

_MODULES_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))))
_PATTERN = re.compile(r"\bsettings\.(" + "|".join(_DICT_ATTRS) + r")\b(?!\s*\()")
_COMMENT = re.compile(r"\{#.*?#\}", re.DOTALL)


class TestDictAttributeCollision(TestCase):
    def test_no_template_reads_a_setting_by_dict_attribute(self):
        templates = sorted(glob.glob(os.path.join(_MODULES_DIR, "*", "templates", "*.jinja")))
        self.assertTrue(templates, "no section templates found — the scan would pass vacuously")

        offenders = []
        for path in templates:
            with open(path, "r", encoding="utf-8") as fh:
                source = fh.read()
            # Blank out `{# … #}` comments rather than skipping comment-looking LINES: the
            # notes explaining this very trap spell out the bad form, and they span several
            # lines, so a first-line check reports the documentation as the defect. Replacing
            # them with same-length whitespace keeps every later line number honest.
            scannable = _COMMENT.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), source)
            for match in _PATTERN.finditer(scannable):
                lineno = scannable.count("\n", 0, match.start()) + 1
                rel = os.path.relpath(path, _MODULES_DIR)
                offenders.append(f"{rel}:{lineno} settings.{match.group(1)}")

        self.assertEqual(
            [], offenders,
            "these read a setting through a dict attribute — use settings.get('<name>'):\n  "
            + "\n  ".join(offenders),
        )
