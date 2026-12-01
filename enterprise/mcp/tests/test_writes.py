# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Writing, acting, and the corrections an assistant needs to hear.

Two failure modes drive most of this file, and neither is a crash:

  * A choice value written in the wrong case. Selection values are the words a person reads
    ("Draft", "As of Date"), and a model writing from memory produces "draft". Stored as-is
    that is a state nothing matches — a silently wrong record.
  * A method that answers with a wizard. It has not run; it has asked a question. An
    assistant reading that as success reports the job done and moves on.

Run with:
    ./fullfinity-server -c config.yaml test --module mcp -k writes
"""
from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.testing import TestCase

from fullfinity.enterprise.mcp.services import results, writes


class TestValueChecking(TestCase):
    async def test_an_unknown_field_names_the_way_out(self):
        with self.assertRaises(UserError) as caught:
            await writes.create_record("Contact", {"not_a_field": "x"})
        message = str(caught.exception)
        self.assertIn("not_a_field", message)
        self.assertIn("describe_model", message)

    async def test_a_miscased_choice_is_refused_with_the_real_values(self):
        """The specific mistake a language model makes, caught with the answer attached."""
        from fullfinity.engine.middleware import get_registry

        registry = get_registry("Contact")
        field = next(
            (name for name, info in registry.items() if info.get("choices")), None,
        )
        if not field:
            self.skipTest("Contact has no choice field in this install")

        real = registry[field]["choices"][0]
        with self.assertRaises(UserError) as caught:
            await writes.create_record("Contact", {"name": "Casing", field: real.lower()})
        message = str(caught.exception)
        self.assertIn(real, message, "the refusal must carry the values that would work")

    async def test_a_field_the_write_would_drop_is_refused_not_ignored(self):
        """The API layer strips read-only and computed fields silently. Through MCP that
        answered "updated" about a change never applied — the assistant set a total and told
        the person it had."""
        Contact = get_model("Contact")
        contact = (await Contact.create(name="Readonly Target"))[0]
        with self.assertRaises(UserError) as caught:
            await writes.update_record("Contact", contact.id, {"created_date": "2020-01-01"})
        self.assertIn("Created Date", str(caught.exception), "named by its label")

    async def test_a_relation_guessed_as_an_object_is_refused_with_the_shape(self):
        """`{"id": 85}` or a name for a ManyToOne reached the ORM as a raw AttributeError /
        ValueError — a system failure the assistant could not learn from."""
        from fullfinity.engine.middleware import get_registry

        registry = get_registry("Contact")
        name = next(n for n, i in registry.items()
                    if i["type"] == "ManyToOne" and n not in ("created_by", "updated_by"))
        for guess in ({"id": 1}, "Some Name"):
            with self.assertRaises(UserError) as caught:
                await writes.create_record("Contact", {"name": "Guess", name: guess})
            self.assertIn("search_records", str(caught.exception))

    async def test_values_inside_a_nested_create_are_checked_too(self):
        """A line created inside an order is a write to another model; a wrong field one
        level down is named, not left to fail inside the ORM."""
        from fullfinity.engine.middleware import get_registry

        registry = get_registry("Contact")
        name = next(n for n, i in registry.items() if i["type"] == "OneToMany")
        with self.assertRaises(UserError) as caught:
            await writes.create_record(
                "Contact", {"name": "Nested", name: [["create", {"not_a_field": 1}]]},
            )
        self.assertIn("not_a_field", str(caught.exception))

    async def test_the_write_tools_teach_every_relation_command(self):
        """The help is prose; the vocabulary is the engine's. Pinned so they cannot drift."""
        from fullfinity.engine.models import COMMAND_VERBS
        from fullfinity.enterprise.mcp.services import catalog

        for tool in ("create_record", "update_record"):
            description = next(t["description"] for t in catalog.TOOLS if t["name"] == tool)
            for verb in COMMAND_VERBS:
                self.assertIn(f'"{verb}"', description, f"{tool} never mentions {verb}")

    async def test_an_unknown_model_is_refused_readably(self):
        with self.assertRaises(UserError):
            await writes.create_record("NoSuchThing", {"name": "x"})

    async def test_an_empty_update_is_refused(self):
        Contact = get_model("Contact")
        contact = (await Contact.create(name="Empty Update"))[0]
        with self.assertRaises(UserError):
            await writes.update_record("Contact", contact.id, {})


class TestCreateAndUpdate(TestCase):
    async def test_a_record_is_created_and_returned(self):
        created = await writes.create_record("Contact", {"name": "Made By Assistant"})
        self.assertEqual(created["model"], "Contact")
        Contact = get_model("Contact")
        found = await Contact.filter(name="Made By Assistant").first()
        self.assertIsNotNone(found)

    async def test_an_update_touches_only_what_was_named(self):
        Contact = get_model("Contact")
        contact = (await Contact.create(name="Before", email="keep@me.test"))[0]
        await writes.update_record("Contact", contact.id, {"name": "After"})
        refreshed = await Contact.filter(id=contact.id).first()
        self.assertEqual(refreshed.name, "After")
        self.assertEqual(refreshed.email, "keep@me.test", "an unnamed field was changed")


class TestDelete(TestCase):
    async def test_deleting_needs_explicit_ids(self):
        """No filter-shaped delete. One bad Q expression must not empty a table."""
        with self.assertRaises(UserError):
            await writes.delete_record("Contact", [])

    async def test_a_partial_delete_is_reported_rather_than_raised(self):
        """At any scale the normal outcome is 'some of them', which an exception cannot say."""
        Contact = get_model("Contact")
        contact = (await Contact.create(name="Deletable"))[0]
        answer = await writes.delete_record("Contact", [contact.id, 99_000_001])
        self.assertIn(contact.id, answer["deleted"])
        self.assertEqual(len(answer["deleted"]) + len(answer["refused"]), 2)
        self.assertIn("message", answer)


class TestListActions(TestCase):
    async def test_orm_machinery_is_not_offered_as_a_button(self):
        """`filter`, `create`, `save` are the ORM, not this model's business."""
        listed = await writes.list_actions("Contact")
        names = {entry["action"] for entry in listed["actions"]}
        for ordinary in ("filter", "create", "update", "delete", "save"):
            self.assertNotIn(ordinary, names)

    async def test_private_helpers_are_not_offered(self):
        listed = await writes.list_actions("Contact")
        self.assertFalse([n for n in listed["actions"] if n["action"].startswith("_")])

    async def test_each_action_says_how_it_treats_a_selection(self):
        listed = await writes.list_actions("Contact")
        for entry in listed["actions"]:
            self.assertIn(
                entry["applies_to"],
                ("the whole selection at once", "each record in turn"),
            )

    async def test_documents_are_listed_beside_actions(self):
        listed = await writes.list_actions("Contact")
        self.assertIn("reports", listed)


class TestResultTranslation(TestCase):
    async def test_a_wizard_is_not_reported_as_done(self):
        """The mistake this translator exists to prevent."""
        answer = results.translate(
            {"type": "wizard", "model": "ApiKeyNewWizard", "title": "New API Key"},
            model="UserApiKey", method="action_new_key",
        )
        self.assertEqual(answer["status"], "needs_input")
        self.assertIn("asks_for", answer)
        self.assertEqual(answer["asks_for"]["model"], "ApiKeyNewWizard")
        self.assertTrue(answer["asks_for"]["fields"], "the questions must come with it")
        self.assertEqual(answer["asks_for"]["prefilled"], {})
        opened_for = results.translate(
            {"type": "wizard", "model": "ApiKeyNewWizard", "ctx": {"active_id": 7, "default_name": "Sync"}},
            model="UserApiKey", method="action_new_key",
        )
        self.assertEqual(
            opened_for["asks_for"]["prefilled"], {"name": "Sync"},
            "what the opening action decided travels with the question",
        )
        asked = {f["field"] for f in answer["asks_for"]["fields"]}
        self.assertFalse(
            asked & {"created_date", "updated_date", "identifier"},
            "bookkeeping columns are not questions anyone can answer",
        )

    async def test_a_warning_toast_is_not_reported_as_success(self):
        """Orange is the action saying it did less than it was asked."""
        answer = results.translate(
            {"type": "notify", "title": "Partly done", "message": "12 of 30",
             "color": "orange"},
            model="X", method="do",
        )
        self.assertEqual(answer["status"], "partial")
        self.assertEqual(answer["severity"], "warning")
        self.assertIn("12 of 30", answer["message"])

    async def test_a_green_toast_is_success(self):
        answer = results.translate(
            {"type": "notify", "title": "Done", "message": "All good", "color": "green"},
            model="X", method="do",
        )
        self.assertEqual(answer["status"], "done")

    async def test_silence_is_success(self):
        answer = results.translate(None, model="X", method="action_confirm")
        self.assertEqual(answer["status"], "done")
        self.assertIn("action_confirm", answer["message"])

    async def test_a_question_comes_with_what_the_form_would_open_with(self):
        """Seen live: Record Payment asked for an amount and a payment method the form
        opens already knowing. The opening values come from the builder the app uses."""
        raw = {"type": "wizard", "model": "McpClientNewWizard", "ctx": {"default_name": "Sync"}}
        answer = await results.with_opening_values(
            results.translate(raw, model="McpClient", method="action_new"), raw,
        )
        prefilled = answer["asks_for"]["prefilled"]
        self.assertEqual(prefilled.get("name"), "Sync", "what the opening action passed wins")
        self.assertIs(prefilled.get("is_public"), True, "the wizard's own default is offered")

    async def test_unsaved_rows_travel_as_creates_and_saved_ones_as_links(self):
        """Seen live: a produce wizard's component lines, which exist only in the open form,
        were sent back as links to temporary ids and refused deep inside the action."""
        saved = [{"id": 4, "display_name": "A"}, {"id": 9, "display_name": "B"}]
        self.assertEqual(results._rows_as_commands(None, saved), [["set", [4, 9]]])

        unsaved = [{
            "id": -2, "display_name": "Desk", "identifier": "", "wizard": {"id": -1},
            "product_variant": {"id": 1, "display_name": "Desk"}, "to_consume": 2.0,
            "note": None,
        }]
        self.assertEqual(
            results._rows_as_commands(None, unsaved),
            [["create", {"product_variant": 1, "to_consume": 2.0}]],
        )

    async def test_a_view_related_button_says_which_records(self):
        """Seen live: an order's "view deliveries" was reported as "a list of Transfer
        records" with no filter — the translation read a key get_action never produces. Fed
        get_action's real output so the two cannot drift apart again."""
        from fullfinity.engine.base import get_action

        contact = (await get_model("Contact").create(name="Opened by a button"))[0]

        one = results.translate(
            await get_action(model="Contact", record_id=contact.id), model="X", method="v",
        )
        self.assertEqual(one["opens"], {"model": "Contact", "record_id": contact.id})

        several = results.translate(
            await get_action(identifier="contacts_action", global_filter=f"Q(id__in=[{contact.id}])"),
            model="X", method="v",
        )
        self.assertEqual(several["opens"]["model"], "Contact")
        self.assertIn(str(contact.id), several["opens"]["filter"] or "")

    async def test_an_unrecognised_shape_is_passed_through(self):
        answer = results.translate({"type": "something_new", "a": 1},
                                   model="X", method="do")
        self.assertEqual(answer["status"], "done")
        self.assertIn("result", answer)
