# SPDX-License-Identifier: Apache-2.0
"""Merging duplicate tickets — `HelpdeskTicket.merge_tickets` and its wizard.

A merge that only archives the duplicates throws their conversation away, so these pin that
everything belonging to the merged tickets lands on the one that survives, that the merged
ones are archived with a pointer, and the merges that must be refused."""

import base64
import uuid

from fullfinity.engine.base import Q, UserError, as_company, get_model
from fullfinity.engine.testing import TestCase


class TicketMergeBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.admin = await cls.ensure_admin_user()
        Team = get_model("HelpdeskTeam")
        cls.team = await Team.filter(name="Support").first()
        if not cls.team:
            cls.team = (await Team.create(name="Support"))[0]

    async def _customer(self, name="Merge Customer", email=None):
        return (
            await get_model("Contact").create(
                name=f"{name} {uuid.uuid4().hex[:6]}",
                email=email or f"{uuid.uuid4().hex[:8]}@merge.test",
                is_customer=True,
            )
        )[0]

    async def _ticket(self, **vals):
        vals.setdefault("name", "Printer offline")
        vals.setdefault("team", self.team)
        return (await get_model("HelpdeskTicket").create(**vals))[0]

    async def _reload(self, ticket):
        return await get_model("HelpdeskTicket").filter(id=ticket.id).include_archived().first()

    async def _message(self, ticket, content, message_type="Message"):
        return (
            await get_model("Message").create(
                content=content,
                message_type=message_type,
                model="HelpdeskTicket",
                document=ticket.id,
            )
        )[0]

    async def _notes_on(self, ticket):
        return await get_model("Message").filter(
            model="HelpdeskTicket", document=ticket.id, message_type="Note"
        ).all()


class TestMergeMovesEverything(TicketMergeBase):
    async def test_conversation_files_followers_activities_land_on_target(self):
        Message = get_model("Message")
        Attachment = get_model("Attachment")
        Activity = get_model("Activity")
        customer = await self._customer()
        colleague = await self._customer(name="Watcher")

        target = await self._ticket(name="Printer offline", contact=customer)
        dup = await self._ticket(
            name="Printer still offline",
            contact=customer,
            description="It shows error E42.\nSince Monday.",
        )
        reply = await self._message(dup, "<p>Any news?</p>")
        note = await self._message(dup, "<p>Called them back.</p>", message_type="Note")
        tracking = await self._message(dup, "Stage: New → In Progress", message_type="Tracking")

        attachment_id = await Attachment.create_from_file(
            file_content=base64.b64encode(b"log line").decode(),
            filename="printer.log",
            model="HelpdeskTicket",
            record=dup.id,
        )
        activity_type = await get_model("ActivityType").filter().first()
        activity = (
            await Activity.create(
                name="Check the toner",
                activity_type=activity_type,
                model="HelpdeskTicket",
                record=dup.id,
                assigned_to=self.admin,
            )
        )[0]
        await dup.update(followers=[["link", colleague.id]])
        access = await get_model("PortalAccess").generate_token(
            model="HelpdeskTicket", record_id=dup.id, contact=customer
        )

        result = await target.merge_tickets([dup])

        self.assertEqual(result["type"], "notify")
        self.assertEqual(result["color"], "green")
        self.assertIn("Merged 1 ticket into", result["message"])

        # The conversation moved; the duplicate's own change log did not.
        self.assertEqual((await Message.filter(id=reply.id).first()).document, target.id)
        self.assertEqual((await Message.filter(id=note.id).first()).document, target.id)
        self.assertEqual((await Message.filter(id=tracking.id).first()).document, dup.id)
        # Files, activities and portal links.
        self.assertEqual((await Attachment.filter(id=attachment_id).first()).record, target.id)
        self.assertEqual((await Activity.filter(id=activity.id).first()).record, target.id)
        access = await get_model("PortalAccess").filter(id=access.id).first()
        self.assertEqual(access.record_id, target.id)
        # Followers are added.
        target = await self._reload(target)
        await target.fetch_related("followers")
        self.assertIn(colleague.id, {c.id for c in target.followers})

        # The duplicate is archived, points at the target, and says so.
        dup = await self._reload(dup)
        self.assertFalse(dup.active)
        self.assertEqual(dup.merged_into_id, target.id)
        dup_notes = await self._notes_on(dup)
        self.assertTrue(any("Merged into" in (n.content or "") for n in dup_notes))

        # The target names what was merged, and carries the duplicate's description.
        target_notes = [n.content or "" for n in await self._notes_on(target)]
        self.assertTrue(any("Printer still offline" in c and "Merged 1 ticket" in c for c in target_notes))
        self.assertTrue(any("error E42.<br>Since Monday." in c for c in target_notes))

    async def test_target_adopts_blanks_tags_and_most_urgent_priority(self):
        Tag = get_model("HelpdeskTag")
        customer = await self._customer()
        tag = (await Tag.create(name=f"Hardware {uuid.uuid4().hex[:4]}"))[0]
        target = await self._ticket(priority="Low")
        dup = await self._ticket(
            contact=customer, phone="+15550100", priority="Urgent", tags=[["link", [tag.id]]]
        )

        await target.merge_tickets([dup])

        target = await self._reload(target)
        await target.fetch_related("tags")
        self.assertEqual(target.contact_id, customer.id)
        self.assertEqual(target.phone, "+15550100")
        self.assertEqual(target.priority, "Urgent")
        self.assertIn(tag.id, {t.id for t in target.tags})

    async def test_many_tickets_keep_the_note_bounded(self):
        customer = await self._customer()
        target = await self._ticket(contact=customer)
        dups = [await self._ticket(name=f"Dup {i}", contact=customer) for i in range(6)]

        result = await target.merge_tickets(dups)

        self.assertIn("Merged 6 tickets into", result["message"])
        summary = [
            n.content for n in await self._notes_on(target) if "Merged 6 tickets" in (n.content or "")
        ]
        self.assertEqual(len(summary), 1)
        self.assertIn("and 3 more", summary[0])
        for dup in dups:
            self.assertEqual((await self._reload(dup)).merged_into_id, target.id)

    async def test_earlier_merges_follow_to_the_new_target(self):
        customer = await self._customer()
        first = await self._ticket(contact=customer)
        second = await self._ticket(contact=customer)
        third = await self._ticket(contact=customer)
        await second.merge_tickets([third])
        await first.merge_tickets([await self._reload(second)])
        self.assertEqual((await self._reload(third)).merged_into_id, first.id)


class TestMergeRefusals(TicketMergeBase):
    async def test_fewer_than_two_tickets(self):
        ticket = await self._ticket()
        with self.assertRaises(UserError):
            await ticket.merge_tickets([])
        with self.assertRaises(UserError):
            await ticket.merge_tickets([ticket])

    async def test_different_customers(self):
        a = await self._ticket(contact=await self._customer(name="Alpha"))
        b = await self._ticket(contact=await self._customer(name="Beta"))
        with self.assertRaises(UserError):
            await a.merge_tickets([b])
        self.assertTrue((await self._reload(b)).active)

    async def test_different_email_addresses(self):
        a = await self._ticket(email="one@merge.test")
        b = await self._ticket(email="two@merge.test")
        with self.assertRaises(UserError):
            await a.merge_tickets([b])

    async def test_same_address_without_a_contact_is_the_same_customer(self):
        customer = await self._customer(email="same@merge.test")
        a = await self._ticket(contact=customer)
        b = await self._ticket(email="SAME@merge.test")
        await a.merge_tickets([b])
        self.assertEqual((await self._reload(b)).merged_into_id, a.id)

    async def test_same_contact_written_from_another_address_is_the_same_customer(self):
        customer = await self._customer(email="office@merge.test")
        a = await self._ticket(contact=customer, email="desk@merge.test")
        b = await self._ticket(contact=customer)
        await a.merge_tickets([b])
        self.assertEqual((await self._reload(b)).merged_into_id, a.id)

    async def test_already_merged_ticket(self):
        customer = await self._customer()
        a = await self._ticket(contact=customer)
        b = await self._ticket(contact=customer)
        c = await self._ticket(contact=customer)
        await a.merge_tickets([b])
        with self.assertRaises(UserError):
            await c.merge_tickets([await self._reload(b)])

    async def test_different_companies(self):
        Company = get_model("Company")
        other = (await Company.create(name=f"Merge Co {uuid.uuid4().hex[:6]}"))[0]
        a = await self._ticket()
        with as_company(other.id):
            team = (await get_model("HelpdeskTeam").create(name="Other Support", company=other.id))[0]
            b = (
                await get_model("HelpdeskTicket").create(
                    name="Elsewhere", team=team, company=other.id
                )
            )[0]
        with self.assertRaises(UserError):
            await a.merge_tickets([b])


class TestMergeAccess(TicketMergeBase):
    async def test_an_agent_on_the_team_can_merge(self):
        agent = await self.role_user("helpdesk_user_group")
        team = (
            await get_model("HelpdeskTeam").create(
                name=f"Agents {uuid.uuid4().hex[:4]}", members=[["link", agent.id]]
            )
        )[0]
        customer = await self._customer()
        target = await self._ticket(team=team, contact=customer)
        dup = await self._ticket(team=team, contact=customer)
        # A colleague's message: the agent cannot edit it, but merging still moves it.
        message = await self._message(dup, "<p>Logged by the admin.</p>")

        async with self.act_as_role("helpdesk_user_group"):
            target = await get_model("HelpdeskTicket").filter(id=target.id).get()
            await target.merge_tickets([dup])

        message = await get_model("Message").filter(id=message.id).first()
        self.assertEqual(message.document, target.id)
        self.assertEqual((await self._reload(dup)).merged_into_id, target.id)


class TestMergeWizard(TicketMergeBase):
    async def test_wizard_defaults_to_the_oldest_and_merges(self):
        Wizard = get_model("HelpdeskTicketMergeWizard")
        customer = await self._customer()
        oldest = await self._ticket(name="First report", contact=customer)
        newer = await self._ticket(name="Second report", contact=customer)

        action = await get_model("HelpdeskTicket").action_merge([newer, oldest])
        self.assertEqual(action["type"], "wizard")
        self.assertEqual(action["model"], "HelpdeskTicketMergeWizard")

        defaults = await Wizard._default_get(action["ctx"])
        self.assertEqual(defaults["target"].id, oldest.id)
        self.assertEqual([t.id for t in defaults["tickets"]], [oldest.id, newer.id])

        wizard = await Wizard.new(
            {"tickets": [{"id": oldest.id}, {"id": newer.id}], "target": {"id": oldest.id}},
            ctx=action["ctx"],
        )
        result = await wizard.action_merge()
        self.assertEqual(result["type"], "notify")
        self.assertTrue(result["close"])
        self.assertEqual((await self._reload(newer)).merged_into_id, oldest.id)
        self.assertTrue((await self._reload(oldest)).active)

    async def test_wizard_opens_with_the_screen_payload(self):
        """The defaults go through the same serializer the screen reads — a unit test of
        `_default_get` alone did not catch that its recordset could not be serialized."""
        from fullfinity.engine.action_builder import transient_initial_values

        customer = await self._customer()
        oldest = await self._ticket(name="Payload one", contact=customer)
        newer = await self._ticket(name="Payload two", contact=customer)
        action = await get_model("HelpdeskTicket").action_merge([oldest, newer])
        values = await transient_initial_values(get_model("HelpdeskTicketMergeWizard"), action["ctx"])
        self.assertEqual([row["id"] for row in values["tickets"]], [oldest.id, newer.id])
        self.assertEqual(values["target"]["id"], oldest.id)

    async def test_removing_the_target_falls_back_to_the_oldest_left(self):
        Wizard = get_model("HelpdeskTicketMergeWizard")
        customer = await self._customer()
        first = await self._ticket(name="One", contact=customer)
        second = await self._ticket(name="Two", contact=customer)
        third = await self._ticket(name="Three", contact=customer)
        wizard = await Wizard.new(
            {"tickets": [{"id": second.id}, {"id": third.id}], "target": {"id": first.id}}
        )
        await wizard.on_tickets_change()
        self.assertEqual(wizard.target.id, second.id)
