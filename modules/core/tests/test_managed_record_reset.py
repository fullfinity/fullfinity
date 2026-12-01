# SPDX-License-Identifier: Apache-2.0
"""A module's declaration is the whole truth for the records the module system owns.

The bug class this pins: an import writes the keys its YAML declares and nothing more, so
a value written by a line since DELETED from that file — or by a different module patching
the same record — used to survive forever. Nothing ever said "and clear the rest".

That is what made a cross-module patch unremovable. Ecommerce narrows sales' Quotes list
by writing `global_filter` onto sales' action; sales does not declare that key, so
uninstalling ecommerce left a filter naming a column the uninstall had just dropped, and
the only cure was hand-written cleanup in the patching module. With undeclared fields
resetting to their default, sales' own re-import clears it and nothing has to remember.

The reset's *effect* across install / uninstall / update cycles can only be seen by really
installing modules, which the unit suite cannot do (verified by hand against a real
database). What is pinned here is the rule that decides which fields take part.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

from fullfinity.modules.core.models.module import (
    _FIELD_RESET_TYPES,
    _MANAGED_RESET_EXEMPT,
    _reset_applies,
    _undeclared_field_resets,
)


class TestUndeclaredFieldResets(TestCase):
    """Which fields a re-import puts back, and which it must leave alone."""

    async def test_an_undeclared_field_is_reset_to_its_default(self):
        """The case the whole change exists for: sales declares no `global_filter`."""
        WindowAction = get_model("WindowAction")
        declared = {"name", "model", "search_view", "modes"}

        resets = _undeclared_field_resets(WindowAction, declared)

        self.assertIn("global_filter", resets)
        self.assertIsNone(
            resets["global_filter"],
            "An undeclared Text field must go back to its default, which is empty.",
        )

    async def test_a_declared_field_is_never_reset(self):
        """The file is authoritative — what it states, it keeps."""
        WindowAction = get_model("WindowAction")

        resets = _undeclared_field_resets(WindowAction, {"name", "global_filter"})

        self.assertNotIn("global_filter", resets)
        self.assertNotIn("name", resets)

    async def test_a_default_is_the_field_default_not_none(self):
        """`limit` defaults to 100 and `type` is required — blanking either breaks the record."""
        WindowAction = get_model("WindowAction")

        resets = _undeclared_field_resets(WindowAction, set())

        self.assertEqual(resets.get("limit"), 100)
        self.assertEqual(
            resets.get("type"),
            "Window",
            "A required field with a default must be restored TO that default.",
        )

    async def test_identity_ownership_and_the_archive_flag_are_exempt(self):
        """`active` is the user's decision; identity and audit stamps are nobody's to reset."""
        UiMenu = get_model("UiMenu")

        resets = _undeclared_field_resets(UiMenu, set())

        for name in ("identifier", "module", "active", "created_date", "updated_date"):
            self.assertNotIn(
                name,
                resets,
                f"{name} must never be reset by a re-import — see _MANAGED_RESET_EXEMPT.",
            )
        self.assertIn("active", _MANAGED_RESET_EXEMPT)

    async def test_collections_are_left_alone(self):
        """`link`/`set` commands are a CONTRIBUTION mechanism, so undeclared cannot mean cleared.

        `Group.implied_groups` is the documented way one module grants another module's
        group; clearing an undeclared collection would wipe grants contributed elsewhere.
        """
        UiMenu = get_model("UiMenu")
        WindowAction = get_model("WindowAction")

        self.assertNotIn("groups", _undeclared_field_resets(UiMenu, set()))
        self.assertNotIn("groups", _undeclared_field_resets(WindowAction, set()))
        self.assertNotIn("views", _undeclared_field_resets(WindowAction, set()))

    async def test_derived_values_are_left_alone(self):
        """A calculated or mirrored value is not the file's to state, so not its to clear."""
        UiView = get_model("UiView")

        resets = _undeclared_field_resets(UiView, set())

        for name, field in UiView._fields.items():
            if field.calculate or field.related_field:
                self.assertNotIn(name, resets)

    async def test_cronjob_is_not_subject_to_the_reset(self):
        """A cron is a managed record with a CLOCK.

        The scheduler writes `last_run`/`next_run` and no YAML mentions them, so a reset
        would blank the bookkeeping of every shipped job on every module update — all 22
        of them reading as never-run. Everything else in the managed set is code-declared
        through and through.
        """
        self.assertNotIn("CronJob", _FIELD_RESET_TYPES)

        CronJob = get_model("CronJob")
        for name in ("last_run", "next_run"):
            self.assertIn(
                name, CronJob._fields, f"CronJob.{name} is gone — re-check this exclusion."
            )

    async def test_the_reset_covers_the_code_declared_record_types(self):
        """The set is a deliberate list, not an accident of what someone happened to add."""
        self.assertEqual(
            _FIELD_RESET_TYPES,
            {"UiView", "WindowAction", "UiMenu", "Group", "ModelAccess", "RecordRule"},
        )


class TestOnlyTheOwnerResets(TestCase):
    """A patching module writes a FRAGMENT of a declaration, so it may not reset the rest.

    Ecommerce re-declares sales' Quotes action to add one key. Read as a whole
    declaration, that stub reset every key sales states — `modes` to '',
    `search_view` to NULL — and because updates run in dependency order the
    patcher writes LAST, so the wipe outlived sales' own re-import in the same
    transaction. An action with no modes renders no view: the Quotes menu opened on a
    blank screen that never issued a data request.
    """

    def _action(self, module_name):
        """An existing WindowAction stamped as owned by `module_name`."""
        return get_model("WindowAction")(module=module_name)

    async def test_the_owner_still_resets(self):
        """The mechanism this gate protects must keep working for the owning module."""
        self.assertTrue(_reset_applies("WindowAction", self._action("Sales"), "Sales"))

    async def test_a_patching_module_does_not_reset(self):
        """Ecommerce adds `global_filter` to sales' action — and touches nothing else."""
        self.assertFalse(_reset_applies("WindowAction", self._action("Sales"), "Ecommerce"))

    async def test_an_unowned_record_still_resets(self):
        """Records pre-dating ownership stamping keep the old behaviour rather than freezing."""
        for owner in ("", None):
            self.assertTrue(
                _reset_applies("WindowAction", self._action(owner), "Sales"),
                "A record with no owner recorded must still be resettable.",
            )

    async def test_a_type_outside_the_reset_set_never_resets(self):
        """CronJob carries a clock; ownership does not buy it in."""
        self.assertFalse(_reset_applies("CronJob", self._action("Core"), "Core"))

    async def test_ownership_is_compared_against_the_stamp_the_import_writes(self):
        """The gate reads `module`, which the create path fills with the module's `name`.

        If that ever became the identifier ('sales') instead of the name ('Sales'), every
        owner would look like a patcher and the reset would silently stop happening.
        """
        for type_name in _FIELD_RESET_TYPES:
            self.assertIn(
                "module",
                get_model(type_name)._fields,
                f"{type_name} has no `module` field — the ownership gate cannot read it.",
            )
