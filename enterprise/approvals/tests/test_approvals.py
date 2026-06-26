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
            await cls.admin.update(groups=[["L", appr_admin.id]])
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
            await level.update(approver_users=[["L", self.admin.id]])

        contact = await Contact.create(name="Approval Test Contact")

        request = await ApprovalRequest.create_for_record(contact, rule)
        self.assertIsNotNone(request)
        self.assertEqual(request.state, "Pending")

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
        await level.update(approver_users=[["L", self.admin.id]])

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
        await level.update(approver_users=[["L", self.admin.id]])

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
        await level.update(approver_users=[["L", self.admin.id]])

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
        await level.update(approver_users=[["L", self.admin.id]])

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
        await level1.update(approver_users=[["L", self.admin.id]])

        level2 = await ApprovalLevel.create(
            rule=rule,
            sequence=20,
            name="Director",
            min_approvals=1,
        )
        await level2.update(approver_users=[["L", self.admin.id]])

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
        await level.update(approver_users=[["L", self.admin.id]])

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
        await level.update(approver_users=[["L", self.admin.id]])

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
        await level.update(approver_users=[["L", self.admin.id]])

        contact = await Contact.create(name="Auto Approval Contact")
        service = await ApprovalService.new({})
        request = await service.check_and_create_approval_request(contact)

        self.assertIsNotNone(request, "approval request should be auto-created")
        self.assertEqual(request.state, "Pending")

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
