# SPDX-License-Identifier: Apache-2.0
"""Guard: a Selection's choices must not depend on the machine that composed them.

`User.timezone` and `Employee.timezone` used to build their choice list from
`pytz.all_timezones` at import time. That made a *schema* fact — the set of legal
stored values, recorded in each module's `schema_baseline.json` — a function of
whichever tzdata the running interpreter happened to carry:

  * a distro-packaged pytz has no bundled zoneinfo and reads the system database,
  * `pip install pytz==<pin>` ships its own bundled copy, frozen at release.

The two disagreed by `America/Coyhaique`. A baseline snapshotted on a dev box
therefore listed a choice CI could not produce, and the append-only schema gate
— correctly — read that as a removed Selection choice and refused the build. The
fix was to pin the list as committed data (`core/timezones.py`); this test keeps
it pinned.

Source-scanned rather than registry-scanned so it covers every module on disk,
not just the ones installed in this run.
"""

import ast
import pathlib

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

from fullfinity.modules.core.timezones import TIMEZONE_CHOICES

SCAN_ROOTS = ("fullfinity/modules", "fullfinity/enterprise", "custom")

# Names that resolve to an ambient, environment-supplied set of zones. A Selection may
# not build its `choices` out of these — the legal value set would then differ between
# a dev box and a release build.
AMBIENT_CHOICE_SOURCES = {
    "all_timezones",
    "all_timezones_set",
    "common_timezones",
    "common_timezones_set",
    "available_timezones",
}


def _ambient_choice_uses():
    """Every `choices=` expression on disk that mentions an ambient timezone source."""
    found = set()
    for root in SCAN_ROOTS:
        root_path = pathlib.Path(root)
        if not root_path.is_dir():
            continue
        for path in root_path.rglob("*.py"):
            if "/tests/" in str(path):
                continue
            try:
                tree = ast.parse(path.read_text())
            except (SyntaxError, UnicodeDecodeError):
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                for kw in node.keywords:
                    if kw.arg != "choices":
                        continue
                    for sub in ast.walk(kw.value):
                        name = sub.id if isinstance(sub, ast.Name) else (
                            sub.attr if isinstance(sub, ast.Attribute) else None
                        )
                        if name in AMBIENT_CHOICE_SOURCES:
                            found.add(f"{path}:{node.lineno}")
    return found


class TestTimezoneChoicesArePinned(TestCase):
    async def test_no_selection_builds_choices_from_ambient_tzdata(self):
        hits = sorted(_ambient_choice_uses())
        self.assertEqual(
            hits,
            [],
            f"These Selection fields build their choices from an ambient timezone source: "
            f"{hits}. The stored value set is schema — it is recorded in "
            f"schema_baseline.json — so deriving it from the machine's tzdata makes the "
            f"append-only schema gate fail wherever that database differs from the one the "
            f"baseline was snapshotted on. Use the committed list in "
            f"fullfinity/modules/core/timezones.py instead.",
        )

    async def test_user_timezone_uses_the_committed_list(self):
        User = get_model("User")
        self.assertEqual(
            list(User._fields["timezone"].choices),
            list(TIMEZONE_CHOICES),
            "User.timezone no longer uses the committed TIMEZONE_CHOICES list.",
        )

    async def test_committed_list_is_well_formed(self):
        self.assertGreater(len(TIMEZONE_CHOICES), 500)
        self.assertEqual(
            len(TIMEZONE_CHOICES),
            len(set(TIMEZONE_CHOICES)),
            "duplicate timezone choices",
        )
        self.assertIn("UTC", TIMEZONE_CHOICES, "the default must be a legal choice")
        underscored = [t for t in TIMEZONE_CHOICES if "_" in t]
        self.assertEqual(
            underscored,
            [],
            f"Timezone choices are displayed verbatim, so they carry spaces rather than "
            f"underscores: {underscored[:5]}",
        )
