# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Pins the Builder's guards against destroying data that isn't the thing being deleted.

Every case here used to succeed silently and lose data: deleting `Task` swept up
`TaskItem`'s screens (identifier-prefix match); two models shared one table; a custom field
named `active` shared — and on delete, dropped — the real column; a field still shown on a
form was dropped from under it; removing a dropdown option orphaned the rows holding it.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError, ValidationError


async def _model(name, label=None):
    return await get_model("CustomModel").create(name=name, display_name=label or name)


async def _field(model, name, field_type="Char", **extra):
    return await get_model("CustomField").create(
        name=name, custom_model=model.id, label=name.replace("_", " ").title(), field_type=field_type, **extra
    )


class TestModelDeleteScope(TestCase):
    async def test_deleting_a_model_keeps_another_models_screens(self):
        task = await _model("SafetyTask")
        item = await _model("SafetyTaskitem")
        await task.action_generate_views()
        await item.action_generate_views()
        item_views = await get_model("UiView").filter(model="SafetyTaskitem").count()
        self.assertGreater(item_views, 0)

        await task.delete()

        self.assertEqual(await get_model("UiView").filter(model="SafetyTask").count(), 0)
        self.assertEqual(await get_model("UiView").filter(model="SafetyTaskitem").count(), item_views)

    async def test_a_model_other_fields_point_at_is_not_deleted(self):
        target = await _model("SafetyTarget")
        holder = await _model("SafetyHolder")
        await _field(holder, "target", "ManyToOne", related_model="SafetyTarget")
        with self.assertRaises(UserError):
            await target.delete()


class TestModelStorageUnique(TestCase):
    async def test_two_models_cannot_share_a_table(self):
        await _model("SafetyProjectTask")
        with self.assertRaises(UserError):
            await _model("SafetyProjecttask")  # same cm_safetyprojecttask table

    async def test_a_model_cannot_be_renamed(self):
        model = await _model("SafetyRenamed")
        with self.assertRaises(UserError):
            await model.update(name="SafetyRenamedAgain")
        await model.update(display_name="A Better Label")  # the label stays editable


class TestFieldStorageUnique(TestCase):
    async def test_a_field_cannot_take_an_engine_column(self):
        model = await _model("SafetyReserved")
        for name in ("active", "company", "created_by", "id"):
            try:
                await _field(model, name, "Boolean")
            except UserError:
                continue
            self.fail(f"a custom field named {name!r} was accepted")

    async def test_two_fields_cannot_share_a_column(self):
        model = await _model("SafetyDupField")
        await _model("SafetyDupTarget")
        await _field(model, "owner", "ManyToOne", related_model="SafetyDupTarget")
        with self.assertRaises(UserError):
            await _field(model, "owner")  # same name
        with self.assertRaises(UserError):
            await _field(model, "owner_id")  # the ManyToOne's column


class TestFieldDeleteGuards(TestCase):
    async def test_the_name_field_is_not_deleted(self):
        model = await _model("SafetyNamed")
        name = await _field(model, "name")
        with self.assertRaises(UserError):
            await name.delete()

    async def test_a_field_shown_on_a_form_is_not_deleted(self):
        model = await _model("SafetyShown")
        field = await _field(model, "colour")
        await model.action_generate_views()  # the generated form shows every field
        with self.assertRaises(UserError):
            await field.delete()

    async def test_an_unused_field_is_deleted(self):
        model = await _model("SafetyUnused")
        field = await _field(model, "colour")
        await field.delete()
        self.assertEqual(await get_model("CustomField").filter(id=field.id).count(), 0)

    async def test_an_option_in_use_cannot_be_removed(self):
        model = await _model("SafetyOptions")
        await _field(model, "stage", "Selection", selection_options=["New", "Done"])
        await model.action_generate_views()
        Model_ = get_model("SafetyOptions")
        await Model_.create(stage="Done")
        field = await get_model("CustomField").filter(custom_model=model.id, name="stage").first()
        with self.assertRaises(UserError):
            await field.update(selection_options=["New"])
        await field.update(selection_options=["New", "Done", "Archived"])  # adding is fine


class TestRelationFields(TestCase):
    async def test_two_links_to_one_model_each_get_a_reverse(self):
        model = await _model("SafetyTwoLinks")
        await _model("SafetyParty")
        first = await _field(model, "buyer", "ManyToOne", related_model="SafetyParty")
        second = await _field(model, "seller", "ManyToOne", related_model="SafetyParty")
        self.assertTrue(first.related_name)
        self.assertTrue(second.related_name)
        self.assertNotEqual(first.related_name, second.related_name)

    async def test_one_to_many_needs_a_link_pointing_back(self):
        parent = await _model("SafetyParent")
        child = await _model("SafetyChild")
        with self.assertRaises(ValidationError):
            await _field(parent, "children", "OneToMany", related_model="SafetyChild", related_name="nothing")
        await _field(child, "parent", "ManyToOne", related_model="SafetyParent")
        lines = await _field(parent, "children", "OneToMany", related_model="SafetyChild", related_name="parent")
        self.assertIn("children", get_model("SafetyParent")._fields)
        self.assertEqual(lines.field_type, "OneToMany")

    async def test_json_binary_and_one_to_one_load(self):
        model = await _model("SafetyTypes")
        await _field(model, "payload", "JSON")
        await _field(model, "blob", "Binary")
        await _model("SafetyBadge")
        await _field(model, "badge", "OneToOne", related_model="SafetyBadge")
        fields = get_model("SafetyTypes")._fields
        for name in ("payload", "blob", "badge"):
            self.assertIn(name, fields)


class TestDefaultAccess(TestCase):
    async def test_employees_read_admins_manage(self):
        model = await _model("SafetyAccess")
        await model.action_generate_views()  # access is granted with the generated screens
        reg = await get_model("ModelRegistry").filter(model="SafetyAccess").first()
        rows = await get_model("ModelAccess").filter(model=reg.id).prefetch_related("group").all()
        by_group = {row.group.identifier: row for row in rows}
        internal = by_group["core_internal"]
        self.assertTrue(internal.read_perm)
        self.assertFalse(internal.write_perm or internal.create_perm or internal.delete_perm)
        admin = by_group["core_admin"]
        self.assertTrue(admin.read_perm and admin.write_perm and admin.create_perm and admin.delete_perm)


class TestMenuCycle(TestCase):
    async def test_a_menu_cannot_sit_under_its_own_submenu(self):
        UiMenu = get_model("UiMenu")
        top = await UiMenu.create(name="Safety Top")
        sub = await UiMenu.create(name="Safety Sub", parent=top.id)
        with self.assertRaises(UserError):
            await top.update(parent=sub.id)


class TestSecondReviewFixes(TestCase):
    async def test_adding_the_name_field_keeps_every_records_name(self):
        model = await _model("SafetyKeepNames")
        await model.action_generate_views()
        await get_model("SafetyKeepNames").create(name="Kept")
        await _field(model, "name")  # the Name field adopts the table's own column
        row = await get_model("SafetyKeepNames").filter(name="Kept").first()
        self.assertIsNotNone(row)

    async def test_a_link_from_a_built_in_model_blocks_the_delete(self):
        target = await _model("SafetyLinkedFromContact")
        reg = await get_model("ModelRegistry").filter(model="Contact").first()
        await get_model("CustomField").create(
            name="safety_link", target_model=reg.id, label="Safety Link",
            field_type="ManyToOne", related_model="SafetyLinkedFromContact",
        )
        with self.assertRaises(UserError):
            await target.delete()

    async def test_the_reference_scan_sees_rules_filters_and_container_keys(self):
        from fullfinity.enterprise.builder.models.custom_model import _arch_mentions_field

        self.assertTrue(_arch_mentions_field(
            [{"type": "field", "name": "note", "properties": {"visible": "Q(flag=True)"}}], "flag"))
        self.assertTrue(_arch_mentions_field(
            [{"type": "filter", "description": "Flagged", "filter": "Q(flag__eq=True)"}], "flag"))
        self.assertTrue(_arch_mentions_field([{"reorderable": "flag", "content": []}], "flag"))
        self.assertTrue(_arch_mentions_field(
            [{"content": [], "card": [{"type": "field", "name": "flag"}]}], "flag"))
        # A word in a label, or a longer name that contains it, is not a use.
        self.assertFalse(_arch_mentions_field(
            [{"type": "field", "name": "flagged_on", "properties": {"label": "flag", "visible": "Q(flagged_on=1)"}}],
            "flag"))

    async def test_a_sequence_field_generates_a_reorderable_list_and_no_form_input(self):
        model = await _model("SafetySequenced")
        await _field(model, "sequence", "Integer")
        await _field(model, "title")
        await model.action_generate_views()  # passes the views gate's sequence rule
        lst = await get_model("UiView").filter(model="SafetySequenced", type="List").first()
        self.assertEqual(lst.arch[0].get("reorderable"), "sequence")
        form = await get_model("UiView").filter(model="SafetySequenced", type="Form").first()
        self.assertNotIn('"sequence"', __import__("json").dumps(form.arch))
