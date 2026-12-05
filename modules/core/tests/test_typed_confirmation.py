# SPDX-License-Identifier: Apache-2.0
"""Type-to-confirm: an action that cannot be undone runs only once the person has TYPED a phrase.

Declared on the method (`@Model.type_to_confirm`), enforced at the door: `/api/execute` answers a
call without the typed phrase with a 428 challenge and runs nothing, so the dialog is never the
only guard. These pin the refusal (missing, wrong, right phrase; one record, several, no
record), the declaration surviving an override, the database drop, and the views gate that
keeps a button from asking twice.
"""
import inspect
import json
import os
import tempfile
from urllib.parse import quote

from fastapi.responses import JSONResponse

from fullfinity.engine.api.api import execute_method
from fullfinity.engine.base import Model, get_model
from fullfinity.engine.client_callable import _underlying
from fullfinity.engine.exceptions import InternalError, ORMError, UserError
from fullfinity.engine.testing import TestCase
from fullfinity.engine.typed_confirmation import (
    TYPED_CONFIRMATION_HEADER,
    TYPED_CONFIRMATION_REQUIRED,
    TYPED_CONFIRMATION_STATUS,
    TypedConfirmation,
    confirmation_for,
    mark_type_to_confirm,
    phrases_match,
    require_typed_confirmation,
    typed_confirmation_of,
)
from fullfinity.engine.view_gate import check_typed_confirm_buttons
from fullfinity.engine.view_prop_schema import normalize_confirm

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))


class _Req:
    """What the dispatcher reads off a request: its JSON body and its headers."""

    def __init__(self, body, typed=None):
        self._body = body
        self.headers = {} if typed is None else {TYPED_CONFIRMATION_HEADER: quote(typed)}

    async def json(self):
        return self._body


def _challenge(response):
    """The 428 body, or None when the call was let through."""
    if not isinstance(response, JSONResponse) or response.status_code != TYPED_CONFIRMATION_STATUS:
        return None
    return json.loads(bytes(response.body))


class _Declared:
    """Temporarily declare a real, harmless method as type-to-confirm (restored on exit)."""

    def __init__(self, model, method, **spec):
        self.func = _underlying(inspect.getattr_static(get_model(model), method))
        self.spec = TypedConfirmation(**spec)

    def __enter__(self):
        mark_type_to_confirm(self.func, self.spec)
        return self

    def __exit__(self, *exc):
        del self.func.__typed_confirmation__


class TestTypedConfirmationAtTheDoor(TestCase):
    async def _activities(self, *names):
        admin = await self.ensure_admin_user()
        self.act_as(admin)
        activity_type = await get_model("ActivityType").filter().first()
        if activity_type is None:
            self.skipTest("no activity type is seeded")
        contact = (await get_model("Contact").create(name="Typed Confirmation Host"))[0]
        return list(await get_model("Activity").create([
            {"name": name, "activity_type": activity_type.id, "model": "Contact", "record": contact.id}
            for name in names
        ]))

    async def _exists(self, activity_id):
        return await get_model("Activity").filter(id=activity_id).first() is not None

    async def test_a_call_without_the_typed_name_is_refused_and_nothing_runs(self):
        (activity,) = await self._activities("Close the Ørsted account")
        with _Declared("Activity", "action_cancel", message="Delete this activity?"):
            response = await execute_method("Activity", "action_cancel", request=_Req({"ids": [activity.id]}))
        body = _challenge(response)
        self.assertIsNotNone(body, "an unconfirmed call must be challenged, not run")
        self.assertEqual(body["code"], TYPED_CONFIRMATION_REQUIRED)
        self.assertEqual(body["phrase"], "Close the Ørsted account", "the record's name is what is typed")
        self.assertEqual(body["message"], "Delete this activity?")
        self.assertFalse(body["mismatch"])
        self.assertTrue(await self._exists(activity.id), "a refused call must not have run")

    async def test_a_wrong_phrase_is_refused_too(self):
        (activity,) = await self._activities("Quarterly review")
        with _Declared("Activity", "action_cancel", message="Delete this activity?"):
            response = await execute_method(
                "Activity", "action_cancel", request=_Req({"ids": [activity.id]}, typed="Quarterly"))
        body = _challenge(response)
        self.assertIsNotNone(body)
        self.assertTrue(body["mismatch"], "a typed phrase that differs is reported as a mismatch")
        self.assertTrue(await self._exists(activity.id))

    async def test_the_typed_name_lets_it_run(self):
        (activity,) = await self._activities("Close the Ørsted account")
        with _Declared("Activity", "action_cancel", message="Delete this activity?"):
            response = await execute_method(
                "Activity", "action_cancel",
                request=_Req({"ids": [activity.id]}, typed="  Close the Ørsted account "))
        self.assertIsNone(_challenge(response), "the right phrase (URI-encoded, padded) is accepted")
        self.assertFalse(await self._exists(activity.id), "the confirmed call ran")

    async def test_several_records_type_their_count(self):
        first, second = await self._activities("One", "Two")
        with _Declared("Activity", "action_cancel", message="Delete these activities?"):
            body = _challenge(await execute_method(
                "Activity", "action_cancel", request=_Req({"ids": [first.id, second.id]})))
            self.assertEqual(body["phrase"], "2", "a list of names cannot be typed; the count can")
            self.assertEqual(body["count"], 2)
            response = await execute_method(
                "Activity", "action_cancel", request=_Req({"ids": [first.id, second.id]}, typed="2"))
        self.assertIsNone(_challenge(response))
        self.assertFalse(await self._exists(first.id))
        self.assertFalse(await self._exists(second.id))

    async def test_an_action_without_a_record_types_its_fixed_word(self):
        self.act_as(await self.ensure_admin_user())
        with _Declared("OnboardingStep", "dismiss_nudge", message="Forget this?", word="DELETE"):
            body = _challenge(await execute_method(
                "OnboardingStep", "dismiss_nudge", request=_Req({"request_body": {"key": "Contact:x"}})))
            self.assertEqual(body["phrase"], "DELETE")
            response = await execute_method(
                "OnboardingStep", "dismiss_nudge",
                request=_Req({"request_body": {"key": "Contact:x"}}, typed="DELETE"))
        self.assertIsNone(_challenge(response))

    async def test_a_name_declaration_on_an_action_without_a_record_is_a_developer_error(self):
        self.act_as(await self.ensure_admin_user())
        with _Declared("OnboardingStep", "dismiss_nudge", message="Forget this?"):
            with self.assertRaises(InternalError):
                await execute_method(
                    "OnboardingStep", "dismiss_nudge", request=_Req({"request_body": {"key": "k"}}))

    async def test_an_undeclared_method_is_never_challenged(self):
        (activity,) = await self._activities("Plain")
        response = await execute_method("Activity", "action_cancel", request=_Req({"ids": [activity.id]}))
        self.assertIsNone(_challenge(response))


class TestARouteAsksTheSameDeclaration(TestCase):
    """A route that performs a declared action itself (a customer console with its own dialog)
    asks the method's declaration, so it cannot ask a different phrase than the back office."""

    async def test_a_route_asks_what_the_door_asks(self):
        (activity,) = await TestTypedConfirmationAtTheDoor._activities(self, "Renew the lease")
        with _Declared("Activity", "action_cancel", message="Delete this activity?"):
            asked = await confirmation_for(activity, "action_cancel")
            door = _challenge(await execute_method(
                "Activity", "action_cancel", request=_Req({"ids": [activity.id]})))
            self.assertEqual(asked, {"phrase": door["phrase"], "message": door["message"]})
            for wrong in (None, "", "Renew", "renew the lease"):
                with self.assertRaises(UserError):
                    await require_typed_confirmation(activity, "action_cancel", wrong)
            await require_typed_confirmation(activity, "action_cancel", " Renew the lease ")
        with _Declared("Activity", "action_cancel", message="Delete?", word="DELETE"):
            self.assertEqual((await confirmation_for(activity, "action_cancel"))["phrase"], "DELETE")

    async def test_a_route_naming_an_undeclared_method_is_a_developer_error(self):
        (activity,) = await TestTypedConfirmationAtTheDoor._activities(self, "Plain")
        self.assertIsNone(await confirmation_for(activity, "action_cancel"))
        with self.assertRaises(InternalError):
            await require_typed_confirmation(activity, "action_cancel", "Plain")


class TestTypedConfirmationDeclaration(TestCase):
    async def test_an_override_that_forgets_the_decorator_stays_declared(self):
        class Base:
            async def action_destroy(self):
                pass

        mark_type_to_confirm(Base.__dict__["action_destroy"], TypedConfirmation(message="Destroy?"))

        class Extension(Base):
            async def action_destroy(self):  # an __inherit__ override, no decorator
                pass

        self.assertIsNotNone(typed_confirmation_of(Extension, "action_destroy"),
                             "removing the requirement must not happen by omission")
        self.assertIsNone(typed_confirmation_of(Extension, "_private"))

    async def test_the_decorator_refuses_an_empty_message_or_word(self):
        with self.assertRaises(ORMError):
            Model.type_to_confirm(message="  ")
        with self.assertRaises(ORMError):
            Model.type_to_confirm(message="Destroy?", word=" ")
        decorated = Model.type_to_confirm(message=" Destroy? ", word=" DELETE ")(lambda self: None)
        self.assertEqual(decorated.__typed_confirmation__, TypedConfirmation(message="Destroy?", word="DELETE"))

    async def test_matching_ignores_only_surrounding_whitespace(self):
        self.assertTrue(phrases_match(" acme.example ", "acme.example"))
        self.assertFalse(phrases_match("ACME.example", "acme.example"))
        self.assertFalse(phrases_match(None, "acme.example"))

    async def test_a_view_cannot_declare_it(self):
        with self.assertRaises(UserError) as ctx:
            normalize_confirm({"message": "Erase?", "type_to_confirm": True}, location="v")
        self.assertIn("@Model.type_to_confirm", str(ctx.exception))


class TestDatabaseDropAsksForTheName(TestCase):
    async def test_dropping_a_database_without_its_typed_name_is_refused(self):
        from fullfinity.engine.api.database import delete_existing_database

        # Refused before anything is touched, so a name that exists nowhere is safe to use.
        name = "dev_scratch_typed_confirm_never_created"
        body = _challenge(await delete_existing_database(name, _Req({})))
        self.assertIsNotNone(body)
        self.assertEqual(body["phrase"], name)
        body = _challenge(await delete_existing_database(name, _Req({}, typed="something else")))
        self.assertTrue(body["mismatch"])


class TestTypedConfirmButtonsGate(TestCase):
    async def test_the_tree_has_no_button_that_asks_twice(self):
        self.assertEqual(check_typed_confirm_buttons(_REPO_ROOT), [])

    async def test_a_confirm_on_a_typed_method_button_is_reported(self):
        class Fragment:
            async def action_destroy(self):
                pass

        mark_type_to_confirm(Fragment.__dict__["action_destroy"], TypedConfirmation(message="Destroy?"))
        classes = {"Widget": [Fragment]}
        view = """
- data_type: UiView
  identifier: widget_form_view
  type: Form
  model: Widget
  arch:
  - type: actionButton
    anchor: destroy
    properties:
      method: action_destroy
      confirm: Destroy it?
  - type: actionButton
    anchor: keep
    properties:
      method: action_keep
      confirm: Keep it?
- data_type: UiView
  identifier: widget_form_view_extra
  inherited_view: widget_form_view
  arch:
    operations:
    - action: add
      target: {anchor: destroy}
      position: after
      value:
        type: actionButton
        anchor: destroy_again
        properties:
          method: action_destroy
          confirm: {message: Really?}
"""
        with tempfile.TemporaryDirectory() as root:
            module = os.path.join(root, "custom", "typed_gate_probe")
            os.makedirs(os.path.join(module, "views"))
            with open(os.path.join(module, "manifest.yaml"), "w") as fh:
                fh.write("identifier: typed_gate_probe\nname: Probe\n")
            with open(os.path.join(module, "views", "widget_views.yaml"), "w") as fh:
                fh.write(view)
            violations = check_typed_confirm_buttons(root, only_module="typed_gate_probe", classes=classes)
        self.assertEqual(len(violations), 2, violations)
        self.assertTrue(all("Widget.action_destroy" in line for line in violations))
        self.assertTrue(any("widget_form_view_extra" in line for line in violations),
                        "an inheriting view is judged against its base's model")
