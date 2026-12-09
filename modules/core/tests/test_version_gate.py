# SPDX-License-Identifier: Apache-2.0
"""Guard: the release-time version-bump gate classifies every change into the right SemVer bump.

The gate (`engine/version_gate.py`) makes "a PATCH contains no migration" a machine-checked fact
instead of a human's promise — a release that drops/renames a column, changes a Selection, runs a
complex transform, removes a view anchor, or removes a module CANNOT be tagged as a PATCH. These
are pure-logic tests (no DB): they pin the action→bump classification and the derivation of the
minimum required bump from a module's schema/ledger delta.
"""

import os
import tempfile
from types import SimpleNamespace

from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import ConfigurationError
from fullfinity.engine.testing import TestCase
from fullfinity.engine.schema_changes import VALID_ACTIONS, ANCHOR_ACTIONS
from fullfinity.engine.version_gate import (
    parse3, semver_delta, required_bump, new_ledger_entries, bump_for_ledger_entries,
    engine_major, is_engine_compatible,
    next_version, write_version, bump_shortfall, ReleaseVersionError, VERSION_FILES,
    _MAJOR_ACTIONS, _MINOR_ACTIONS, MAJOR, MINOR, PATCH, NONE,
)

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))


def _surface(*models):
    """Build a minimal field-surface dict: each model is (name, [field names])."""
    out = {}
    for name, fields in models:
        entry = {"__module__": "m", "__table__": name.lower()}
        for f in fields:
            entry[f] = {"type": "Char", "max_length": 64, "module": "m", "related_model": None}
        out[name] = entry
    return out


def _ledger(*actions):
    """Build ledger entries with sequential ids from a list of action strings."""
    return [{"id": i + 1, "module": "m", "model": "Widget", "action": a} for i, a in enumerate(actions)]


class TestVersionBumpClassification(TestCase):
    async def test_every_ledger_action_is_classified(self):
        """A new ledger action added to VALID_ACTIONS must be consciously placed in the MAJOR or
        MINOR set — otherwise a genuine break would fall through and register as NO bump, letting
        it ship as a PATCH. This test fails the moment someone adds an unclassified action."""
        classified = _MAJOR_ACTIONS | _MINOR_ACTIONS
        unclassified = sorted(set(VALID_ACTIONS) - classified)
        self.assertEqual(
            unclassified, [],
            f"These schema-change actions are not classified by the version-bump gate, so a "
            f"release containing them could be mislabeled as a PATCH: {unclassified}. Add each to "
            f"_MAJOR_ACTIONS or _MINOR_ACTIONS in engine/version_gate.py.",
        )

    async def test_anchor_actions_are_major(self):
        """Removing/renaming a view anchor breaks the extension surface -> MAJOR."""
        for action in ANCHOR_ACTIONS:
            self.assertIn(action, _MAJOR_ACTIONS, f"{action} should force a MAJOR bump")

    async def test_data_action_is_minor_not_major(self):
        """A standalone `data` backfill reshapes rows but breaks no surface -> MINOR, not MAJOR."""
        self.assertIn("data", _MINOR_ACTIONS)
        self.assertNotIn("data", _MAJOR_ACTIONS)


class TestParseAndDelta(TestCase):
    async def test_parse3_pads_and_strips(self):
        self.assertEqual(parse3("1.0"), (1, 0, 0))
        self.assertEqual(parse3("v2.3.4"), (2, 3, 4))
        self.assertEqual(parse3("1"), (1, 0, 0))
        self.assertEqual(parse3("bad"), (0, 0, 0))

    async def test_semver_delta_ranks(self):
        self.assertEqual(semver_delta((1, 2, 3), (1, 2, 3)), NONE)
        self.assertEqual(semver_delta((1, 2, 3), (1, 2, 4)), PATCH)
        self.assertEqual(semver_delta((1, 2, 3), (1, 3, 0)), MINOR)
        self.assertEqual(semver_delta((1, 2, 3), (2, 0, 0)), MAJOR)

    async def test_semver_delta_downgrade_is_none(self):
        """A lower version than the previous release is always illegal (returns the value None)."""
        self.assertIsNone(semver_delta((2, 0, 0), (1, 9, 9)))


class TestRequiredBump(TestCase):
    async def test_no_change_is_none(self):
        s = _surface(("Widget", ["name"]))
        self.assertEqual(required_bump(s, s, [], []), NONE)

    async def test_added_field_is_minor(self):
        before = _surface(("Widget", ["name"]))
        after = _surface(("Widget", ["name", "color"]))
        self.assertEqual(required_bump(before, after, [], []), MINOR)

    async def test_added_model_is_minor(self):
        before = _surface(("Widget", ["name"]))
        after = _surface(("Widget", ["name"]), ("Gadget", ["name"]))
        self.assertEqual(required_bump(before, after, [], []), MINOR)

    async def test_new_module_is_minor(self):
        """A module absent at the release (empty released surface/ledger) is a new feature -> MINOR."""
        after = _surface(("Widget", ["name"]))
        self.assertEqual(required_bump({}, after, [], []), MINOR)

    async def test_destructive_ledger_entry_is_major(self):
        s = _surface(("Widget", ["name"]))
        self.assertEqual(required_bump(s, s, [], _ledger("delete")), MAJOR)

    async def test_selection_change_is_major(self):
        s = _surface(("Widget", ["name"]))
        self.assertEqual(required_bump(s, s, [], _ledger("rename_selection")), MAJOR)

    async def test_data_ledger_entry_is_minor(self):
        s = _surface(("Widget", ["name"]))
        self.assertEqual(required_bump(s, s, [], _ledger("data")), MINOR)

    async def test_destructive_beats_additive(self):
        """A release with both an added field AND a destructive change still demands MAJOR."""
        before = _surface(("Widget", ["name"]))
        after = _surface(("Widget", ["name", "color"]))
        self.assertEqual(required_bump(before, after, [], _ledger("delete")), MAJOR)

    async def test_only_new_entries_count(self):
        """Entries already present at the release (id <= released max) don't re-trigger a bump."""
        released = _ledger("delete")                 # id 1, shipped in the prior release
        current = released                            # unchanged
        s = _surface(("Widget", ["name"]))
        self.assertEqual(new_ledger_entries(released, current), [])
        self.assertEqual(required_bump(s, s, released, current), NONE)

    async def test_appended_entry_after_release_counts(self):
        released = _ledger("data")                    # id 1, already released -> MINOR, historical
        current = _ledger("data", "delete")           # id 2 is new -> MAJOR now
        s = _surface(("Widget", ["name"]))
        new = new_ledger_entries(released, current)
        self.assertEqual([e["action"] for e in new], ["delete"])
        self.assertEqual(bump_for_ledger_entries(new), MAJOR)
        self.assertEqual(required_bump(s, s, released, current), MAJOR)


class TestEngineCompatibility(TestCase):
    async def test_engine_major_parses(self):
        self.assertEqual(engine_major("1.4.2"), 1)
        self.assertEqual(engine_major("2.0.0"), 2)

    def test_a_zero_release_is_a_preview_of_engine_one(self):
        # 0.9.0 must install the modules it ships (`requires_engine: 1`), and an app built
        # against it must still install on 1.0.0.
        self.assertEqual(engine_major("0.9.0"), 1)
        self.assertTrue(is_engine_compatible(1, engine_major("0.9.0")))
        self.assertTrue(is_engine_compatible(1, engine_major("1.0.0")))

    async def test_same_major_is_compatible(self):
        self.assertTrue(is_engine_compatible(1, running_major=1))
        self.assertTrue(is_engine_compatible("1", running_major=1))  # int-coercible

    async def test_a_newer_major_is_refused_and_an_older_one_runs(self):
        self.assertFalse(is_engine_compatible(2, running_major=1))   # 2.x app on a 1.x engine
        self.assertTrue(is_engine_compatible(1, running_major=2))    # 1.x app on a 2.x engine (#335)
        self.assertFalse(is_engine_compatible(0, running_major=2))   # there is no major 0

    async def test_missing_or_bad_declaration_fails_closed(self):
        self.assertFalse(is_engine_compatible(None, running_major=1))
        self.assertFalse(is_engine_compatible("x", running_major=1))
        self.assertFalse(is_engine_compatible(True, running_major=1))  # bool is not a major


class TestManifestEngineCoverage(TestCase):
    async def test_every_shipped_manifest_declares_requires_engine(self):
        """Every shipped app must declare a valid `requires_engine` — the install/upgrade compat
        gate keys on it. Mirrors the build-time manifest gate; pins the invariant in the suite so
        a new app that forgets the field is caught here too."""
        import yaml
        from fullfinity.engine.manifest_gate import _iter_manifests

        offenders = []
        for module_id, manifest_path in _iter_manifests(_REPO_ROOT):
            with open(manifest_path) as fh:
                data = yaml.safe_load(fh) or {}
            re_val = data.get("requires_engine")
            if isinstance(re_val, bool) or not isinstance(re_val, int) or re_val < 1:
                offenders.append(f"{module_id}: requires_engine={re_val!r}")
        self.assertEqual(
            offenders, [],
            f"These shipped manifests lack a valid integer `requires_engine`: {offenders}",
        )


class TestModuleCompatGate(TestCase):
    """Exercise the runtime install/upgrade validator method itself (its raise path), not just
    the pure compat helper. Running engine is major 1, so a module declaring major 2 is blocked."""

    async def test_upgrade_validator_blocks_incompatible(self):
        Module = get_model("Module")
        incompatible = SimpleNamespace(identifier="app_from_the_future", requires_engine=2)
        with self.assertRaises(ConfigurationError):
            Module._validate_engine_compatibility([incompatible])

    async def test_upgrade_validator_allows_compatible(self):
        Module = get_model("Module")
        ok = SimpleNamespace(identifier="app_ok", requires_engine=1)
        Module._validate_engine_compatibility([ok])  # must not raise


class TestNextReleaseVersion(TestCase):
    """`release-version`: the next version is computed from the previous release and the bump
    the changes demand — the same derivation the gate checks a pushed tag against."""

    PREV = (1, 4, 2)

    async def test_no_schema_change_is_still_a_patch(self):
        """Every release moves the version: nothing schema-shaped changed -> PATCH, not a re-tag."""
        self.assertEqual(next_version(self.PREV, NONE), "1.4.3")

    async def test_additive_change_is_minor(self):
        self.assertEqual(next_version(self.PREV, MINOR), "1.5.0")

    async def test_destructive_change_is_major(self):
        self.assertEqual(next_version(self.PREV, MAJOR), "2.0.0")

    async def test_below_one_a_breaking_change_needs_only_a_minor_bump(self):
        """Major version zero is initial development: the changes never force 1.0.0 (launch)."""
        self.assertEqual(next_version((0, 1, 0), MAJOR), "0.2.0")
        self.assertEqual(next_version((0, 1, 0), MAJOR, version="0.9.0"), "0.9.0")
        self.assertIsNone(bump_shortfall((0, 1, 0), (0, 9, 0), MAJOR))
        self.assertIsNotNone(bump_shortfall((0, 9, 0), (0, 9, 1), MINOR),
                             "an added field still needs a minor bump below 1.0")

    async def test_leaving_zero_is_deliberate(self):
        self.assertEqual(next_version((0, 9, 0), MAJOR, version="1.0.0"), "1.0.0")
        self.assertEqual(next_version((0, 9, 0), MINOR, bump="major"), "1.0.0")

    async def test_from_one_a_breaking_change_still_needs_a_major_bump(self):
        with self.assertRaises(ReleaseVersionError):
            next_version((1, 0, 0), MAJOR, version="1.1.0")
        self.assertIsNotNone(bump_shortfall((1, 0, 0), (1, 1, 0), MAJOR))

    async def test_larger_requested_bump_is_honoured(self):
        self.assertEqual(next_version(self.PREV, NONE, bump="minor"), "1.5.0")
        self.assertEqual(next_version(self.PREV, MINOR, bump="major"), "2.0.0")
        self.assertEqual(next_version(self.PREV, MINOR, bump="auto"), "1.5.0")

    async def test_smaller_requested_bump_is_refused_naming_why(self):
        with self.assertRaises(ReleaseVersionError) as cm:
            next_version(self.PREV, MAJOR, driver="invoicing", bump="minor")
        self.assertIn("major", str(cm.exception))
        self.assertIn("invoicing", str(cm.exception))
        with self.assertRaises(ReleaseVersionError):
            next_version(self.PREV, MINOR, bump="patch")

    async def test_unknown_bump_is_refused(self):
        with self.assertRaises(ReleaseVersionError):
            next_version(self.PREV, NONE, bump="huge")

    async def test_explicit_version_accepted_when_large_enough(self):
        self.assertEqual(next_version(self.PREV, MINOR, version="1.6.0"), "1.6.0")
        self.assertEqual(next_version(self.PREV, MINOR, version="v3.0.0"), "3.0.0")

    async def test_explicit_version_too_small_or_downgrade_refused(self):
        with self.assertRaises(ReleaseVersionError) as cm:
            next_version(self.PREV, MAJOR, driver="sales", version="1.5.0")
        self.assertIn("sales", str(cm.exception))
        with self.assertRaises(ReleaseVersionError) as cm:
            next_version(self.PREV, NONE, version="1.4.1")
        self.assertIn("DOWNGRADE", str(cm.exception))
        with self.assertRaises(ReleaseVersionError):
            next_version(self.PREV, NONE, version="1.4.2")   # same version is not a release

    async def test_explicit_version_must_be_three_numbers(self):
        for bad in ("1.5", "1.5.0-rc1", "one.two.three", "1.5.0.1"):
            with self.assertRaises(ReleaseVersionError):
                next_version(self.PREV, NONE, version=bad)

    async def test_bump_and_version_together_refused(self):
        with self.assertRaises(ReleaseVersionError):
            next_version(self.PREV, NONE, bump="major", version="2.0.0")

    async def test_first_release_uses_explicit_or_current(self):
        self.assertEqual(next_version(None, NONE, current="1.0.0"), "1.0.0")
        self.assertEqual(next_version(None, NONE, version="0.9.0", current="1.0.0"), "0.9.0")
        with self.assertRaises(ReleaseVersionError):
            next_version(None, NONE, bump="minor", current="1.0.0")

    async def test_gate_and_computation_agree(self):
        """Whatever next_version computes, the gate's acceptance rule accepts — for every demand."""
        for demanded in (NONE, PATCH, MINOR, MAJOR):
            nxt = parse3(next_version(self.PREV, demanded))
            self.assertIsNone(bump_shortfall(self.PREV, nxt, demanded))


class TestWriteVersion(TestCase):
    def _tree(self, root, contents):
        for rel in VERSION_FILES:
            os.makedirs(os.path.join(root, os.path.dirname(rel)), exist_ok=True)
            with open(os.path.join(root, rel), "w", encoding="utf-8") as fh:
                fh.write(contents.get(rel, '"""doc"""\n__version__ = "0.1.0"\n'))

    def _read(self, root, rel):
        with open(os.path.join(root, rel), encoding="utf-8") as fh:
            return fh.read()

    async def test_write_sets_both_files_in_lockstep(self):
        with tempfile.TemporaryDirectory() as root:
            self._tree(root, {VERSION_FILES[1]: '# header\n__version__ = "0.9.9"\n\ndef f():\n    pass\n'})
            write_version(root, "1.0.0")
            versions = {rel: parse3(self._read(root, rel).split('__version__ = "')[1].split('"')[0])
                        for rel in VERSION_FILES}
            self.assertEqual(set(versions.values()), {(1, 0, 0)}, versions)
            self.assertIn("def f():", self._read(root, VERSION_FILES[1]))   # rest untouched

    async def test_write_refuses_without_touching_anything(self):
        """A file missing its assignment aborts BEFORE any file is written — never half a bump."""
        with tempfile.TemporaryDirectory() as root:
            self._tree(root, {VERSION_FILES[1]: "# no version here\n"})
            with self.assertRaises(ReleaseVersionError):
                write_version(root, "1.0.0")
            self.assertIn('__version__ = "0.1.0"', self._read(root, VERSION_FILES[0]))
            with self.assertRaises(ReleaseVersionError):
                write_version(root, "1.0")

    async def test_real_version_files_are_writable_and_agree(self):
        """The shipped files each hold exactly one assignment, and they name the same version."""
        import fullfinity
        from fullfinity import engine
        self.assertEqual(fullfinity.__version__, engine.__version__)
        for rel in VERSION_FILES:
            text = self._read(_REPO_ROOT, rel)
            self.assertEqual(text.count("__version__ ="), 1, rel)


class TestDatabaseShapeIsPartOfTheBump(TestCase):
    """A constraint or index change on an existing column is a migration, so never a PATCH.

    `-u all` adds NOT NULL, unique constraints and indexes to columns that already exist, and none
    of that is a field appearing or disappearing — the schema baseline never saw it, so a release
    doing only that was classified a PATCH ("no migration"), the promise Deploy's fleet rollout
    acts on without asking the customer.
    """

    def _registry(self, **field_props):
        field = {"type": "Char", "max_length": 64, "store": True}
        field.update(field_props)
        return {"Widget": {"_table_name": "widget", "fields": {"code": field}}}

    async def test_an_unchanged_database_shows_no_difference(self):
        from fullfinity.engine.database_shape import differences, shape_of
        self.assertEqual(differences(shape_of(self._registry()), shape_of(self._registry())), [])

    async def test_every_ddl_property_on_an_existing_column_is_a_difference(self):
        from fullfinity.engine.database_shape import DDL_PROPS, differences, shape_of
        before = shape_of(self._registry())
        for change in ({"unique": True}, {"required": True}, {"index": True}, {"nullable": True},
                       {"searchable": True}, {"on_delete": "CASCADE"}, {"max_length": 128}):
            self.assertTrue(set(change) <= set(DDL_PROPS), change)
            self.assertEqual(differences(before, shape_of(self._registry(**change))),
                             [f"Widget.code: {next(iter(change))} changed"], change)

    async def test_model_constraints_are_differences(self):
        from fullfinity.engine.database_shape import differences, shape_of
        after = self._registry()
        after["Widget"]["_unique_together"] = [("code",)]
        self.assertEqual(differences(shape_of(self._registry()), shape_of(after)),
                         ["Widget: unique together changed"])

    async def test_a_label_change_is_not_a_database_change(self):
        from fullfinity.engine.database_shape import differences, shape_of
        self.assertEqual(differences(shape_of(self._registry()),
                                     shape_of(self._registry(description="Code", hint="Any"))), [])

    async def test_a_shape_survives_the_round_trip_through_git(self):
        """What the release writes, read back at its tag, equals what the code builds — or every
        later release would see phantom differences and none could be a PATCH."""
        import subprocess
        from fullfinity.engine.database_shape import (
            build_shape, differences, released_shape, write_shape,
        )
        shape = await build_shape()
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "fullfinity"))
            write_shape(root, shape, "1.0.0")
            git = lambda *a: subprocess.run(["git", "-C", root, *a], check=True, capture_output=True)
            git("init", "-q")
            git("add", "-A")
            git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "r")
            git("tag", "v1.0.0")
            self.assertEqual(differences(released_shape(root, "v1.0.0"), shape), [])
            self.assertIsNone(released_shape(root, "v0.9.0"))

    async def test_a_release_that_recorded_no_shape_cannot_be_followed_by_a_patch(self):
        from fullfinity.engine.version_gate import database_bump
        with tempfile.TemporaryDirectory() as root:
            need, why = await database_bump(root, "v0.0.1")
        self.assertEqual(need, MINOR)
        self.assertIn("recorded no database shape", why)


class TestOnlyShippedModulesNumberTheRelease(TestCase):
    """The bump is computed from what ships. `custom/` (our hosting, store and growth code) is in
    the gate's module universe because the gates scan it, but it is in no release image — and a
    rename there used to raise the release's version like one in a shipped app
    (fullfinity-core#271)."""

    async def _demanded(self, renamed_in):
        import subprocess
        from unittest import mock

        from fullfinity.engine import schema_baseline, version_gate

        with tempfile.TemporaryDirectory() as root:
            dirs = {"shipped_mod": os.path.join(root, "fullfinity", "modules", "shipped_mod"),
                    "internal_mod": os.path.join(root, "custom", "internal_mod")}

            def ledger(identifier, entries):
                with open(os.path.join(dirs[identifier], "schema_changes.yaml"), "w") as fh:
                    fh.write("changes:\n" + "".join(
                        f"- id: {i}\n  module: {identifier}\n  model: Thing\n  action: rename\n"
                        f"  field: new_{i}\n  from: old_{i}\n" for i in entries))

            for identifier, path in dirs.items():
                os.makedirs(path)
                ledger(identifier, [])
            git = lambda *a: subprocess.run(["git", "-C", root, *a], check=True, capture_output=True)
            git("init", "-q")
            git("add", "-A")
            git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "r")
            git("tag", "v1.0.0")
            ledger(renamed_in, [1])

            async def no_surface(module_list=None):
                return {}

            async def no_database_change(repo_root, prev_tag):
                return version_gate.NONE, None

            with mock.patch.object(schema_baseline, "gate_module_universe", lambda: ([], dirs)), \
                    mock.patch.object(schema_baseline, "build_field_surface", no_surface), \
                    mock.patch.object(schema_baseline, "partition_surface", lambda surface: {}), \
                    mock.patch.object(version_gate, "removed_modules_since", lambda *a: set()), \
                    mock.patch.object(version_gate, "database_bump", no_database_change):
                return await version_gate.demanded_bump(root, "v1.0.0")

    async def test_a_rename_in_a_shipped_module_is_a_major(self):
        need, driver = await self._demanded("shipped_mod")
        self.assertEqual(need, MAJOR)
        self.assertEqual(driver, "shipped_mod")

    async def test_a_rename_in_custom_does_not_number_the_release(self):
        need, _driver = await self._demanded("internal_mod")
        self.assertLess(need, MAJOR, "a change in custom/ raised the release's version")


class TestOneMajorAYear(TestCase):
    """From 1.0 the version follows the calendar: the first release on or after September 20 is the
    next major, every other release a minor. Content-driven majors would have made nearly every
    release one (fullfinity-core#272); what a release contains is its label instead."""

    def _rank(self, prev, prev_date, today):
        import datetime
        from fullfinity.engine.version_gate import scheduled_rank
        return scheduled_rank(prev, datetime.date(*prev_date), datetime.date(*today))

    async def test_before_1_0_the_changes_still_decide(self):
        self.assertIsNone(self._rank((0, 11, 0), (2026, 9, 1), (2026, 9, 25)))

    async def test_the_first_release_after_september_20_is_a_major(self):
        self.assertEqual(self._rank((1, 4, 0), (2027, 9, 10), (2027, 9, 20)), MAJOR)
        self.assertEqual(self._rank((1, 4, 0), (2027, 9, 10), (2027, 10, 2)), MAJOR)

    async def test_every_other_release_is_a_minor(self):
        self.assertEqual(self._rank((2, 0, 0), (2027, 9, 20), (2027, 9, 21)), MINOR)
        self.assertEqual(self._rank((1, 3, 0), (2027, 2, 1), (2027, 9, 19)), MINOR)

    async def test_a_year_with_no_release_still_gets_one_major(self):
        self.assertEqual(self._rank((1, 3, 0), (2027, 8, 1), (2029, 1, 5)), MAJOR)

    async def test_the_version_is_the_calendars_whatever_the_changes(self):
        self.assertEqual(next_version((1, 4, 0), MAJOR, scheduled=MINOR), "1.5.0")
        self.assertEqual(next_version((1, 4, 0), NONE, scheduled=MAJOR), "2.0.0")

    async def test_a_request_that_disagrees_with_the_calendar_is_refused(self):
        for kwargs in ({"bump": "major"}, {"bump": "patch"}, {"version": "1.4.1"}):
            with self.assertRaises(ReleaseVersionError) as caught:
                next_version((1, 4, 0), NONE, scheduled=MINOR, **kwargs)
            self.assertIn("September 20", str(caught.exception))
        self.assertEqual(next_version((1, 4, 0), NONE, scheduled=MINOR, version="1.5.0"), "1.5.0")

    async def test_the_tag_gate_holds_a_tag_to_the_calendar(self):
        from fullfinity.engine.version_gate import bump_shortfall
        self.assertIsNone(bump_shortfall((1, 4, 0), (2, 0, 0), NONE, scheduled=MAJOR))
        self.assertIn("September 20", bump_shortfall((1, 4, 0), (2, 0, 0), NONE, scheduled=MINOR))
        self.assertIn("September 20", bump_shortfall((1, 4, 0), (1, 5, 0), NONE, scheduled=MAJOR))


class TestAModuleNamesTheReleaseItNeeds(TestCase):
    """`requires: 0.11.0` names the lowest release a module runs on; the engine follows from it,
    and install refuses it on an older release (fullfinity-core#261)."""

    async def test_requires_is_read_once_for_everyone(self):
        from fullfinity.engine.version_gate import manifest_requirement
        self.assertEqual(manifest_requirement({"requires": "0.11.0"}), (1, "0.11.0", None))
        self.assertEqual(manifest_requirement({"requires": "2.1.0", "requires_engine": 2}), (2, "2.1.0", None))
        self.assertEqual(manifest_requirement({"requires_engine": 1}), (1, None, None))
        self.assertIsNotNone(manifest_requirement({"requires": "0.11"})[2])
        self.assertIsNotNone(manifest_requirement({"requires": "2.0.0", "requires_engine": 1})[2])
        self.assertIsNotNone(manifest_requirement({})[2])

    async def test_a_release_meets_what_it_equals_or_exceeds(self):
        from fullfinity.engine.version_gate import meets_release
        self.assertTrue(meets_release("", "0.10.0"))
        self.assertTrue(meets_release("0.11.0", "0.11.0"))
        self.assertTrue(meets_release("0.11.0", "0.12.3"))
        self.assertFalse(meets_release("0.11.0", "0.10.9"))
