# SPDX-License-Identifier: Apache-2.0
"""A relational setting must SAY what leaving it blank does — by resolving, or in words.

A relational setting is an OVERRIDE, so blank is its normal state. That is correct and
INVISIBLE: the user sees an empty required-looking picker and reasonably concludes the app
shipped mis-seeded (which is exactly the report that prompted this test — an empty Barcode
Rule Set on a fresh DB, where scanning worked the whole time).

There are two honest ways to answer that, and every relational setting must pick one:

  * declare a **resolver** — a callable ``default=``, evaluated on read and never stored, so
    consumers get a real value AND the settings form generates a placeholder naming the
    record it currently resolves to (see `Model._default_is_resolver`). Preferred: it also
    removes the fallback each consumption site would otherwise re-implement for itself;
  * or, when blank genuinely means *nothing* rather than *work it out* ("no default sale
    tax", "nobody in particular chases overdue payments"), author a ``placeholder`` on the
    picker saying so. A resolver cannot express that, and shouldn't be invented to.

What is banned is neither: a bare empty picker that reads as a seeding bug. The static view
gate cannot catch it (it has no model metadata, so it cannot tell a relational setting from a
scalar one), hence this test.

Scalar settings are deliberately NOT covered: ``Boolean(default=False)`` /
``Integer(default=25)`` / ``Selection(default="Test")`` declare a real default that
``get_config`` returns, so they have nothing to explain.
"""

import ast
import pathlib
import re

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

# .../fullfinity/modules/core/tests/<this file> → the repo root.
ROOT = pathlib.Path(__file__).resolve().parents[4]
RELATIONAL = {"ManyToOne", "OneToOne", "ManyToMany"}

# Settings that no code reads at all — they render on the form and drive nothing, so there
# is no honest placeholder to write for them ("resolves automatically" would be a lie; so
# would "leave blank for none", since a value does nothing either). They violate the
# separate "No orphan settings" rule and the fix is to wire them up or remove them.
#
# This set may only ever SHRINK — pinned by `test_orphan_exemptions_only_shrink` below so a
# new setting cannot be parked here instead of being given a placeholder.
_ORPHAN_SETTINGS_PENDING = frozenset()


def _relational_settings():
    """{field_name: "module/path.py"} for every relational company_scoped setting."""
    found = {}
    for path in ROOT.joinpath("fullfinity").rglob("*.py"):
        if "/tests/" in str(path):
            continue
        source = path.read_text()
        if "Configuration" not in source:
            continue
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
            body = ast.get_source_segment(source, cls) or ""
            # The base transient itself, plus every module that extends it.
            is_config = cls.name == "Configuration" or '__inherit__ = "Configuration"' in body
            if not is_config:
                continue
            for stmt in cls.body:
                if not isinstance(stmt, ast.Assign) or not isinstance(stmt.value, ast.Call):
                    continue
                func = stmt.value.func
                kind = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
                if kind not in RELATIONAL:
                    continue
                if not any(k.arg == "company_scoped" for k in stmt.value.keywords):
                    continue
                for target in stmt.targets:
                    if isinstance(target, ast.Name):
                        found[target.id] = str(path.relative_to(ROOT))
    return found


def _field_nodes(field_name):
    """Every authored `- type: field` block bound to `field_name` in a settings view."""
    blocks = []
    for path in ROOT.joinpath("fullfinity").rglob("views/*.yaml"):
        text = path.read_text()
        if "settingsRow" not in text and "settingsPanel" not in text:
            continue
        for match in re.finditer(r"^(\s*)- type: field\n(?:\1 .*\n)*", text, re.M):
            block = match.group(0)
            if re.search(rf"name:\s*{re.escape(field_name)}\s*$", block, re.M):
                blocks.append((str(path.relative_to(ROOT)), block))
    return blocks


class SettingsPlaceholderContractTest(TestCase):
    async def test_relational_settings_declare_a_placeholder(self):
        settings = _relational_settings()
        self.assertTrue(settings, "scanner found no relational settings — it has broken")

        Configuration = get_model("Configuration")
        missing = []
        for name, declared_in in sorted(settings.items()):
            if name in _ORPHAN_SETTINGS_PENDING:
                continue
            # A resolver answers for itself — the form generates a placeholder naming what
            # it currently resolves to, so nothing has to be authored in the view.
            if Configuration._is_resolver_field(Configuration._fields.get(name)):
                continue
            for view_path, block in _field_nodes(name):
                if "placeholder:" not in block:
                    missing.append(f"  {name} ({declared_in}) rendered in {view_path}")

        self.assertEqual(
            missing,
            [],
            "A relational setting is left blank on purpose, so it must say what blank does. "
            "Give it a resolver — a callable `default=`, which also feeds the form a "
            "placeholder naming what it resolves to and saves every consumer from writing "
            "its own fallback — or, when blank really means nothing rather than "
            'work-it-out, author a `placeholder` ("Leave blank for no default tax"). '
            "With neither, the setting reads as unset/broken:\n"
            + "\n".join(missing),
        )

    async def test_orphan_exemptions_only_shrink(self):
        """Every exempted name must still be a real, still-unread setting.

        A name that no longer exists (or that someone wired up) has to leave the set, so the
        exemption cannot quietly become a parking space for new settings.
        """
        settings = _relational_settings()
        stale = sorted(n for n in _ORPHAN_SETTINGS_PENDING if n not in settings)
        self.assertEqual(
            stale,
            [],
            "these names are exempted as orphan settings but no longer exist as relational "
            f"settings — drop them from _ORPHAN_SETTINGS_PENDING: {stale}",
        )

        # A consumption site is any module Python outside the declaration itself.
        candidates = [
            p
            for p in ROOT.joinpath("fullfinity").rglob("*.py")
            if "/tests/" not in str(p) and "configuration" not in p.name
        ]
        sources = {p: p.read_text() for p in candidates}
        still_orphan = []
        for name in sorted(_ORPHAN_SETTINGS_PENDING):
            reads = [str(p.relative_to(ROOT)) for p, text in sources.items() if name in text]
            if reads:
                still_orphan.append(f"  {name} is now read by {reads[0]}")
        self.assertEqual(
            still_orphan,
            [],
            "these settings are now consumed by code, so they are no longer orphans — give "
            "them a placeholder and remove them from _ORPHAN_SETTINGS_PENDING:\n"
            + "\n".join(still_orphan),
        )
