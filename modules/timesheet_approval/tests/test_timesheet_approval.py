# SPDX-License-Identifier: Apache-2.0
from datetime import date

from fullfinity.engine.base import get_model, AccessError, UserError
from fullfinity.engine.testing import TestCase


class ApprovalTestBase(TestCase):
    async def _entry(self, hours=4.0, **vals):
        """A timesheet owned by the timesheet_user role, unless the caller names an owner.

        Ownership is not incidental here: `timesheet_own_rule` scopes a user to their own
        rows, so an entry created by the ambient test admin is somebody else's as far as
        `act_as_role("timesheet_user_group")` is concerned. The freeze tests below would then
        be denied by the record rule before the freeze they exist to check could refuse
        anything — a pass or fail that says nothing about approval.
        """
        vals.setdefault("user", await self.role_user("timesheet_user_group"))
        return await get_model("Timesheet").create(
            date=date(2026, 3, 2), hours=hours, description="Work", **vals
        )


class TestApprovalWorkflow(ApprovalTestBase):
    async def test_new_time_starts_draft(self):
        entry = await self._entry()
        self.assertEqual(entry.approval_state, "Draft")

    async def test_submit_moves_to_submitted(self):
        Timesheet = get_model("Timesheet")
        entry = await self._entry()
        await Timesheet.action_submit([entry])
        refreshed = await Timesheet.filter(id=entry.id).first()
        self.assertEqual(refreshed.approval_state, "Submitted")
        self.assertIsNotNone(refreshed.submitted_at)

    async def test_approve_records_who_and_when(self):
        # Approve as a real manager — that's the path where an approver exists to record.
        Timesheet = get_model("Timesheet")
        entry = await self._entry()
        await Timesheet.action_submit([entry])
        submitted = await Timesheet.filter(id=entry.id).first()
        async with self.act_as_role("timesheet_manager_group"):
            await Timesheet.action_approve([submitted])
        refreshed = await Timesheet.filter(id=entry.id).first()
        self.assertEqual(refreshed.approval_state, "Approved")
        self.assertIsNotNone(refreshed.approved_by_id)
        self.assertIsNotNone(refreshed.approved_at)

    async def test_cannot_submit_twice(self):
        Timesheet = get_model("Timesheet")
        entry = await self._entry()
        await Timesheet.action_submit([entry])
        with self.assertRaises(UserError):
            await Timesheet.action_submit([await Timesheet.filter(id=entry.id).first()])

    async def test_cannot_approve_unsubmitted_time(self):
        Timesheet = get_model("Timesheet")
        entry = await self._entry()
        with self.assertRaises(UserError):
            await Timesheet.action_approve([entry])

    async def test_send_back_then_resubmit(self):
        Timesheet = get_model("Timesheet")
        entry = await self._entry()
        await Timesheet.action_submit([entry])
        await Timesheet.action_reject([await Timesheet.filter(id=entry.id).first()])
        sent_back = await Timesheet.filter(id=entry.id).first()
        self.assertEqual(sent_back.approval_state, "Rejected")
        # Rejected time is editable again and can go back for approval.
        await Timesheet.update([sent_back], hours=6.0)
        await Timesheet.action_submit([await Timesheet.filter(id=entry.id).first()])
        self.assertEqual((await Timesheet.filter(id=entry.id).first()).approval_state, "Submitted")

    async def test_reopen_returns_approved_time_to_draft(self):
        Timesheet = get_model("Timesheet")
        entry = await self._entry()
        await Timesheet.action_submit([entry])
        await Timesheet.action_approve([await Timesheet.filter(id=entry.id).first()])
        await Timesheet.action_reopen([await Timesheet.filter(id=entry.id).first()])
        reopened = await Timesheet.filter(id=entry.id).first()
        self.assertEqual(reopened.approval_state, "Draft")
        self.assertIsNone(reopened.approved_by_id)


class TestApprovalFreeze(ApprovalTestBase):
    """Submitted and approved time is frozen — editing it would invalidate the sign-off."""

    async def test_submitted_time_is_frozen(self):
        Timesheet = get_model("Timesheet")
        entry = await self._entry()
        await Timesheet.action_submit([entry])
        frozen = await Timesheet.filter(id=entry.id).first()
        async with self.act_as_role("timesheet_user_group"):
            with self.assertRaises(UserError):
                await Timesheet.update([frozen], hours=99.0)

    async def test_approved_time_is_frozen(self):
        Timesheet = get_model("Timesheet")
        entry = await self._entry()
        await Timesheet.action_submit([entry])
        await Timesheet.action_approve([await Timesheet.filter(id=entry.id).first()])
        frozen = await Timesheet.filter(id=entry.id).first()
        async with self.act_as_role("timesheet_user_group"):
            with self.assertRaises(UserError):
                await Timesheet.update([frozen], hours=99.0)

    async def test_draft_time_stays_editable(self):
        Timesheet = get_model("Timesheet")
        entry = await self._entry()
        async with self.act_as_role("timesheet_user_group"):
            await Timesheet.update([entry], hours=7.5)
        self.assertAlmostEqual((await Timesheet.filter(id=entry.id).first()).hours, 7.5, places=2)


class TestApprovalPermissions(ApprovalTestBase):
    """A view's `groups:` gate only hides a button — the method itself must refuse."""

    async def test_plain_user_cannot_approve(self):
        Timesheet = get_model("Timesheet")
        entry = await self._entry()
        await Timesheet.action_submit([entry])
        submitted = await Timesheet.filter(id=entry.id).first()
        async with self.act_as_role("timesheet_user_group"):
            with self.assertRaises(AccessError):
                await Timesheet.action_approve([submitted])

    async def test_plain_user_cannot_send_back(self):
        Timesheet = get_model("Timesheet")
        entry = await self._entry()
        await Timesheet.action_submit([entry])
        submitted = await Timesheet.filter(id=entry.id).first()
        async with self.act_as_role("timesheet_user_group"):
            with self.assertRaises(AccessError):
                await Timesheet.action_reject([submitted])

    async def test_manager_can_approve(self):
        Timesheet = get_model("Timesheet")
        entry = await self._entry()
        await Timesheet.action_submit([entry])
        submitted = await Timesheet.filter(id=entry.id).first()
        async with self.act_as_role("timesheet_manager_group"):
            await Timesheet.action_approve([submitted])
        self.assertEqual((await Timesheet.filter(id=entry.id).first()).approval_state, "Approved")


class TestGrandfathering(ApprovalTestBase):
    """Time logged before approval existed must not become un-billable retroactively."""

    async def test_post_install_approves_pre_existing_time(self):
        from fullfinity.modules.timesheet_approval import post_install

        Timesheet = get_model("Timesheet")
        # Stands in for an entry that predates the module: it carries the backfilled default.
        legacy = await self._entry(hours=3.0)
        self.assertEqual(legacy.approval_state, "Draft")

        await post_install()

        settled = await Timesheet.filter(id=legacy.id).bypass_cache().first()
        self.assertEqual(settled.approval_state, "Approved")
        # Nobody actually signed it off — don't invent an approver.
        self.assertIsNone(settled.approved_by_id)

    async def test_time_logged_after_install_still_needs_approval(self):
        Timesheet = get_model("Timesheet")
        entry = await self._entry(hours=2.0)
        self.assertEqual(entry.approval_state, "Draft")
        refreshed = await Timesheet.filter(id=entry.id).first()
        self.assertEqual(refreshed.approval_state, "Draft")


class TestSubmittingFromTheList(ApprovalTestBase):
    """Time is logged cell by cell — a task's Timesheets tab, the weekly grid — and nothing on
    any of those screens could send it for approval: `action_submit_my_time` existed and was
    on no view. The list toolbar now submits the ticked entries or all of mine, and the queue
    approves ticked entries together, each reporting what it did."""

    async def test_submit_my_time_submits_only_my_unsubmitted_time(self):
        Timesheet = get_model("Timesheet")
        me = await self.role_user("timesheet_user_group")
        mine = await self._entry(user=me)
        already = await self._entry(user=me)
        await Timesheet.action_submit([already])
        someone_else = await self._entry(user=await self.role_user("timesheet_manager_group"))
        async with self.act_as_role("timesheet_user_group"):
            result = await Timesheet.action_submit_my_time()
        self.assertEqual(result["type"], "notify")
        self.assertIn("1", result["message"])
        self.assertEqual((await Timesheet.filter(id=mine.id).get()).approval_state, "Submitted")
        self.assertEqual((await Timesheet.filter(id=someone_else.id).get()).approval_state, "Draft")

    async def test_submit_my_time_with_nothing_to_submit_says_so(self):
        Timesheet = get_model("Timesheet")
        async with self.act_as_role("timesheet_user_group"):
            result = await Timesheet.action_submit_my_time()
        self.assertEqual(result["color"], "orange")

    async def test_submit_selected_skips_and_counts_what_cannot_go(self):
        Timesheet = get_model("Timesheet")
        draft = await self._entry()
        submitted = await self._entry()
        await Timesheet.action_submit([submitted])
        rows = [await Timesheet.filter(id=i).get() for i in (draft.id, submitted.id)]
        result = await Timesheet.action_submit_selected(rows)
        self.assertEqual(result["color"], "orange")
        self.assertEqual((await Timesheet.filter(id=draft.id).get()).approval_state, "Submitted")

    async def test_approve_selected_is_for_managers_only(self):
        Timesheet = get_model("Timesheet")
        entry = await self._entry()
        await Timesheet.action_submit([entry])
        rows = [await Timesheet.filter(id=entry.id).get()]
        async with self.act_as_role("timesheet_user_group"):
            with self.assertRaises(AccessError):
                await Timesheet.action_approve_selected(rows)
        async with self.act_as_role("timesheet_manager_group"):
            result = await Timesheet.action_approve_selected(rows)
        self.assertEqual(result["color"], "green")
        self.assertEqual((await Timesheet.filter(id=entry.id).get()).approval_state, "Approved")


class TestSendBackReason(ApprovalTestBase):
    """The queue promises "send it back with a note", and the note had nowhere to be typed:
    the reason was a display-only field shown only once the entry was already Rejected."""

    async def test_reason_written_while_waiting_survives_send_back(self):
        Timesheet = get_model("Timesheet")
        entry = await self._entry()
        await Timesheet.action_submit([entry])
        waiting = await Timesheet.filter(id=entry.id).get()
        async with self.act_as_role("timesheet_manager_group"):
            await waiting.update(rejection_reason="Split it by day")  # a workflow field: writable
            await Timesheet.action_reject([await Timesheet.filter(id=entry.id).get()])
        back = await Timesheet.filter(id=entry.id).get()
        self.assertEqual(back.approval_state, "Rejected")
        self.assertEqual(back.rejection_reason, "Split it by day")

    async def test_reason_is_an_input_while_waiting(self):
        from fullfinity.engine.action_builder import resolve_inheritance

        base = await get_model("UiView").filter(identifier="timesheet_form_view").get()
        resolved = await resolve_inheritance(base)
        found = []
        stack = [resolved.arch]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, dict):
                if node.get("type") == "field" and node.get("name") == "rejection_reason":
                    found.append(node)
                stack.extend(v for v in node.values() if isinstance(v, (list, dict)))
        self.assertEqual(len(found), 1)
        props = found[0].get("properties") or {}
        self.assertNotEqual(props.get("widget"), "Text")
        self.assertIn("Submitted", props.get("visible", ""))
