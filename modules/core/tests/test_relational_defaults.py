# SPDX-License-Identifier: Apache-2.0
"""Relational defaults resolve for the form AND persist on create — for O2M and M2M.

These two halves are what every relational-field widget depends on, whatever it renders as
(MultiCombo, MultiCheckbox, List, Kanban, GroupAccessManager):

1. `Model.new()` must hand the form RECORDS, not the raw `[["link", ids]]` / `[["create", {vals}]]`
   commands — a widget renders chips/rows, it does not interpret commands.
2. `create()` must persist the same default.

Both were broken: `Model.create` excluded relational fields from default evaluation
entirely, and the field-level path never resolved commands into records (only the
`_default_get` path did). The defaults are patched onto real fields here because no shipped
O2M declares one — the behaviour is the engine's, not any particular model's.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, ValidationError


class TestOneToManyDefault(TestCase):
    async def test_o2m_default_resolves_for_the_form_and_persists(self):
        Rule = get_model("AutomationRule")
        Registry = get_model("ModelRegistry")
        registry = await Registry.filter().first()

        field = Rule._fields["actions"]
        original = field.default
        field.default = lambda self: [["create", {"name": "Default Step"}]]
        try:
            # 1. Form path — must be a record the grid can render, not a command list.
            instance = await Rule.new({}, True, ctx={})
            rows = instance._data.get("actions") or []
            self.assertEqual(len(rows), 1, "O2M default did not reach the new-record form")
            self.assertFalse(
                isinstance(rows[0], list),
                f"form received raw command notation instead of a record: {rows[0]!r}",
            )
            self.assertEqual(rows[0].name, "Default Step")

            # 2. Persistence path.
            rule = await Rule.create(name="O2M Default Rule", model=registry.id, trigger="On Creation")
            rule = rule[0] if not hasattr(rule, "id") else rule
            await rule.fetch_related("actions")
            self.assertEqual(len(rule.actions or []), 1, "O2M default was not persisted on create")
            self.assertEqual(rule.actions[0].name, "Default Step")
        finally:
            field.default = original

    async def test_explicitly_supplied_children_win_over_the_default(self):
        Rule = get_model("AutomationRule")
        Registry = get_model("ModelRegistry")
        registry = await Registry.filter().first()

        field = Rule._fields["actions"]
        original = field.default
        field.default = lambda self: [["create", {"name": "Default Step"}]]
        try:
            rule = await Rule.create(
                name="Explicit Children Rule",
                model=registry.id,
                trigger="On Creation",
                actions=[["create", {"name": "Caller Step"}]],
            )
            rule = rule[0] if not hasattr(rule, "id") else rule
            await rule.fetch_related("actions")
            names = [action.name for action in (rule.actions or [])]
            self.assertEqual(names, ["Caller Step"], "the default overrode caller-supplied children")
        finally:
            field.default = original


class TestManyToManyDefault(TestCase):
    async def test_m2m_default_resolves_for_the_form_and_persists(self):
        User = get_model("User")
        Group = get_model("Group")
        groups = await Group.filter().order_by("id ASC").all()
        picked = [groups[0].id, groups[1].id]

        field = User._fields["groups"]
        original = field.default
        field.default = lambda self: [["link", picked]]
        try:
            instance = await User.new({}, True, ctx={})
            chips = instance._data.get("groups") or []
            self.assertEqual(len(chips), 2, "M2M default did not reach the new-record form")
            self.assertFalse(
                isinstance(chips[0], list),
                f"form received raw command notation instead of a record: {chips[0]!r}",
            )
            self.assertEqual({chip.id for chip in chips}, set(picked))

            user = await User.create(
                name="M2M Default User",
                email="m2m-default@example.com",
                timezone="UTC",
                hashed_password="x",
            )
            user = user[0] if not hasattr(user, "id") else user
            await user.fetch_related("groups")
            # Subset, not equality: saving a user runs `sync_implied_groups`, so any
            # group that implies others brings them along. What this test is about is
            # that the M2M default was APPLIED — the exact closure is the permission
            # model's business, and it changes with how many modules are installed
            # (which is why an equality assertion passed scoped and failed on a full
            # install, with different ids each run).
            linked = {g.id for g in (user.groups or [])}
            self.assertTrue(
                set(picked) <= linked,
                f"the M2M default did not persist: expected {set(picked)} within {linked}",
            )
        finally:
            field.default = original

    async def test_bare_record_list_default_is_refused(self):
        """A default in the wrong shape must not look like it worked.

        Documented contract: relational defaults are command notation. This used to pin the
        weaker half of that — a bare list of records was DROPPED on save, so the form showed
        it and the database never had it (the failure mode that cost a day). Silence was
        still the outcome; you only found out by checking the table.

        It now RAISES, naming the field and the shapes it wanted, so the wrong shape is
        reported at the write instead of half-applying.
        """
        User = get_model("User")
        Group = get_model("Group")
        groups = await Group.filter().order_by("id ASC").all()

        field = User._fields["groups"]
        original = field.default
        field.default = lambda self: list(groups[:2])
        try:
            with self.assertRaises(ValidationError) as caught:
                await User.create(
                    name="Bare List User",
                    email="bare-list@example.com",
                    timezone="UTC",
                    hashed_password="x",
                )
            message = str(caught.exception)
            self.assertIn("groups", message)
            self.assertIn("a list of records", message)
        finally:
            field.default = original
