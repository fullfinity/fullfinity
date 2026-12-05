# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""An automation's Enrolment mode and Dedup Field are honoured — both used to be stored and
read by nothing.

Every mode enrolled every matching record on every pass (a "Manual" automation sent its
welcome email to the whole audience the moment it ran), and two records sharing the Dedup
Field value (two leads with one email) were each enrolled and each mailed. The Marketing
settings' default enrolment mode was read by nothing either.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import UserError, ValidationError
from fullfinity.engine.testing import TestCase


def _email_contains(marker):
    return {
        "type": "group",
        "match": "ALL",
        "conditions": [{"type": "condition", "field": "email", "operator": "contains", "value": marker}],
    }


class TestEnrolmentModes(TestCase):
    async def _automation(self, marker, **vals):
        cm = await get_model("ModelRegistry").filter(model="Contact").first()
        auto = (await get_model("Automation").create(
            name=f"{marker} auto", target_model=cm.id, audience_filter=_email_contains(marker), **vals,
        ))[0]
        await get_model("AutomationStep").create(
            automation=auto.id, name="Tag", step_type="Add to List", trigger_type="Beginning",
            interval_number=0,
        )
        return auto

    async def _contact(self, name, email):
        return (await get_model("Contact").create(name=name, email=email))[0]

    async def _enrolled(self, auto):
        return {p.res_id for p in await get_model("AutomationParticipant").filter(automation=auto.id).all()}

    async def test_manual_enrols_only_on_enrol_now(self):
        Automation = get_model("Automation")
        c = await self._contact("Manual One", "one@manualmode.marktest.io")
        auto = await self._automation("manualmode", enrol_mode="Manual")
        await auto.action_start()
        await Automation.cron_process()
        await self.run_jobs()
        self.assertEqual(await self._enrolled(auto), set(), "a Manual automation enrolled on its own")
        result = await auto.action_enrol_now()
        self.assertEqual(result["type"], "notify")
        self.assertEqual(await self._enrolled(auto), {c.id})

    async def test_on_creation_enrols_only_records_created_after_it_ran(self):
        Automation = get_model("Automation")
        old = await self._contact("Old", "old@creationmode.marktest.io")
        auto = await self._automation("creationmode", enrol_mode="On Creation")
        await auto.action_start()
        auto = await Automation.filter(id=auto.id).first()
        self.assertIsNotNone(auto.started_at)
        new = await self._contact("New", "new@creationmode.marktest.io")
        await Automation.cron_process()
        await self.run_jobs()
        self.assertEqual(await self._enrolled(auto), {new.id})
        self.assertNotIn(old.id, await self._enrolled(auto))

    async def test_scheduled_scan_enrols_existing_records(self):
        Automation = get_model("Automation")
        old = await self._contact("Existing", "existing@scanmode.marktest.io")
        auto = await self._automation("scanmode", enrol_mode="Scheduled Scan")
        await auto.action_start()
        await Automation.cron_process()
        await self.run_jobs()
        self.assertEqual(await self._enrolled(auto), {old.id})

    async def test_dedup_field_enrols_one_record_per_value(self):
        Automation = get_model("Automation")
        a = await self._contact("Twin A", "twin@dedupmode.marktest.io")
        b = await self._contact("Twin B", "TWIN@dedupmode.marktest.io")
        auto = await self._automation("dedupmode", unique_field="email")
        await auto.action_start()
        await Automation.cron_process()
        await self.run_jobs()
        enrolled = await self._enrolled(auto)
        self.assertEqual(len(enrolled), 1, "two records with one email were both enrolled")
        self.assertTrue(enrolled <= {a.id, b.id})

    async def test_a_dedup_field_the_model_does_not_have_is_refused_at_save(self):
        with self.assertRaises(ValidationError):
            await self._automation("badfield", unique_field="no_such_field")

    async def test_a_dedup_field_that_is_not_text_is_refused_at_save(self):
        # An id or a date identifies nobody, so it cannot tell two people apart.
        with self.assertRaises(ValidationError):
            await self._automation("datefield", unique_field="created_date")

    async def test_changing_the_target_model_refuses_a_dedup_field_it_lacks(self):
        auto = await self._automation("retarget", unique_field="email")
        leads = await get_model("ModelRegistry").filter(model="CrmLead").first()
        # Leads keep their address in email_from: `email` would fail every enrolment pass.
        with self.assertRaises(ValidationError):
            await auto.update(target_model=leads.id)

    async def test_the_dedup_field_follows_the_target_model(self):
        Automation = get_model("Automation")
        ModelRegistry = get_model("ModelRegistry")
        contacts = await ModelRegistry.filter(model="Contact").first()
        leads = await ModelRegistry.filter(model="CrmLead").first()
        auto = await Automation.new({"name": "Follows", "target_model": contacts.id})
        await auto.on_target_model_change()
        self.assertEqual(auto.unique_field, "email")
        # Leads have no field named `email`, so the user picks one rather than inheriting a
        # name that means nothing there.
        auto = await Automation.new({"name": "Follows", "target_model": leads.id, "unique_field": "email"})
        await auto.on_target_model_change()
        self.assertFalse(auto.unique_field)

    async def test_an_automation_always_names_its_target_model(self):
        # A blank target used to mean Leads without saying so. Leads is the visible starting
        # choice now (the form shows it), and the field is required.
        auto = (await get_model("Automation").create(name="No target"))[0]
        await auto.fetch_related("target_model")
        self.assertEqual(auto.target_model.model, "CrmLead")
        self.assertTrue(get_model("Automation").get_fields()["target_model"].required)

    async def test_new_automations_take_the_default_enrolment_mode(self):
        config = await get_model("Configuration").new({"marketing_default_enrol_mode": "Manual"})
        await config.action_save()
        cm = await get_model("ModelRegistry").filter(model="Contact").first()
        auto = (await get_model("Automation").create(name="Defaults", target_model=cm.id))[0]
        self.assertEqual(auto.enrol_mode, "Manual")


class TestAutomationCampaignIsNotABlast(TestCase):
    async def test_an_automation_campaign_cannot_be_sent_or_scheduled_from_its_form(self):
        from fullfinity.engine.utils import utc_now
        camp = (await get_model("Campaign").create(
            name="Auto step", channel="Email", is_automation=True, scheduled_at=utc_now(),
        ))[0]
        with self.assertRaises(UserError):
            await camp.action_send_now()
        with self.assertRaises(UserError):
            await camp.action_schedule()
