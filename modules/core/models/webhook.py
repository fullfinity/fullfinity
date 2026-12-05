# SPDX-License-Identifier: Apache-2.0
"""Outbound webhooks.

A ``Webhook`` is a reusable delivery target (URL + signing secret). A "Send Webhook"
automation action enqueues a ``WebhookDelivery`` row inside an after-commit hook (so it
never fires on a rolled-back transaction), and a cron flushes the queue with retries —
the same reliable-delivery shape as the outbound email queue (core/models/email_message.py).

Inbound webhooks (external systems calling us) are handled by an "On Webhook" AutomationRule
and the public route in core/routes/webhook_in.py — they don't use these models.
"""

import hashlib
import hmac
import json
import logging
import time

from fullfinity.engine.base import *

from .automation import RECORD_TRIGGERS
from ._outbound_delivery import failure_vals, queue_delivery, queue_missing

logger = logging.getLogger(__name__)


class Webhook(Model):
    _verbose_name = "Webhook"

    name = Char(max_length=255, required=True, description="Name")
    active = Boolean(default=True, description="Active")
    company = ManyToOne("Company", related_name="webhooks", on_delete="CASCADE", description="Company")
    url = Char(
        max_length=1024,
        required=True,
        description="Target URL",
        hint="Each delivery is a POST with a JSON body. The X-Fullfinity-Event header names the event.",
    )
    # Signing key: every delivery carries an HMAC-SHA256 signature header the receiver
    # verifies. write_only so it never serializes to the client.
    secret = Char(
        max_length=128,
        write_only=True,
        description="Signing Secret",
        hint=(
            "Each delivery carries an X-Fullfinity-Signature header, t=<timestamp>,v1=<signature>. "
            "The signature is the HMAC-SHA256, with this secret, of the timestamp, a dot and the body. "
            "Compute it on your side and compare to check the delivery came from here."
        ),
    )
    description = Text(description="Description")
    # The delivery queue is written by the dispatcher — a read-only log on the form.
    deliveries = OneToMany("WebhookDelivery", related_name="webhook", readonly=True)
    # What fires a webhook is an automation with a Send Webhook step pointing at it — one
    # firing mechanism for every model, condition and field change, rather than a second event
    # list here. These two make that visible from the webhook itself.
    triggers = ManyToMany(
        "AutomationRule",
        related_name="+",
        calculate="_compute_triggers",
        store=False,
        readonly=True,
        description="Triggers",
    )
    has_active_trigger = Boolean(calculate="_compute_triggers", store=False, description="Has an Active Trigger")

    @Model.calculate()
    async def _compute_triggers(self):
        # One query for the whole page: every Send Webhook step aimed at these webhooks, then
        # their automations (switched-off ones included — a trigger that is off is exactly
        # what the form needs to show).
        ids = [record.id for record in self if record.id]
        steps = []
        if ids:
            steps = (
                await get_model("AutomationAction")
                .filter(Q(webhook__in=ids) & Q(kind="Send Webhook"))
                .with_fields("id", "webhook", "automation")
                .all()
            )
        rule_ids = {step.automation_id for step in steps if step.automation_id}
        rules = {}
        if rule_ids:
            found = (
                await get_model("AutomationRule")
                .filter(id__in=list(rule_ids))
                .include_archived()
                .order_by("name ASC")
                .all()
            )
            rules = {rule.id: rule for rule in found}
        rule_ids_by_hook = {}
        for step in steps:
            if step.automation_id in rules:
                rule_ids_by_hook.setdefault(step.webhook_id, set()).add(step.automation_id)
        for record in self:
            mine = [rule for rule_id, rule in rules.items() if rule_id in rule_ids_by_hook.get(record.id, set())]
            record.triggers = mine
            record.has_active_trigger = any(rule.active for rule in mine)

    async def action_add_trigger(self):
        """Ask which records and which event should send this webhook, and set up the
        automation that does it."""
        return {
            "type": "wizard",
            "model": "WebhookTriggerWizard",
            "title": t("Add Trigger"),
            "ctx": {"default_webhook": self.id},
        }

    async def action_send_test(self):
        """Send a sample delivery now, so the address and the signature can be checked
        without waiting for a real event. It is logged under Deliveries like any other."""
        delivery = await get_model("WebhookDelivery").enqueue(
            url=self.url,
            secret=self.secret or "",
            payload={
                "event": "test",
                "webhook": self.name,
                "message": "A test delivery. It does not describe a real record.",
                "sent_at": utc_now().isoformat(),
            },
            event="webhook.test",
            webhook=self,
        )
        delivery = delivery[0]
        # A test is a one-off: if it fails, the person pressing the button sees why now, and
        # the queue does not keep retrying it on their behalf.
        await delivery.update(max_retries=1)
        await delivery.deliver_now()
        if delivery.send_state == "Sent" and delivery.response_code == 0:
            return {
                "type": "notify",
                "title": t("Test not sent"),
                "message": t("This is not the live database, so nothing is sent to outside addresses."),
                "color": "orange",
            }
        if delivery.send_state == "Sent":
            return {
                "type": "notify",
                "title": t("Test delivered"),
                "message": t("The address answered with HTTP {code}.", code=delivery.response_code),
                "color": "green",
            }
        return {
            "type": "notify",
            "title": t("Test failed"),
            "message": t("The delivery failed: {error}", error=delivery.error),
            "color": "red",
        }


class WebhookTriggerWizard(Model):
    """Add Trigger on a webhook: which records, which event, and an optional condition.

    It creates an ordinary automation with one Send Webhook step aimed at the webhook, so
    everything an automation can do afterwards (watched fields, delays, more steps, branches)
    is still edited on the automation itself."""

    _verbose_name = "Add Trigger"
    _transient = True

    webhook = ManyToOne("Webhook", related_name="+", on_delete="CASCADE", required=True, description="Webhook")
    model = ManyToOne(
        "ModelRegistry",
        related_name="+",
        on_delete="CASCADE",
        required=True,
        description="Records",
        hint="The kind of record whose event sends the webhook.",
        filter="Q(is_through_table=False) & Q(is_transient=False)",
    )
    trigger = Selection(
        choices=RECORD_TRIGGERS,
        default="On Creation",
        required=True,
        description="Event",
    )
    date_field = Char(
        max_length=255,
        description="Date Field",
        hint="The webhook is sent when the date in this field is reached.",
    )
    condition = JSON(
        description="Only If",
        hint="Leave empty to send it for every record.",
    )

    @Model.ui_effect("model")
    async def on_model_change(self):
        # Both name fields of the old model.
        self.date_field = None
        self.condition = None

    async def action_create(self):
        """Create the automation and its Send Webhook step, then go back to the webhook."""
        for record in self:
            if record.trigger == "On Time Condition" and not record.date_field:
                raise ValidationError(t("Choose the date field whose date sends the webhook."))
            await record.fetch_related("webhook", "model")
            await get_model("AutomationRule").create(
                # Stored data, written once and then the user's to rename — not looked up.
                name=f"{record.webhook.name}: {record.model.label} {record.trigger}",
                model=record.model.id,
                trigger=record.trigger,
                date_field=record.date_field if record.trigger == "On Time Condition" else None,
                condition=record.condition or None,
                # The automation belongs where its webhook does: a company's webhook is fired
                # by that company's records, a shared one by everyone's.
                company=record.webhook.company_id,
                active=True,
                actions=[["create", {"kind": "Send Webhook", "webhook": record.webhook.id}]],
            )
        return {"type": "close", "reload": True}


class WebhookDelivery(Model):
    _verbose_name = "Webhook Delivery"
    _name_field = "event"

    webhook = ManyToOne("Webhook", related_name="deliveries", on_delete="CASCADE", description="Webhook")
    # URL + secret are snapshotted at enqueue so a later edit to the Webhook (or an inline
    # target) doesn't retarget an in-flight delivery.
    url = Char(max_length=1024, description="Target URL")
    secret = Char(max_length=128, write_only=True, description="Signing Secret")
    event = Char(max_length=255, description="Event")
    payload = JSON(description="Payload")
    send_state = Selection(
        choices=["Queued", "Sending", "Sent", "Failed"],
        default="Queued",
        max_length=20,
        description="State",
    )
    retry_count = Integer(default=0, description="Retries")
    max_retries = Integer(default=3, description="Max Retries")
    next_retry_at = Datetime(description="Next Retry")
    response_code = Integer(nullable=True, description="Response Code")
    error = Text(description="Error")
    sent_at = Datetime(description="Sent At")

    async def enqueue(cls, url, secret, payload, event=None, webhook=None):
        """Create a Queued delivery row, in the caller's transaction: the row — and the job that
        sends it — exist exactly when the triggering transaction commits.

        A delivery carries no company of its own: it is reached through its webhook. (This
        used to pass one, to a field the model never had, so every Send Webhook step raised.)"""
        return await cls.create(
            url=url,
            secret=secret or "",
            payload=payload or {},
            event=event or "",
            webhook=webhook.id if isinstance(webhook, Model) else webhook,
            send_state="Queued",
        )

    async def deliver_now(self):
        """POST the payload with an HMAC signature header. State machine + retry live here."""
        import httpx
        from fullfinity.engine.environment import is_live

        if self.send_state == "Sent":
            return self
        # Only the live database: a copy of the database, or a non-production process, never POSTs to a real endpoint.
        if not await is_live():
            await self.update(send_state="Sent", sent_at=utc_now(), response_code=0, error=None)
            return self
        await self.update(send_state="Sending")
        body = json.dumps(self.payload or {}, default=str).encode()
        headers = {"Content-Type": "application/json"}
        if self.event:
            headers["X-Fullfinity-Event"] = self.event
        if self.secret:
            ts = str(int(time.time()))
            signed = f"{ts}.".encode() + body
            sig = hmac.new(self.secret.encode(), signed, hashlib.sha256).hexdigest()
            headers["X-Fullfinity-Signature"] = f"t={ts},v1={sig}"
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.post(self.url, content=body, headers=headers)
            if response.status_code >= 400:
                await self._mark_failed(f"HTTP {response.status_code}", code=response.status_code)
            else:
                await self.update(
                    send_state="Sent",
                    sent_at=utc_now(),
                    response_code=response.status_code,
                    error=None,
                    next_retry_at=None,
                )
        except Exception as e:
            await self._mark_failed(str(e))
        return self

    async def _mark_failed(self, error, code=None):
        vals = failure_vals(self.retry_count, self.max_retries)
        await self.update(send_state="Failed", error=str(error), response_code=code, **vals)

    async def action_retry(self):
        """Manually re-queue a failed delivery; it is sent again within seconds.

        A retry is a deliberate act after fixing whatever made it fail — often the webhook's
        own URL or secret — so it re-reads them from the webhook. (The enqueue-time snapshot
        exists so an EDIT does not retarget deliveries in flight; a retry is not an edit.)"""
        if self.send_state not in ["Queued", "Failed"]:
            return
        vals = {"retry_count": 0, "next_retry_at": None, "send_state": "Queued", "error": None}
        if self.webhook_id:
            await self.fetch_related("webhook")
            vals["url"] = self.webhook.url
            vals["secret"] = self.webhook.secret or ""
        await self.update(**vals)

    async def create(cls, records):
        result = await super().create(records)
        for delivery in result:
            if delivery.send_state == "Queued":
                await queue_delivery(delivery)
        return result

    async def update(cls, records, **vals):
        """A delivery that becomes Queued again (Retry) queues its send."""
        newly = [r for r in records if r.send_state != "Queued"] if vals.get("send_state") == "Queued" else []
        result = await super().update(records, **vals)
        for delivery in newly:
            await queue_delivery(delivery)
        return result

    async def deliver_queued(self):
        """Deliver this webhook if it is due — its own background job. Safe to run twice: a
        delivery that was sent, or is not due yet, is left alone."""
        due = self.send_state == "Queued" or (
            self.send_state == "Failed" and self.next_retry_at is not None and self.next_retry_at <= utc_now())
        if not due:
            return
        await self.deliver_now()
        if self.send_state == "Failed" and self.next_retry_at:
            await queue_delivery(self, at=self.next_retry_at)

    async def cron_flush(cls):
        """The safety net behind the per-delivery jobs: queue a send for any due delivery that has
        none waiting. Registered as a CronJob in core/data/automation_cron.yaml."""
        now = utc_now()
        return await queue_missing("WebhookDelivery", (
            Q(send_state="Queued")
            | (Q(send_state="Failed") & Q(next_retry_at__neq=None) & Q(next_retry_at__lte=now))
        ))
