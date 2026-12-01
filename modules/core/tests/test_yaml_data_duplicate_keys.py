# SPDX-License-Identifier: Apache-2.0
"""A module data file may not write one key twice in a mapping.

YAML keeps the last of two equal keys without a word, so an action with two `depends:` lost
one (changing load order), an action with two `views:` lists ran on one of them, and a button
with its `groups:` written three times only worked by luck. Nineteen of these shipped. The data
loader now refuses a repeated key; pinned here, together with a sweep proving no shipped data
file carries one.
"""

import glob
import os

import yaml

from fullfinity.engine.testing import TestCase
from fullfinity.engine.yaml_data import load_data_yaml

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))

class TestYamlDataDuplicateKeys(TestCase):
    async def test_repeated_key_raises_naming_it(self):
        text = "- data_type: WindowAction\n  depends: a\n  identifier: x\n  depends: b\n"
        with self.assertRaises(yaml.constructor.ConstructorError) as caught:
            load_data_yaml(text)
        self.assertIn("'depends'", str(caught.exception))
        self.assertIn("line 2", str(caught.exception))

    def test_nested_repeated_key_raises(self):
        with self.assertRaises(yaml.constructor.ConstructorError):
            load_data_yaml("- properties:\n    groups: [a]\n    groups: [b]\n")

    def test_distinct_keys_load_like_safe_load(self):
        text = "- a: 1\n  b: [x, y]\n- a: 2\n"
        self.assertEqual(load_data_yaml(text), yaml.safe_load(text))

    def test_no_shipped_data_file_repeats_a_key(self):
        offenders = []
        roots = ("fullfinity/modules", "fullfinity/enterprise", "custom")
        for root in roots:
            for path in glob.glob(os.path.join(_REPO, root, "*", "*", "*.y*ml")):
                if "/tests/" in path or "/static/" in path:
                    continue
                with open(path, encoding="utf-8") as fh:
                    try:
                        load_data_yaml(fh)
                    except yaml.constructor.ConstructorError as exc:
                        offenders.append(f"{os.path.relpath(path, _REPO)}: {exc.problem}")
                    except yaml.YAMLError:
                        continue
        self.assertEqual(offenders, [], "\n".join(offenders))
