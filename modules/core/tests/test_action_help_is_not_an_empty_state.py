# SPDX-License-Identifier: Apache-2.0
"""An action's help banner describes the screen — it is not an empty-list message.

`help_title`/`help_message` render as a banner at the top of the list EVERY time it opens,
whether it holds no records or a thousand; the empty list has its own message underneath. Three
screens wrote the banner as if it were that empty message — "No Licenses", "No Keypairs", "No
scheduling scenarios yet" — so a list full of licences opened under a heading saying there were
none. Nothing fails when that happens, which is why this is a test.

Run: ./fullfinity-server -c config.yaml test --module core -k action_help
"""
import re
from pathlib import Path

import yaml

from fullfinity.engine.testing import TestCase

ROOT = Path(__file__).resolve().parents[4]
EMPTY_STATE = re.compile(r"^\s*(no|nothing|none)\b", re.IGNORECASE)


class TestActionHelpIsNotAnEmptyState(TestCase):
    def test_no_help_banner_reads_like_an_empty_list(self):
        offenders = []
        seen = 0
        # Every YAML file in every module — free, enterprise and custom — not only views/:
        # an action can be declared wherever a module keeps its data.
        for base in ("fullfinity/modules", "fullfinity/enterprise", "custom"):
            for path in sorted((ROOT / base).rglob("*.yaml")):
                if "node_modules" in path.parts:
                    continue
                try:
                    rows = yaml.safe_load(path.read_text(encoding="utf-8"))
                except yaml.YAMLError:
                    continue
                for row in rows if isinstance(rows, list) else []:
                    if not isinstance(row, dict) or row.get("data_type") != "WindowAction":
                        continue
                    for key in ("help_title", "help_message"):
                        text = row.get(key)
                        if text:
                            seen += 1
                            if EMPTY_STATE.match(str(text)):
                                offenders.append(f"{path.relative_to(ROOT)} {row.get('identifier')}: "
                                                 f"{key} {text!r}")
        self.assertGreater(seen, 10, "found almost no help banners — the scan is looking wrong")
        self.assertFalse(offenders, "These banners show on every visit, records or not — "
                                    "describe the screen instead:\n" + "\n".join(offenders))
