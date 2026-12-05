# SPDX-License-Identifier: Apache-2.0
"""Automations engine tests — reflection surfacing, event dispatch, On-Update gating,
loop guard, Call Method validation, and the webhook signature round-trip.

The registry is normally rebuilt on the request path (db.py coherence) after a rule change;
tests create rules inside one transaction, so they call _activate(self.env) to load the index
(and clear the migration guard) the same way a subsequent request's steady state would.
"""

import hashlib
import hmac
import time
from unittest.mock import AsyncMock, patch

from fullfinity.engine.testing import TestCase
from fullfinity.engine.env import Env
from fullfinity.engine.context import get_model
from fullfinity.engine.automation_registry import AutomationRegistry, automation_methods
from fullfinity.engine.automation_dispatch import verify_webhook_signature


async def _model_registry(name):
    return await get_model("ModelRegistry").filter(name=name).first()


async def _activate(env):
    """Rebuild the index and make sure the dispatcher is live: inside a schema window
    (a real migration) it correctly skips, so a test that wants dispatch must be outside one."""
    await AutomationRegistry.rebuild(env)
    Env._schema_unstable_dbs.discard(env.db_name)


class _DispatchCase(TestCase):
    """Base for tests that activate the dispatcher. The compiled index is process-global and
    survives a test's savepoint rollback (in production it rebuilds at each request boundary
    after a version bump — tests share one long-lived env with no such boundary), so a test
    must reset it or a stale rule would fire on unrelated later tests. The schema window is
    put back as the test found it — not opened: re-adding the db unconditionally left the
    window open for the rest of the run (lenient reads, narrowed writes, no dispatch)."""

    async def setUp(self):
        await super().setUp()
        self._window_was_open = Env.schema_window_open(self.env.db_name)

    async def tearDown(self):
        AutomationRegistry._index.pop(self.env.db_name, None)
        if self._window_was_open:
            Env._schema_unstable_dbs.add(self.env.db_name)
        else:
            Env._schema_unstable_dbs.discard(self.env.db_name)
        await super().tearDown()


class ReflectionTest(TestCase):
    async def test_surfaces_instance_methods_only(self):
        methods = automation_methods("Activity")
        # Activity declares action_done(self) / action_cancel(self) — no-arg instance methods.
        assert "action_done" in methods, methods.keys()
        assert "action_cancel" in methods
        # Never the base ORM surface, lifecycle hooks, or private helpers.
        for banned in ("create", "update", "delete", "filter", "save", "serialize"):
            assert banned not in methods, f"{banned} must not be surfaced"

    async def test_unknown_model_is_empty(self):
        assert automation_methods("NoSuchModelXYZ") == {}


class CreateDispatchTest(_DispatchCase):
    async def test_on_creation_runs_update_record(self):
        model = await _model_registry("Contact")
        rule = await get_model("AutomationRule").create(
            name="Stamp website on new contact",
            model=model.id,
            trigger="On Creation",
            active=True,
        )
        await get_model("AutomationAction").create(
            automation=rule.id,
            kind="Update Record",
            field_values={"website": "https://set-by-automation.example"},
        )
        await _activate(self.env)

        contact = await get_model("Contact").create(name="Dispatch Target")
        from fullfinity.engine.models import Model
        await Model.flush()
        fresh = await get_model("Contact").filter(id=contact.id).first()
        assert fresh.website == "https://set-by-automation.example", fresh.website
        # And a log row was written.
        logs = await get_model("AutomationLog").filter(automation=rule.id).all()
        assert any(l.result == "Success" for l in logs), [l.result for l in logs]

    async def test_condition_gates_dispatch(self):
        model = await _model_registry("Contact")
        rule = await get_model("AutomationRule").create(
            name="Only customers", model=model.id, trigger="On Creation", active=True,
            condition={"type": "condition", "field": "is_customer", "operator": "is true", "value": True},
        )
        await get_model("AutomationAction").create(
            automation=rule.id, kind="Update Record", field_values={"website": "matched"},
        )
        await _activate(self.env)

        plain = await get_model("Contact").create(name="A Lead", is_customer=False)
        customer = await get_model("Contact").create(name="A Customer", is_customer=True)
        assert (await get_model("Contact").filter(id=plain.id).first()).website != "matched"
        assert (await get_model("Contact").filter(id=customer.id).first()).website == "matched"


class BranchingTest(_DispatchCase):
    async def test_child_branch_gated_by_condition(self):
        model = await _model_registry("Contact")
        rule = await get_model("AutomationRule").create(
            name="Branching on create", model=model.id, trigger="On Creation", active=True,
        )
        # Root always runs; its child runs only for customers (a branch).
        root = await get_model("AutomationAction").create(
            automation=rule.id, kind="Update Record", sequence=10, field_values={"website": "root-ran"},
        )
        await get_model("AutomationAction").create(
            automation=rule.id, parent=root.id, kind="Update Record", sequence=10,
            condition={"type": "condition", "field": "is_customer", "operator": "is true", "value": True},
            field_values={"phone": "child-ran"},
        )
        await _activate(self.env)

        lead = await get_model("Contact").create(name="Lead", is_customer=False)
        customer = await get_model("Contact").create(name="Customer", is_customer=True)
        fresh_lead = await get_model("Contact").filter(id=lead.id).first()
        fresh_customer = await get_model("Contact").filter(id=customer.id).first()
        # Root ran for both; the gated child ran only for the customer.
        assert fresh_lead.website == "root-ran" and fresh_lead.phone != "child-ran"
        assert fresh_customer.website == "root-ran" and fresh_customer.phone == "child-ran"


class UpdateDispatchTest(_DispatchCase):
    async def test_watched_field_gates_update(self):
        model = await _model_registry("Contact")
        rule = await get_model("AutomationRule").create(
            name="On phone change", model=model.id, trigger="On Update", active=True,
            trigger_fields=["phone"],
        )
        await get_model("AutomationAction").create(
            automation=rule.id, kind="Update Record", field_values={"website": "phone-changed"},
        )
        await _activate(self.env)

        contact = await get_model("Contact").create(name="Watched")
        # Changing only `name` must NOT fire (phone is the watched field).
        await contact.update(name="Watched 2")
        assert (await get_model("Contact").filter(id=contact.id).first()).website != "phone-changed"
        # Changing `phone` fires.
        await contact.update(phone="+1 555 0100")
        assert (await get_model("Contact").filter(id=contact.id).first()).website == "phone-changed"

    async def test_condition_only_update_fires_on_every_matching_update(self):
        # A rule with a condition but NO watched fields must fire whenever a MATCHING record is
        # updated — even if it already matched before the edit (the "when an order containing X
        # is updated, set a field" case). It must NOT require a transition into the filter.
        model = await _model_registry("Contact")
        rule = await get_model("AutomationRule").create(
            name="Stamp matching", model=model.id, trigger="On Update", active=True,
            condition={"type": "condition", "field": "name", "operator": "contains", "value": "Keep"},
        )
        await get_model("AutomationAction").create(
            automation=rule.id, kind="Update Record", field_values={"website": "stamped"},
        )
        await _activate(self.env)

        contact = await get_model("Contact").create(name="Keep Me")  # already matches the filter
        # An unrelated edit to the already-matching record must still fire the rule.
        await contact.update(phone="+1 555 0101")
        assert (await get_model("Contact").filter(id=contact.id).first()).website == "stamped"

    async def test_loop_guard_stops_self_retrigger(self):
        # A rule with no watched fields / no condition whose action rewrites the same record
        # would re-enter update forever without the per-transaction (rule, record) guard.
        model = await _model_registry("Contact")
        rule = await get_model("AutomationRule").create(
            name="Rewrite website", model=model.id, trigger="On Update", active=True,
        )
        await get_model("AutomationAction").create(
            automation=rule.id, kind="Update Record", field_values={"website": "rewritten"},
        )
        await _activate(self.env)

        contact = await get_model("Contact").create(name="Loopy")
        await contact.update(phone="x")  # triggers the rule, which updates website → would loop
        assert (await get_model("Contact").filter(id=contact.id).first()).website == "rewritten"


class DeleteDispatchTest(_DispatchCase):
    async def test_on_deletion_logs(self):
        model = await _model_registry("Contact")
        rule = await get_model("AutomationRule").create(
            name="Log deletes", model=model.id, trigger="On Deletion", active=True,
        )
        await get_model("AutomationAction").create(
            automation=rule.id, kind="Create Activity", activity_summary="deleted",
            activity_type=None,
        )
        await _activate(self.env)
        contact = await get_model("Contact").create(name="To Delete")
        await contact.delete()
        # The action has no activity_type so it errors — but the rule still fired and logged.
        logs = await get_model("AutomationLog").filter(automation=rule.id).all()
        assert logs, "on-deletion rule should have produced a log row"


class CallMethodValidationTest(TestCase):
    async def test_rejects_unsurfaced_method(self):
        from fullfinity.engine.exceptions import ValidationError

        model = await _model_registry("Contact")
        rule = await get_model("AutomationRule").create(
            name="Bad method", model=model.id, trigger="On Creation", active=True,
        )
        raised = False
        try:
            await get_model("AutomationAction").create(
                automation=rule.id, kind="Call Method", method="definitely_not_a_method",
            )
        except ValidationError:
            raised = True
        assert raised, "a Call Method action naming a non-surfaced method must be rejected"


class ActionModelResolutionTest(TestCase):
    """The action drawer's branch-condition FilterBuilder needs the rule's model on the
    action form (it reads a sibling field's value). AutomationAction.model is a related
    field mirroring automation.model — it must resolve both for a saved action AND for a
    brand-new drawer row (built via Model.new with the parent rule passed as context,
    exactly the ui-effect init path the frontend uses)."""

    async def test_saved_action_resolves_model(self):
        model = await _model_registry("Contact")
        rule = await get_model("AutomationRule").create(
            name="Res rule", model=model.id, trigger="On Creation", active=True,
        )
        action = await get_model("AutomationAction").create(
            automation=rule.id, kind="Update Record", field_values={"website": "x"},
        )
        fresh = await get_model("AutomationAction").filter(id=action.id).first()
        await fresh.fetch_related("model")
        assert fresh.model is not None and fresh.model.id == model.id

    async def test_new_drawer_row_resolves_model_from_parent(self):
        # Mirror /api/ui-effect init_mode: a new AutomationAction built with the parent rule
        # supplied as the `automation` value must expose model = the rule's model, so the
        # FilterBuilder can offer that model's fields before the row is ever saved.
        model = await _model_registry("Contact")
        rule = await get_model("AutomationRule").create(
            name="Drawer rule", model=model.id, trigger="On Creation", active=True,
        )
        AutomationAction = get_model("AutomationAction")
        stub = await AutomationAction.new({"automation": {"id": rule.id, "model": model.id}}, init_mode=True)
        await stub.fetch_related("model")
        assert stub.model is not None and stub.model.id == model.id, "new drawer row must inherit the rule's model"


class FieldValueCoercionTest(TestCase):
    async def test_relation_dict_coerced_to_id(self):
        # The KeyValueEditor stores a relational value as {"id": …, "display_name": …}; the
        # dispatcher must hand the ORM the bare id. Scalars pass through untouched.
        from fullfinity.engine.automation_dispatch import _resolve_field_values

        parent = await get_model("Contact").create(name="Parent Co")
        child = await get_model("Contact").create(name="Child Co")
        resolved = await _resolve_field_values(
            {"parent": {"id": parent.id, "display_name": "Parent Co"}, "website": "x"}, child
        )
        assert resolved["parent"] == parent.id, resolved
        assert resolved["website"] == "x"

    async def test_m2m_list_coerced_to_replace_command(self):
        # A ManyToMany value from the multi-record picker is [{id, command?}, …]; the dispatcher
        # must turn it into a replace command carrying only the still-selected ids.
        from fullfinity.engine.automation_dispatch import _resolve_field_values

        c = await get_model("Contact").create(name="C")
        resolved = await _resolve_field_values(
            {"tags": [{"id": 3, "command": "link"}, {"id": 4}, {"id": 5, "command": "unlink"}]}, c
        )
        assert resolved["tags"] == [["set", [3, 4]]], resolved


class ModelChangeResetTest(TestCase):
    async def test_model_change_clears_condition_watched_and_actions(self):
        # Changing the target model must reset the condition, watched fields and every action —
        # they reference the old model's fields. Backend-enforced so it holds for the form save
        # AND the visual builder's set_settings.
        contact_m = await _model_registry("Contact")
        user_m = await _model_registry("User")
        rule = await get_model("AutomationRule").create(
            name="Reset me", model=contact_m.id, trigger="On Update", active=True,
            condition={"type": "condition", "field": "name", "operator": "contains", "value": "x"},
            trigger_fields=["name"],
        )
        await get_model("AutomationAction").create(
            automation=rule.id, kind="Update Record", field_values={"website": "x"}
        )
        assert await get_model("AutomationAction").filter(automation=rule.id).count() == 1

        await rule.update(model=user_m.id)
        fresh = await get_model("AutomationRule").filter(id=rule.id).first()
        assert fresh.model_id == user_m.id
        assert fresh.condition is None
        assert fresh.trigger_fields is None
        assert await get_model("AutomationAction").filter(automation=rule.id).count() == 0

    async def test_non_model_update_keeps_actions(self):
        # A normal edit that doesn't change the model must NOT wipe the actions/condition.
        model = await _model_registry("Contact")
        rule = await get_model("AutomationRule").create(
            name="Keep", model=model.id, trigger="On Update", active=True,
            condition={"type": "condition", "field": "name", "operator": "contains", "value": "x"},
        )
        await get_model("AutomationAction").create(automation=rule.id, kind="Update Record", field_values={"website": "x"})
        await rule.update(name="Renamed")
        fresh = await get_model("AutomationRule").filter(id=rule.id).first()
        assert fresh.condition is not None
        assert await get_model("AutomationAction").filter(automation=rule.id).count() == 1


class WebhookSignatureTest(TestCase):
    async def test_roundtrip(self):
        secret = "s3cret-key"
        body = b'{"hello":"world"}'
        ts = str(int(time.time()))
        sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
        header = f"t={ts},v1={sig}"
        assert verify_webhook_signature(secret, body, header) is True
        assert verify_webhook_signature(secret, body, f"t={ts},v1=deadbeef") is False
        assert verify_webhook_signature("wrong", body, header) is False
        # Stale timestamp rejected.
        old_ts = str(int(time.time()) - 10_000)
        old_sig = hmac.new(secret.encode(), f"{old_ts}.".encode() + body, hashlib.sha256).hexdigest()
        assert verify_webhook_signature(secret, body, f"t={old_ts},v1={old_sig}") is False


class InboundWebhookSetupTest(TestCase):
    """An On Webhook automation must be callable from what its form shows: the full address,
    and a secret the person setting up the sender typed. The secret used to be minted, never
    shown and not settable, so every call was refused; a rule switched to On Webhook after its
    first save got no token, so it had no address."""

    async def test_switching_to_webhook_gives_an_address(self):
        model = await _model_registry("Contact")
        rule = await get_model("AutomationRule").create(
            name="Later a webhook", model=model.id, trigger="On Creation", active=True)
        assert not rule.webhook_token
        await rule.update(trigger="On Webhook")
        fresh = await get_model("AutomationRule").filter(id=rule.id).first()
        assert fresh.webhook_token

        with patch("fullfinity.modules.core.models.automation.get_base_url",
                   AsyncMock(return_value="https://erp.example.com")):
            fresh = await get_model("AutomationRule").filter(id=rule.id).first()
            await fresh.hydrate_calculated_fields(only_fields={"webhook_url"})
        assert fresh.webhook_url == (
            f"https://erp.example.com/webhook/in/{self.env.db_name}/{fresh.webhook_token}"
        ), fresh.webhook_url

    async def test_the_typed_secret_is_the_one_a_call_is_checked_against(self):
        model = await _model_registry("Contact")
        rule = await get_model("AutomationRule").create(
            name="Inbound", model=model.id, trigger="On Webhook", active=True,
            webhook_secret="shared-with-sender")
        fresh = await get_model("AutomationRule").filter(id=rule.id).first()
        body = b'{"order":"42"}'
        ts = str(int(time.time()))
        sig = hmac.new(b"shared-with-sender", f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
        assert verify_webhook_signature(fresh.webhook_secret, body, f"t={ts},v1={sig}") is True

    async def test_a_rule_with_no_secret_refuses_every_call(self):
        model = await _model_registry("Contact")
        rule = await get_model("AutomationRule").create(
            name="No secret yet", model=model.id, trigger="On Webhook", active=True)
        fresh = await get_model("AutomationRule").filter(id=rule.id).first()
        assert not fresh.webhook_secret
        assert verify_webhook_signature(fresh.webhook_secret, b"{}", "t=1,v1=x") is False


class WebhookRetryTest(TestCase):
    async def test_retry_requeues_with_the_webhooks_current_address(self):
        """Retry is pressed after fixing what failed, and that is often the webhook's own
        address: a retry that kept the queued snapshot sent to the broken address again."""
        hook = await get_model("Webhook").create(
            name="Warehouse", url="https://old.example.com/in", secret="old")
        delivery = await get_model("WebhookDelivery").enqueue(
            url=hook.url, secret="old", payload={"x": 1}, event="Contact.create", webhook=hook)
        await delivery.update(send_state="Failed", retry_count=3, error="HTTP 404")
        await hook.update(url="https://new.example.com/in", secret="new")

        await delivery.action_retry()
        fresh = await get_model("WebhookDelivery").filter(id=delivery.id).first()
        assert fresh.send_state == "Queued"
        assert fresh.retry_count == 0
        assert fresh.url == "https://new.example.com/in"
        assert fresh.secret == "new"

    async def test_a_sent_delivery_is_not_resent(self):
        hook = await get_model("Webhook").create(name="Done", url="https://x.example.com/in")
        delivery = await get_model("WebhookDelivery").enqueue(
            url=hook.url, secret="", payload={}, event="Contact.create", webhook=hook)
        await delivery.update(send_state="Sent")
        await delivery.action_retry()
        fresh = await get_model("WebhookDelivery").filter(id=delivery.id).first()
        assert fresh.send_state == "Sent"


class SendWebhookDispatchTest(_DispatchCase):
    async def test_a_send_webhook_step_queues_a_delivery(self):
        """Every Send Webhook step used to raise (the delivery was created with a field it does
        not have), so no automation ever sent a webhook — only its History said Error."""
        model = await _model_registry("Contact")
        hook = await get_model("Webhook").create(name="CRM feed", url="https://feed.example.com/in")
        rule = await get_model("AutomationRule").create(
            name="Tell the feed", model=model.id, trigger="On Creation", active=True)
        await get_model("AutomationAction").create(
            automation=rule.id, kind="Send Webhook", webhook=hook.id)
        await _activate(self.env)

        contact = await get_model("Contact").create(name="Webhook Target")
        from fullfinity.engine.models import Model
        await Model.flush()
        logs = await get_model("AutomationLog").filter(automation=rule.id).all()
        assert [l.result for l in logs] == ["Success"], [(l.result, l.error) for l in logs]
        deliveries = await get_model("WebhookDelivery").filter(webhook=hook.id).all()
        assert len(deliveries) == 1
        assert deliveries[0].event == "Contact.create"
        assert deliveries[0].payload["record_id"] == contact.id

    async def test_a_record_with_a_date_is_delivered_as_json(self):
        """A record with a Date field used to fail its Send Webhook step: the date reached the
        delivery's JSON payload as a Python date, which it refuses, so no delivery was made."""
        from datetime import date

        model = await _model_registry("WorkScheduleHoliday")
        hook = await get_model("Webhook").create(name="Calendar feed", url="https://cal.example.com/in")
        rule = await get_model("AutomationRule").create(
            name="Tell the calendar", model=model.id, trigger="On Creation", active=True)
        await get_model("AutomationAction").create(
            automation=rule.id, kind="Send Webhook", webhook=hook.id)
        await _activate(self.env)

        holiday = await get_model("WorkScheduleHoliday").create(
            name="Founders Day", date_from=date(2026, 7, 4))
        from fullfinity.engine.models import Model
        await Model.flush()
        logs = await get_model("AutomationLog").filter(automation=rule.id).all()
        assert [l.result for l in logs] == ["Success"], [(l.result, l.error) for l in logs]
        deliveries = await get_model("WebhookDelivery").filter(webhook=hook.id).all()
        assert len(deliveries) == 1
        assert deliveries[0].payload["record_id"] == holiday.id
        assert deliveries[0].payload["data"]["date_from"] == "2026-07-04"


class WebhookTriggersTest(_DispatchCase):
    """A webhook is only a destination; an automation's Send Webhook step fires it. The form
    used to say nothing of that, so a webhook with no automation silently never fired."""

    async def test_the_webhook_lists_the_automations_that_send_it(self):
        model = await _model_registry("Contact")
        hook = await get_model("Webhook").create(name="Listed", url="https://l.example.com/in")
        other = await get_model("Webhook").create(name="Other", url="https://o.example.com/in")
        Rule = get_model("AutomationRule")
        on = await Rule.create(name="On", model=model.id, trigger="On Creation", active=True,
                               actions=[["create", {"kind": "Send Webhook", "webhook": hook.id}]])
        off = await Rule.create(name="Off", model=model.id, trigger="On Update", active=False,
                                actions=[["create", {"kind": "Send Webhook", "webhook": hook.id}]])
        # A step that names the webhook but is not a Send Webhook step does not send it.
        await Rule.create(name="Not a send", model=model.id, trigger="On Creation", active=True,
                          actions=[["create", {"kind": "Update Record", "webhook": hook.id}]])
        await Rule.create(name="Elsewhere", model=model.id, trigger="On Creation", active=True,
                          actions=[["create", {"kind": "Send Webhook", "webhook": other.id}]])

        hooks = await get_model("Webhook").filter(id__in=[hook.id, other.id]).order_by("id ASC").all()
        listed = hooks[0]
        assert sorted(r.id for r in listed.triggers) == sorted([on.id, off.id])
        assert listed.has_active_trigger is True
        assert [r.name for r in hooks[1].triggers] == ["Elsewhere"]

        # Switched off: it is still listed, and the webhook now never fires.
        await on.update(active=False)
        fresh = await get_model("Webhook").filter(id=hook.id).first()
        assert len(fresh.triggers) == 2
        assert fresh.has_active_trigger is False

    async def test_the_triggers_reach_the_form(self):
        from fullfinity.engine.utils import serialize

        model = await _model_registry("Contact")
        hook = await get_model("Webhook").create(name="Shown", url="https://s.example.com/in")
        rule = await get_model("AutomationRule").create(
            name="Shown rule", model=model.id, trigger="On Creation", active=True,
            actions=[["create", {"kind": "Send Webhook", "webhook": hook.id}]])
        fresh = await get_model("Webhook").filter(id=hook.id).first()
        out = await serialize(fresh)
        assert [t["id"] for t in out["triggers"]] == [rule.id]
        assert out["has_active_trigger"] is True

    async def test_the_form_fetch_computes_them_and_their_columns(self):
        """The form reads a narrow field list, nested paths included. A non-stored calculated
        collection used to go to the junction loader there and fail on a through model that
        does not exist — so the webhook form could not open."""
        from fullfinity.engine.utils import serialize

        model = await _model_registry("Contact")
        hook = await get_model("Webhook").create(name="Narrow", url="https://w.example.com/in")
        rule = await get_model("AutomationRule").create(
            name="Narrow rule", model=model.id, trigger="On Update", active=True,
            actions=[["create", {"kind": "Send Webhook", "webhook": hook.id}]])
        fresh = await (
            get_model("Webhook").filter(id=hook.id)
            .with_fields("name", "triggers", "triggers__name", "triggers__model",
                         "triggers__trigger", "has_active_trigger")
            .first()
        )
        assert [r.id for r in fresh.triggers] == [rule.id]
        assert fresh.triggers[0].model.id == model.id
        assert fresh.has_active_trigger is True
        out = await serialize(fresh)
        assert out["triggers"][0]["trigger"] == "On Update"

    async def test_a_webhook_with_no_automation_never_fires(self):
        hook = await get_model("Webhook").create(name="Lonely", url="https://n.example.com/in")
        fresh = await get_model("Webhook").filter(id=hook.id).first()
        assert list(fresh.triggers or []) == []
        assert fresh.has_active_trigger is False

    async def test_add_trigger_sets_up_an_automation_that_sends_it(self):
        model = await _model_registry("Contact")
        hook = await get_model("Webhook").create(name="Signups", url="https://up.example.com/in")
        opened = await hook.action_add_trigger()
        assert opened["model"] == "WebhookTriggerWizard"
        assert opened["ctx"] == {"default_webhook": hook.id}

        Wizard = get_model("WebhookTriggerWizard")
        defaults = await Wizard._default_get(opened["ctx"])
        assert defaults["webhook"].id == hook.id
        wizard = await Wizard.new({"webhook": hook.id, "model": model.id, "trigger": "On Creation"})
        result = await wizard.action_create()
        assert result == {"type": "close", "reload": True}

        rules = (await get_model("Webhook").filter(id=hook.id).first()).triggers
        assert len(rules) == 1
        assert rules[0].trigger == "On Creation" and rules[0].active
        await _activate(self.env)
        await get_model("Contact").create(name="Fires the trigger")
        from fullfinity.engine.models import Model
        await Model.flush()
        deliveries = await get_model("WebhookDelivery").filter(webhook=hook.id).all()
        assert [d.event for d in deliveries] == ["Contact.create"]

    async def test_a_date_trigger_needs_its_date_field(self):
        from fullfinity.engine.exceptions import ValidationError

        model = await _model_registry("Contact")
        hook = await get_model("Webhook").create(name="Dated", url="https://d.example.com/in")
        wizard = await get_model("WebhookTriggerWizard").new(
            {"webhook": hook.id, "model": model.id, "trigger": "On Time Condition"})
        with self.assertRaises(ValidationError):
            await wizard.action_create()

    async def test_send_test_logs_a_delivery_and_says_what_happened(self):
        hook = await get_model("Webhook").create(name="Probe", url="https://p.example.com/in", secret="s")
        with patch("fullfinity.engine.environment.is_live", AsyncMock(return_value=False)):
            result = await hook.action_send_test()
        # The test database is never live, so nothing leaves it — and the toast says so.
        assert result["type"] == "notify" and result["color"] == "orange"
        deliveries = await get_model("WebhookDelivery").filter(webhook=hook.id).all()
        assert [d.event for d in deliveries] == ["webhook.test"]
        assert deliveries[0].payload["event"] == "test"


class PersonPathValidationTest(TestCase):
    """Send To and Follower name a person on the record, picked on the form. A path that
    resolves to something else (a country, a name) names nobody, so the action used to do
    nothing on every run. It is refused when the action is saved."""

    async def _rule(self):
        model = await _model_registry("Contact")
        return await get_model("AutomationRule").create(
            name="Person path", model=model.id, trigger="On Creation", active=True,
        )

    async def test_a_follower_must_be_a_user_or_a_contact(self):
        from fullfinity.engine.exceptions import ValidationError

        rule = await self._rule()
        Action = get_model("AutomationAction")
        await Action.create(automation=rule.id, kind="Add Followers", follower_field="parent")
        with self.assertRaises(ValidationError):
            await Action.create(automation=rule.id, kind="Add Followers", follower_field="country")
        with self.assertRaises(ValidationError):
            await Action.create(automation=rule.id, kind="Add Followers", follower_field="name")

    async def test_send_to_takes_a_person_or_an_address(self):
        from fullfinity.engine.exceptions import ValidationError

        rule = await self._rule()
        Action = get_model("AutomationAction")
        await Action.create(automation=rule.id, kind="Send Email", recipient_field="parent")
        await Action.create(automation=rule.id, kind="Send Email", recipient_field="email")
        with self.assertRaises(ValidationError):
            await Action.create(automation=rule.id, kind="Send Email", recipient_field="country")

    async def test_a_path_through_a_relation_is_checked_at_its_end(self):
        from fullfinity.engine.exceptions import ValidationError

        rule = await self._rule()
        Action = get_model("AutomationAction")
        await Action.create(automation=rule.id, kind="Add Followers", follower_field="parent.parent")
        with self.assertRaises(ValidationError):
            await Action.create(automation=rule.id, kind="Add Followers", follower_field="parent.country")


class AddFollowersUserTest(TestCase):
    """Followers are Contacts. A User found on the Follower field follows through their own
    contact; their id used to be linked as if it were a contact id, so whichever contact had
    that number followed the record instead (fullfinity/fullfinity#122)."""

    async def test_a_user_follows_through_their_contact(self):
        from fullfinity.engine import automation_dispatch

        user = (await get_model("User").create(name="Follower Person", email="follower.person@example.com"))[0]
        await user.fetch_related("contact")
        self.assertNotEqual(user.id, user.contact.id, "the test needs a user id that is not their contact id")
        record = (await get_model("Contact").create(name="Followed Record"))[0]

        with patch.object(automation_dispatch, "get_field_value", AsyncMock(return_value=user)):
            await automation_dispatch._add_followers({"follower_field": "anyone"}, record)

        fresh = await get_model("Contact").filter(id=record.id).bypass_cache().first()
        await fresh.fetch_related("followers")
        followers = {c.id for c in fresh.followers}
        self.assertIn(user.contact.id, followers)
        self.assertNotIn(user.id, followers - {user.contact.id}, "the user's id was linked as a contact")


class TimeConditionRunsOneJobPerRecordTest(_DispatchCase):
    """A time-condition rule's actions run as one background job per record: an action that
    sends email or calls a webhook for one record must not be undone, or repeated, because
    another record's failed."""

    async def test_each_due_record_gets_its_own_job_and_the_window_moves_on(self):
        from datetime import timedelta

        from fullfinity.engine.utils import utc_now

        model = await _model_registry("Contact")
        rule = (await get_model("AutomationRule").create(
            name="Stamp website a moment after creation", model=model.id, trigger="On Time Condition",
            date_field="created_date", delay_number=0, delay_unit="Minutes", active=True,
        ))[0]
        await get_model("AutomationAction").create(
            automation=rule.id, kind="Update Record",
            field_values={"website": "https://time-condition.example"},
        )
        await rule.update(last_run=utc_now() - timedelta(days=1))
        contacts = await get_model("Contact").create([{"name": "Due One"}, {"name": "Due Two"}])
        await _activate(self.env)

        queued = await get_model("AutomationRule").cron_process()
        self.assertGreaterEqual(queued, 2)
        self.assertEqual(await get_model("AutomationRule").cron_process(), 0,
                         "the window did not move on, so the records were queued twice")
        await self.run_jobs()
        for contact in contacts:
            fresh = await get_model("Contact").filter(id=contact.id).first()
            self.assertEqual(fresh.website, "https://time-condition.example")
        logs = await get_model("AutomationLog").filter(automation=rule.id).all()
        self.assertGreaterEqual(len([log for log in logs if log.result == "Success"]), 2)
