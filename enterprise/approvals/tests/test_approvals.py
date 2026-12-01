# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Approval Workflow Tests

Tests for:
- Approval rule creation and condition matching
- Multi-level approval chain
- Approve/reject actions
- Level completion (require_all vs min_approvals)
- Cancel and reset workflows
- Action blocking during pending approval
- ApprovalService helper methods
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class ApprovalTestBase(TestCase):
    """Base class with shared setup for approval tests."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        ModelRegistry = get_model("ModelRegistry")

        cls.admin = await cls.ensure_admin_user()
        # action_reset() authorizes specifically against the approvals Administrator
        # group (not core_admin), so grant it for the reset-flow test.
        appr_admin = await get_model("Group").filter(identifier="approvals_admin").first()
        if appr_admin:
            await cls.admin.update(groups=[["link", appr_admin.id]])
        cls.model_reg = await ModelRegistry.filter(model__eq="Contact").first()

    async def setUp(self):
        # Approve/reject/cancel and the requestor stamp all read env.user; run the
        # whole approval flow as the admin (who is in core_admin, so authorized).
        self.act_as(self.admin)


class TestApprovalRuleCreation(ApprovalTestBase):
    """Test approval rule setup and configuration."""

    async def test_create_basic_rule(self):
        """Test creating a basic approval rule."""
        ApprovalRule = get_model("ApprovalRule")
        if not self.model_reg:
            self.skipTest("no Contact model registry fixture")

        rule = await ApprovalRule.create(
            name="Test Contact Approval",
            model=self.model_reg,
        )
        self.assertIsNotNone(rule.id)
        self.assertEqual(rule.name, "Test Contact Approval")

    async def test_rule_with_levels(self):
        """Test creating a rule with approval levels."""
        ApprovalRule = get_model("ApprovalRule")
        ApprovalLevel = get_model("ApprovalLevel")
        if not self.model_reg:
            self.skipTest("no Contact model registry fixture")

        rule = await ApprovalRule.create(
            name="Multi-Level Approval",
            model=self.model_reg,
        )

        level1 = await ApprovalLevel.create(
            rule=rule,
            sequence=10,
            name="Manager Approval",
            require_all=False,
            min_approvals=1,
        )
        level2 = await ApprovalLevel.create(
            rule=rule,
            sequence=20,
            name="Director Approval",
            require_all=True,
        )

        await rule.fetch_related("levels")
        self.assertEqual(len(rule.levels), 2)

    async def test_get_first_level(self):
        """Test that get_first_level returns lowest sequence level."""
        ApprovalRule = get_model("ApprovalRule")
        ApprovalLevel = get_model("ApprovalLevel")
        if not self.model_reg:
            self.skipTest("no Contact model registry fixture")

        rule = await ApprovalRule.create(
            name="First Level Test",
            model=self.model_reg,
        )
        await ApprovalLevel.create(
            rule=rule,
            sequence=20,
            name="Second Level",
        )
        first = await ApprovalLevel.create(
            rule=rule,
            sequence=10,
            name="First Level",
        )

        result = await rule.get_first_level()
        self.assertIsNotNone(result)
        self.assertEqual(result.name, "First Level")

    async def test_rule_trigger_condition(self):
        """Test rule with trigger condition JSON."""
        ApprovalRule = get_model("ApprovalRule")
        if not self.model_reg:
            self.skipTest("no Contact model registry fixture")

        rule = await ApprovalRule.create(
            name="Conditional Approval",
            model=self.model_reg,
            trigger_condition={"field": "is_customer", "operator": "=", "value": True},
        )
        self.assertIsNotNone(rule.trigger_condition)

    async def test_rule_blocking_actions(self):
        """Test that blocking_actions configuration is stored."""
        ApprovalRule = get_model("ApprovalRule")
        if not self.model_reg:
            self.skipTest("no Contact model registry fixture")

        rule = await ApprovalRule.create(
            name="Blocking Rule",
            model=self.model_reg,
            blocking_actions=["action_confirm", "action_send"],
            block_edit=True,
        )
        self.assertTrue(rule.block_edit)
        self.assertIn("action_confirm", rule.blocking_actions)


class TestApprovalRequestLifecycle(ApprovalTestBase):
    """Test approval request state transitions."""

    async def test_create_approval_request(self):
        """Test creating an approval request for a record."""
        ApprovalRequest = get_model("ApprovalRequest")
        ApprovalRule = get_model("ApprovalRule")
        ApprovalLevel = get_model("ApprovalLevel")
        Contact = get_model("Contact")
        if not self.model_reg or not self.admin:
            self.skipTest("no model registry or admin user fixture")

        rule = await ApprovalRule.create(
            name="Contact Approval Request Test",
            model=self.model_reg,
        )
        level = await ApprovalLevel.create(
            rule=rule,
            sequence=10,
            name="Level 1",
            min_approvals=1,
        )
        if self.admin:
            await level.update(approver_users=[["link", self.admin.id]])

        contact = await Contact.create(name="Approval Test Contact")

        request = await ApprovalRequest.create_for_record(contact, rule)
        self.assertIsNotNone(request)
        self.assertEqual(request.state, "Pending")

        # The approvers are emailed. The notification used to be rendered with a bare jinja2
        # Template, which has no `t()`: it failed on every request, the failure was caught and
        # logged as a warning, and no approver was ever told.
        await self.admin.fetch_related("contact")
        if self.admin.email or (self.admin.contact and self.admin.contact.email):
            queued = await get_model("Message").filter(
                tracking_identifier=f"approval_{request.id}_approval_request_notification"
            ).first()
            self.assertIsNotNone(queued, "the approval request email was not queued")
            self.assertIn("Approval Test Contact", queued.name or "")

    async def test_approve_single_level(self):
        """Test approving a single-level request."""
        ApprovalRequest = get_model("ApprovalRequest")
        ApprovalRule = get_model("ApprovalRule")
        ApprovalLevel = get_model("ApprovalLevel")
        Contact = get_model("Contact")
        if not self.model_reg or not self.admin:
            self.skipTest("no model registry or admin user fixture")

        rule = await ApprovalRule.create(
            name="Single Level Approve Test",
            model=self.model_reg,
        )
        level = await ApprovalLevel.create(
            rule=rule,
            sequence=10,
            name="Only Level",
            min_approvals=1,
        )
        await level.update(approver_users=[["link", self.admin.id]])

        contact = await Contact.create(name="Approve Test Contact")
        request = await ApprovalRequest.create_for_record(contact, rule)

        await request.action_approve("Looks good")
        self.assertEqual(request.state, "Approved")

    async def test_reject_request(self):
        """Test rejecting an approval request."""
        ApprovalRequest = get_model("ApprovalRequest")
        ApprovalRule = get_model("ApprovalRule")
        ApprovalLevel = get_model("ApprovalLevel")
        Contact = get_model("Contact")
        if not self.model_reg or not self.admin:
            self.skipTest("no model registry or admin user fixture")

        rule = await ApprovalRule.create(
            name="Reject Test Rule",
            model=self.model_reg,
        )
        level = await ApprovalLevel.create(
            rule=rule,
            sequence=10,
            name="Level 1",
            min_approvals=1,
        )
        await level.update(approver_users=[["link", self.admin.id]])

        contact = await Contact.create(name="Reject Test Contact")
        request = await ApprovalRequest.create_for_record(contact, rule)

        await request.action_reject("Not approved")
        self.assertEqual(request.state, "Rejected")

    async def test_cancel_request(self):
        """Test cancelling an approval request."""
        ApprovalRequest = get_model("ApprovalRequest")
        ApprovalRule = get_model("ApprovalRule")
        ApprovalLevel = get_model("ApprovalLevel")
        Contact = get_model("Contact")
        if not self.model_reg or not self.admin:
            self.skipTest("no model registry or admin user fixture")

        rule = await ApprovalRule.create(
            name="Cancel Test Rule",
            model=self.model_reg,
        )
        level = await ApprovalLevel.create(
            rule=rule,
            sequence=10,
            name="Level 1",
            min_approvals=1,
        )
        await level.update(approver_users=[["link", self.admin.id]])

        contact = await Contact.create(name="Cancel Test Contact")
        request = await ApprovalRequest.create_for_record(contact, rule)

        await request.action_cancel()
        self.assertEqual(request.state, "Cancelled")

    async def test_reset_rejected_request(self):
        """Test resetting a rejected request back to pending."""
        ApprovalRequest = get_model("ApprovalRequest")
        ApprovalRule = get_model("ApprovalRule")
        ApprovalLevel = get_model("ApprovalLevel")
        Contact = get_model("Contact")
        if not self.model_reg or not self.admin:
            self.skipTest("no model registry or admin user fixture")

        rule = await ApprovalRule.create(
            name="Reset Test Rule",
            model=self.model_reg,
        )
        level = await ApprovalLevel.create(
            rule=rule,
            sequence=10,
            name="Level 1",
            min_approvals=1,
        )
        await level.update(approver_users=[["link", self.admin.id]])

        contact = await Contact.create(name="Reset Test Contact")
        request = await ApprovalRequest.create_for_record(contact, rule)

        await request.action_reject("Rejected initially")
        self.assertEqual(request.state, "Rejected")

        await request.action_reset()
        self.assertEqual(request.state, "Pending")


class TestMultiLevelApproval(ApprovalTestBase):
    """Test multi-level approval workflows."""

    async def test_two_level_approval_advances(self):
        """Test that approving level 1 advances to level 2."""
        ApprovalRequest = get_model("ApprovalRequest")
        ApprovalRule = get_model("ApprovalRule")
        ApprovalLevel = get_model("ApprovalLevel")
        Contact = get_model("Contact")
        if not self.model_reg or not self.admin:
            self.skipTest("no model registry or admin user fixture")

        rule = await ApprovalRule.create(
            name="Two Level Test",
            model=self.model_reg,
        )
        level1 = await ApprovalLevel.create(
            rule=rule,
            sequence=10,
            name="Manager",
            min_approvals=1,
        )
        await level1.update(approver_users=[["link", self.admin.id]])

        level2 = await ApprovalLevel.create(
            rule=rule,
            sequence=20,
            name="Director",
            min_approvals=1,
        )
        await level2.update(approver_users=[["link", self.admin.id]])

        contact = await Contact.create(name="Multi-Level Contact")
        request = await ApprovalRequest.create_for_record(contact, rule)

        # Approve level 1
        await request.action_approve("Level 1 OK")
        # Should still be pending (waiting for level 2)
        self.assertEqual(request.state, "Pending")
        # current_level is the M2O level record; it should now point at level 2.
        self.assertEqual(request.current_level_sequence, level2.sequence)

        # Approve level 2
        await request.action_approve("Level 2 OK")
        self.assertEqual(request.state, "Approved")

    async def test_same_approver_cannot_satisfy_quorum_twice(self):
        """A single approver can't clear a min_approvals=2 level by approving twice."""
        ApprovalRequest = get_model("ApprovalRequest")
        ApprovalRule = get_model("ApprovalRule")
        ApprovalLevel = get_model("ApprovalLevel")
        ApprovalEntry = get_model("ApprovalEntry")
        Contact = get_model("Contact")
        if not self.model_reg or not self.admin:
            self.skipTest("no model registry or admin user fixture")

        rule = await ApprovalRule.create(name="Quorum Test", model=self.model_reg)
        level = await ApprovalLevel.create(
            rule=rule,
            sequence=10,
            name="Two Managers",
            min_approvals=2,
        )
        await level.update(approver_users=[["link", self.admin.id]])

        contact = await Contact.create(name="Quorum Contact")
        request = await ApprovalRequest.create_for_record(contact, rule)

        # First approval: counts once, level needs 2, still pending.
        await request.action_approve("First")
        self.assertEqual(request.state, "Pending")

        # Second approval by the SAME user is rejected...
        with self.assertRaises(UserError):
            await request.action_approve("Second")

        # ...and it did not sneak the request through or double-count.
        self.assertEqual(request.state, "Pending")
        entries = await ApprovalEntry.filter(request__eq=request.id, action__eq="Approved").all()
        self.assertEqual(len(entries), 1)


class TestApprovalEntry(ApprovalTestBase):
    """Test approval entry creation."""

    async def test_approval_creates_entry(self):
        """Test that approving creates an ApprovalEntry record."""
        ApprovalRequest = get_model("ApprovalRequest")
        ApprovalRule = get_model("ApprovalRule")
        ApprovalLevel = get_model("ApprovalLevel")
        ApprovalEntry = get_model("ApprovalEntry")
        Contact = get_model("Contact")
        if not self.model_reg or not self.admin:
            self.skipTest("no model registry or admin user fixture")

        rule = await ApprovalRule.create(
            name="Entry Test Rule",
            model=self.model_reg,
        )
        level = await ApprovalLevel.create(
            rule=rule,
            sequence=10,
            name="Level 1",
            min_approvals=1,
        )
        await level.update(approver_users=[["link", self.admin.id]])

        contact = await Contact.create(name="Entry Test Contact")
        request = await ApprovalRequest.create_for_record(contact, rule)
        await request.action_approve("Approved with comment")

        entries = await ApprovalEntry.filter(request__eq=request.id).all()
        self.assertGreaterEqual(len(entries), 1)
        self.assertEqual(entries[0].action, "Approved")

    async def test_rejection_creates_entry(self):
        """Test that rejecting creates an ApprovalEntry with rejection action."""
        ApprovalRequest = get_model("ApprovalRequest")
        ApprovalRule = get_model("ApprovalRule")
        ApprovalLevel = get_model("ApprovalLevel")
        ApprovalEntry = get_model("ApprovalEntry")
        Contact = get_model("Contact")
        if not self.model_reg or not self.admin:
            self.skipTest("no model registry or admin user fixture")

        rule = await ApprovalRule.create(
            name="Rejection Entry Rule",
            model=self.model_reg,
        )
        level = await ApprovalLevel.create(
            rule=rule,
            sequence=10,
            name="Level 1",
            min_approvals=1,
        )
        await level.update(approver_users=[["link", self.admin.id]])

        contact = await Contact.create(name="Rejection Entry Contact")
        request = await ApprovalRequest.create_for_record(contact, rule)
        await request.action_reject("Not good enough")

        entries = await ApprovalEntry.filter(request__eq=request.id).all()
        self.assertGreaterEqual(len(entries), 1)
        rejected_entries = [e for e in entries if e.action == "Rejected"]
        self.assertGreaterEqual(len(rejected_entries), 1)


class TestApprovalService(ApprovalTestBase):
    """Test the ApprovalService helper."""

    async def test_get_approval_data_no_request(self):
        """Test approval data for record with no pending request."""
        ApprovalService = get_model("ApprovalService")
        Contact = get_model("Contact")

        service = await ApprovalService.new({})
        contact = await Contact.create(name="No Approval Contact")

        data = await service.get_approval_data_for_record(contact)
        self.assertIsNotNone(data)
        self.assertIn("approval_state", data)

    async def test_has_approval_rules_for_model(self):
        """Test checking if a model has approval rules."""
        ApprovalService = get_model("ApprovalService")

        service = await ApprovalService.new({})
        result = await service.has_approval_rules_for_model("Contact")
        self.assertIsInstance(result, bool)

    async def test_check_and_create_approval_request(self):
        """Test automatic approval request creation."""
        ApprovalService = get_model("ApprovalService")
        ApprovalRule = get_model("ApprovalRule")
        ApprovalLevel = get_model("ApprovalLevel")
        Contact = get_model("Contact")
        if not self.model_reg or not self.admin:
            self.skipTest("no model registry or admin user fixture")

        rule = await ApprovalRule.create(
            name="Auto Create Test",
            model=self.model_reg,
            trigger_condition={
                "type": "condition",
                "field": "name",
                "operator": "equals",
                "value": "Auto Approval Contact",
            },
        )
        level = await ApprovalLevel.create(
            rule=rule,
            sequence=10,
            name="Auto Level",
            min_approvals=1,
        )
        await level.update(approver_users=[["link", self.admin.id]])

        contact = await Contact.create(name="Auto Approval Contact")
        service = await ApprovalService.new({})
        request = await service.check_and_create_approval_request(contact)

        self.assertIsNotNone(request, "approval request should be auto-created")
        self.assertEqual(request.state, "Pending")

    async def test_single_record_read_injects_approval_state(self):
        """The single-record (form) read must inject approval_state.

        Regression: the form renders its approval action bar only when the fetched
        record carries approval_state == 'Pending' (initialValues.approval_state).
        List/kanban reads inject this via _inject_approval_data_for_list, but the
        single-record form read (get_record_with_related_data) did not — so the bar
        silently never appeared on the form even while a pending request existed and
        the backend gate correctly blocked the action.
        """
        from fullfinity.engine.api.api import get_record_with_related_data

        ApprovalService = get_model("ApprovalService")
        ApprovalRule = get_model("ApprovalRule")
        ApprovalLevel = get_model("ApprovalLevel")
        Contact = get_model("Contact")
        if not self.model_reg or not self.admin:
            self.skipTest("no model registry or admin user fixture")

        rule = await ApprovalRule.create(
            name="Form Bar Rule",
            model=self.model_reg,
            blocking_actions=["action_confirm"],
        )
        level = await ApprovalLevel.create(
            rule=rule, sequence=10, name="Review", min_approvals=1
        )
        await level.update(approver_users=[["link", self.admin.id]])

        contact = await Contact.create(name="Needs Approval")
        service = await ApprovalService.new({})
        request = await service.check_and_create_approval_request(contact)
        self.assertIsNotNone(request, "a pending request should exist")

        serialized = await get_record_with_related_data("Contact", contact.id)
        self.assertEqual(
            serialized.get("approval_state"),
            "Pending",
            "form read must inject approval_state so the action bar can render",
        )
        self.assertEqual(serialized.get("approval_request_id"), request.id)
        # Approver-capability flags drive the bar's buttons — must be present too.
        self.assertIn("can_current_user_approve", serialized)
        self.assertIn("can_current_user_cancel", serialized)

    async def test_single_record_read_no_rules_is_clean(self):
        """A model/record with no pending approval must not gain a Pending state
        (and the injection must never blow up the read)."""
        from fullfinity.engine.api.api import get_record_with_related_data

        Contact = get_model("Contact")
        contact = await Contact.create(name="No Approval Here")
        serialized = await get_record_with_related_data("Contact", contact.id)
        self.assertIsNotNone(serialized)
        self.assertNotEqual(serialized.get("approval_state"), "Pending")

    async def test_batch_approval_data_survives_records_without_requests(self):
        """A batch mixing "has a pending request" with "has none" must report BOTH correctly.

        Regression: the completed-request lookup ordered by a non-existent field, which
        raised inside the batch's blanket `except` — so the whole page fell back to
        defaults and every genuinely-Pending record reported "None". The completed
        lookup only runs when some record lacks a pending request, i.e. on any real
        list page, so approval badges were dead in every list/kanban view.
        """
        ApprovalService = get_model("ApprovalService")
        ApprovalRequest = get_model("ApprovalRequest")
        ApprovalRule = get_model("ApprovalRule")
        ApprovalLevel = get_model("ApprovalLevel")
        Contact = get_model("Contact")
        if not self.model_reg or not self.admin:
            self.skipTest("no model registry or admin user fixture")

        rule = await ApprovalRule.create(name="Batch Mixed Test", model=self.model_reg)
        level = await ApprovalLevel.create(rule=rule, sequence=10, name="Level 1", min_approvals=1)
        await level.update(approver_users=[["link", self.admin.id]])

        pending_contact = await Contact.create(name="Batch Pending Contact")
        await ApprovalRequest.create_for_record(pending_contact, rule)
        bare_contact = await Contact.create(name="Batch Bare Contact")

        service = await ApprovalService.new({})
        data = await service.get_approval_data_for_records(
            [pending_contact.id, bare_contact.id], "Contact"
        )

        # The record with no request at all resolves to "None"...
        self.assertEqual(data[bare_contact.id]["approval_state"], "None")
        # ...and crucially does NOT blank out the pending one alongside it.
        self.assertEqual(data[pending_contact.id]["approval_state"], "Pending")
        self.assertTrue(data[pending_contact.id]["awaiting_approval"])

    async def test_batch_approval_data_reports_completed_state(self):
        """An approved record reports "Approved" in a list read, not "None".

        Regression: the completed-request lookup never ran successfully, so a finished
        approval was indistinguishable from one that never existed.
        """
        ApprovalService = get_model("ApprovalService")
        ApprovalRequest = get_model("ApprovalRequest")
        ApprovalRule = get_model("ApprovalRule")
        ApprovalLevel = get_model("ApprovalLevel")
        Contact = get_model("Contact")
        if not self.model_reg or not self.admin:
            self.skipTest("no model registry or admin user fixture")

        rule = await ApprovalRule.create(name="Batch Completed Test", model=self.model_reg)
        level = await ApprovalLevel.create(rule=rule, sequence=10, name="Level 1", min_approvals=1)
        await level.update(approver_users=[["link", self.admin.id]])

        contact = await Contact.create(name="Batch Approved Contact")
        request = await ApprovalRequest.create_for_record(contact, rule)
        await request.action_approve("Approved for the batch test")

        service = await ApprovalService.new({})
        batch = await service.get_approval_data_for_records([contact.id], "Contact")
        self.assertEqual(batch[contact.id]["approval_state"], "Approved")
        self.assertFalse(batch[contact.id]["awaiting_approval"])

        # The single-record path shares the same ordering bug — pin it too.
        single = await service.get_approval_data_for_record(contact)
        self.assertEqual(single["approval_state"], "Approved")

    async def test_batch_can_approve_reflects_eligibility_for_non_admin(self):
        """The batch read's can_current_user_approve/reject must match the user's actual
        eligibility at the pending level — for a NON-admin, where the decision is real.

        Guards the per-batch memoization of the admin check + eligible-approver walk: those
        were recomputed per record; the batch now computes admin once and caches approvers
        per level. This pins that the shortcut still yields the same decision as walking the
        level's approvers per record — True for an eligible approver, False for an outsider.
        """
        ApprovalService = get_model("ApprovalService")
        ApprovalRequest = get_model("ApprovalRequest")
        ApprovalRule = get_model("ApprovalRule")
        ApprovalLevel = get_model("ApprovalLevel")
        Contact = get_model("Contact")
        User = get_model("User")
        Company = get_model("Company")
        if not self.model_reg or not self.admin:
            self.skipTest("no model registry or admin user fixture")

        company = await Company.filter().first()
        vals = {"state": "Activated"}
        if company:
            vals["default_company"] = company
        # Neither user is in the approvals Administrator group, so is_admin is False and the
        # decision falls through to the eligible-approver check — the path the memo touches.
        approver = await User.create(name="Eligible Approver", email="eligible@test.fullfinity", **vals)
        outsider = await User.create(name="Not An Approver", email="outsider@test.fullfinity", **vals)

        rule = await ApprovalRule.create(name="Batch Eligibility Test", model=self.model_reg)
        level = await ApprovalLevel.create(rule=rule, sequence=10, name="Level 1", min_approvals=1)
        await level.update(approver_users=[["link", approver.id]])

        contact = await Contact.create(name="Batch Eligibility Contact")
        await ApprovalRequest.create_for_record(contact, rule)

        service = await ApprovalService.new({})

        # The eligible approver: can approve (and reject) their pending record.
        self.act_as(approver)
        as_approver = await service.get_approval_data_for_records([contact.id], "Contact")
        self.assertEqual(as_approver[contact.id]["approval_state"], "Pending")
        self.assertTrue(as_approver[contact.id]["can_current_user_approve"])
        self.assertTrue(as_approver[contact.id]["can_current_user_reject"])

        # A non-eligible, non-admin user: cannot.
        self.act_as(outsider)
        as_outsider = await service.get_approval_data_for_records([contact.id], "Contact")
        self.assertEqual(as_outsider[contact.id]["approval_state"], "Pending")
        self.assertFalse(as_outsider[contact.id]["can_current_user_approve"])
        self.assertFalse(as_outsider[contact.id]["can_current_user_reject"])

    async def test_empty_condition_rule_matches_all(self):
        """A rule with an empty trigger condition applies to EVERY record.

        Regression: the visual filter builder emits an empty ALL group
        ({"type": "group", "match": "ALL", "conditions": []}) for a rule with no
        narrowing filter — the natural way to say "all orders need approval to
        confirm". evaluate_filter_group() returns False for a conditionless group,
        so check_applies() used to report the rule didn't apply, no ApprovalRequest
        was ever created, and the blocked action (e.g. action_confirm) sailed
        through ungated. check_applies() must treat an empty trigger as match-all.
        """
        ApprovalService = get_model("ApprovalService")
        ApprovalRule = get_model("ApprovalRule")
        ApprovalLevel = get_model("ApprovalLevel")
        Contact = get_model("Contact")
        if not self.model_reg or not self.admin:
            self.skipTest("no model registry or admin user fixture")

        for trigger in (
            {},
            {"type": "group", "match": "ALL", "conditions": []},
            {"type": "group", "match": "ANY", "conditions": []},
        ):
            rule = await ApprovalRule.create(
                name="Gate All Confirms",
                model=self.model_reg,
                trigger_condition=trigger,
                blocking_actions=["action_confirm"],
            )
            level = await ApprovalLevel.create(
                rule=rule, sequence=10, name="Review", min_approvals=1
            )
            await level.update(approver_users=[["link", self.admin.id]])

            contact = await Contact.create(name="Any Contact")
            self.assertTrue(
                await rule.check_applies(contact),
                f"empty trigger {trigger!r} must apply to all records",
            )

            service = await ApprovalService.new({})
            request = await service.check_and_create_approval_request(contact)
            self.assertIsNotNone(
                request,
                f"empty trigger {trigger!r} must auto-create a pending request",
            )
            self.assertEqual(request.state, "Pending")

    async def test_nonempty_condition_still_evaluated(self):
        """An empty-trigger match-all must not swallow real conditions: a rule
        with an actual condition still only applies when the record matches."""
        ApprovalRule = get_model("ApprovalRule")
        Contact = get_model("Contact")
        if not self.model_reg:
            self.skipTest("no Contact model registry fixture")

        rule = await ApprovalRule.create(
            name="Only Customers",
            model=self.model_reg,
            trigger_condition={
                "type": "group",
                "match": "ALL",
                "conditions": [
                    {
                        "type": "condition",
                        "field": "name",
                        "operator": "equals",
                        "value": "Match Me",
                    }
                ],
            },
        )
        self.assertTrue(await rule.check_applies(await Contact.create(name="Match Me")))
        self.assertFalse(await rule.check_applies(await Contact.create(name="Other")))

    async def test_filter_by_related_model_name(self):
        """A relation traversal ending in a field (implicit equality) must
        resolve, e.g. filter(model__model="Contact"). The whole approval
        engine matches rules this way; if parse_lookup mistakes the trailing
        field for an operator, every rule lookup silently returns nothing."""
        ApprovalRule = get_model("ApprovalRule")
        if not self.model_reg:
            self.skipTest("no Contact model registry fixture")

        rule = await ApprovalRule.create(
            name="Related Lookup Rule",
            model=self.model_reg,
        )

        matched = await ApprovalRule.filter(model__model="Contact", active=True).all()
        self.assertIn(rule.id, [r.id for r in matched])

        none_matched = await ApprovalRule.filter(model__model="NoSuchModel").all()
        self.assertEqual(len(none_matched), 0)


class ApproverFieldValidationTest(TestCase):
    """The Approver Field is picked from the record's user and contact fields. A field that
    points elsewhere names nobody, so the level silently had no approver from the record."""

    async def test_the_approver_field_must_point_at_a_person(self):
        from fullfinity.engine.exceptions import ValidationError

        contacts = await get_model("ModelRegistry").filter(model="Contact").first()
        rule = (await get_model("ApprovalRule").create(name="Approver field rule", model=contacts.id))[0]
        Level = get_model("ApprovalLevel")
        await Level.create(rule=rule.id, name="Parent approves", approver_field="parent")
        with self.assertRaises(ValidationError):
            await Level.create(rule=rule.id, name="Country approves", approver_field="country")

    async def test_the_person_on_the_approver_field_can_approve(self):
        # A contact on the record approves through their user.
        user = await get_model("User").create(name="Parent Approver", email="parent.approver@example.com")
        await user.fetch_related("contact")
        contacts = await get_model("ModelRegistry").filter(model="Contact").first()
        rule = (await get_model("ApprovalRule").create(name="Parent approves rule", model=contacts.id))[0]
        level = (await get_model("ApprovalLevel").create(rule=rule.id, name="Parent", approver_field="parent"))[0]
        child = (await get_model("Contact").create(name="Child Record", parent=user.contact.id))[0]
        approvers = await level.get_eligible_approvers(child)
        self.assertIn(user.id, {u.id for u in approvers})
