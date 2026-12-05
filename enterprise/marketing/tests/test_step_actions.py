# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Three parts of an automation that used to do nothing, now pinned end to end.

- **Create Activity**: the canvas could not set its activity type or assignee, and a step
  without them was skipped in silence on every participant.
- **Server Action**: the step logged "skipped" and did nothing, always.
- **On Reply**: the trigger was hard-wired to False, so its branch never ran.
"""

import uuid
from datetime import date, timedelta
from email.message import EmailMessage
from unittest.mock import patch

from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import AccessError, UserError, ValidationError
from fullfinity.engine.testing import TestCase


def _email_contains(marker):
    return {
        "type": "group",
        "match": "ALL",
        "conditions": [{"type": "condition", "field": "email", "operator": "contains", "value": marker}],
    }


class _Base(TestCase):
    async def _automation(self, marker, n=1):
        Contact = get_model("Contact")
        contacts = [
            (await Contact.create(name=f"{marker}{i}", email=f"{marker}{i}@stepact.io"))[0] for i in range(n)
        ]
        cm = await get_model("ModelRegistry").filter(model="Contact").first()
        auto = (await get_model("Automation").create(
            name=f"Auto {marker}", target_model=cm.id, unique_field="email",
            enrol_mode="Scheduled Scan", audience_filter=_email_contains(marker),
        ))[0]
        return auto, contacts

    async def _step(self, auto, **vals):
        vals.setdefault("interval_number", 0)
        return (await get_model("AutomationStep").create(automation=auto.id, **vals))[0]


class TestCreateActivityStep(_Base):

    async def test_the_step_schedules_the_configured_activity(self):
        auto, (contact,) = await self._automation(f"act{uuid.uuid4().hex[:6]}")
        activity_type = await get_model("ActivityType").filter().first()
        user = await get_model("User").filter(id=2).first() or await get_model("User").filter().first()
        await self._step(
            auto, name="Call them", step_type="Create Activity", trigger_type="Beginning",
            activity_type=activity_type.id, assigned_to=user.id,
            activity_summary="Welcome call", activity_deadline_days=3,
        )
        await auto.action_start()
        await get_model("Automation").cron_process()
        await self.run_jobs()

        activity = await get_model("Activity").filter(model="Contact", record=contact.id).first()
        self.assertIsNotNone(activity, "the participant's record gets the activity")
        self.assertEqual(activity.name, "Welcome call")
        self.assertEqual(activity.activity_type_id, activity_type.id)
        self.assertEqual(activity.assigned_to_id, user.id)
        self.assertEqual(activity.deadline, date.today() + timedelta(days=3))

    async def test_an_incomplete_step_refuses_to_run(self):
        auto, _ = await self._automation(f"actx{uuid.uuid4().hex[:6]}")
        await self._step(auto, name="Half set up", step_type="Create Activity", trigger_type="Beginning")
        with self.assertRaises(UserError):
            await auto.action_start()

    async def test_a_set_field_step_with_no_field_refuses_to_run(self):
        auto, _ = await self._automation(f"setx{uuid.uuid4().hex[:6]}")
        await self._step(auto, name="Set nothing", step_type="Set Field", trigger_type="Beginning")
        with self.assertRaises(UserError):
            await auto.action_start()

    async def test_a_set_field_step_naming_no_field_of_the_model_is_refused(self):
        # It used to be saved, and then did nothing on every participant.
        auto, _ = await self._automation(f"setf{uuid.uuid4().hex[:6]}")
        with self.assertRaises(UserError):
            await self._step(
                auto, name="Typo", step_type="Set Field", trigger_type="Beginning",
                field_to_set="phon", field_value="1",
            )

    async def test_the_canvas_reads_and_saves_type_and_assignee(self):
        auto, _ = await self._automation(f"actc{uuid.uuid4().hex[:6]}")
        activity_type = await get_model("ActivityType").filter().first()
        user = await get_model("User").filter().first()
        Automation = get_model("Automation")

        data = await Automation.save_flow(automation_id=auto.id, nodes=[{
            "id": "tmp_1", "parent_id": None, "name": "Task", "step_type": "Create Activity",
            "trigger_type": "Beginning", "activity_type": activity_type.id, "assigned_to": user.id,
            "activity_summary": "Check in", "activity_deadline_days": 2,
        }])
        node = data["nodes"][0]
        self.assertEqual(node["activity_type"], activity_type.id)
        self.assertEqual(node["assigned_to"], user.id)
        self.assertEqual(node["activity_summary"], "Check in")
        self.assertEqual(node["activity_deadline_days"], 2)
        self.assertIn(activity_type.id, [o["id"] for o in data["options"]["activity_types"]])
        self.assertTrue(data["options"]["users"], "the canvas offers people to assign it to")


async def _ping(self):
    """Test-only method a Server Action step can run."""
    await self.update(phone="+15550009999")


class TestServerActionStep(_Base):

    async def test_the_step_runs_the_method_on_each_participant(self):
        Contact = get_model("Contact")
        with patch.object(Contact, "mkt_test_ping", _ping, create=True):
            auto, contacts = await self._automation(f"srv{uuid.uuid4().hex[:6]}", n=2)
            await self._step(
                auto, name="Ping", step_type="Server Action", trigger_type="Beginning",
                server_action="mkt_test_ping",
            )
            data = await get_model("Automation").flow_data(automation_id=auto.id)
            self.assertIn("mkt_test_ping", [m["value"] for m in data["options"]["methods"]])

            await auto.action_start()
            await get_model("Automation").cron_process()
            await self.run_jobs()
        for contact in contacts:
            contact = await Contact.filter(id=contact.id).first()
            self.assertEqual(contact.phone, "+15550009999")

    async def test_a_method_the_model_does_not_offer_is_refused(self):
        auto, _ = await self._automation(f"srvx{uuid.uuid4().hex[:6]}")
        with self.assertRaises(ValidationError):
            await self._step(
                auto, name="Bad", step_type="Server Action", trigger_type="Beginning",
                server_action="delete",
            )

    async def test_a_step_without_a_method_refuses_to_run(self):
        auto, _ = await self._automation(f"srvn{uuid.uuid4().hex[:6]}")
        await self._step(auto, name="Empty", step_type="Server Action", trigger_type="Beginning")
        with self.assertRaises(UserError):
            await auto.action_start()

    async def test_only_an_administrator_chooses_the_method(self):
        Contact = get_model("Contact")
        with patch.object(Contact, "mkt_test_ping", _ping, create=True):
            auto, _ = await self._automation(f"srva{uuid.uuid4().hex[:6]}")
            step = await self._step(auto, name="Ping", step_type="Server Action", trigger_type="Beginning")
            async with self.act_as_role("marketing_user_group"):
                with self.assertRaises(AccessError):
                    await step.update(server_action="mkt_test_ping")


class TestOnReplyTrigger(_Base):

    async def test_a_reply_to_the_email_takes_the_on_reply_branch(self):
        Automation = get_model("Automation")
        CampaignRecipient = get_model("CampaignRecipient")
        marker = f"rep{uuid.uuid4().hex[:6]}"
        auto, contacts = await self._automation(marker, n=2)
        intro = (await get_model("Campaign").create(
            name="Intro", channel="Email", from_email="news@acme.com", is_automation=True,
            body_arch=[{"template_identifier": "email_block_text", "settings_data": {"body": "Hi"}}],
        ))[0]
        root = await self._step(auto, name="Intro", step_type="Email", trigger_type="Beginning", campaign=intro.id)
        await self._step(
            auto, name="Mark repliers", step_type="Set Field", trigger_type="On Reply",
            parent=root.id, field_to_set="phone", field_value="+15550001111",
        )
        await auto.action_start()
        await Automation.cron_process()   # enrol + send Intro + schedule On Reply
        await self.run_jobs()

        replier = contacts[0]
        recipient = await CampaignRecipient.filter(campaign=intro.id, contact=replier.id).first()
        await recipient.fetch_related("message")

        # The reply arrives through the incoming mail server, threaded on In-Reply-To.
        reply = EmailMessage()
        reply["From"] = f"{replier.name} <{replier.email}>"
        reply["To"] = "news@acme.com"
        reply["Subject"] = "Re: Intro"
        reply["Message-ID"] = f"<{uuid.uuid4().hex}@mail.example.com>"
        reply["In-Reply-To"] = f"<{recipient.message.tracking_identifier}>"
        reply.set_content("Tell me more.")
        server = await get_model("IncomingMailServer").new({"name": "Inbox", "server": "imap.example.com"})
        self.assertTrue(await server._process_inbound_email(reply), "a reply to a campaign email is taken in")

        await Automation.cron_process()   # the On Reply step: replier only
        await self.run_jobs()
        Contact = get_model("Contact")
        self.assertEqual((await Contact.filter(id=replier.id).first()).phone, "+15550001111")
        self.assertNotEqual((await Contact.filter(id=contacts[1].id).first()).phone, "+15550001111")
