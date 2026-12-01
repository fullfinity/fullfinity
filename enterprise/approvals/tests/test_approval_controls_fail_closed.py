# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The approval CONTROLS fail closed: an error deciding "is this blocked?" never reads as "no".

Every check below used to wrap its whole body in `except Exception: pass` and fall through to
`{"blocked": False}` — and the API wrappers around them swallowed a second time. So whenever a
check broke (an approver lookup that raised, a bad rule), a document waiting on sign-off could
be confirmed, posted, edited or deleted by anyone, and nothing said so. Creating the request on
save was the same: a failure was logged as a warning and the record saved with no approval
requirement at all, so the blocking checks then found nothing pending.

Each test forces the failure the old code swallowed and requires it to surface.

Run with:
    ./fullfinity-server -c config.yaml test --module approvals -k ApprovalControlsFailClosed
"""

from unittest.mock import patch

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class _LookupBroke(Exception):
    pass


async def _broken_approver_lookup(self, *args, **kwargs):
    raise _LookupBroke("approver lookup fell over")


class ApprovalControlsFailClosedTest(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.admin = await cls.ensure_admin_user()
        cls.model_reg = await get_model("ModelRegistry").filter(model__eq="Contact").first()

    async def setUp(self):
        self.act_as(self.admin)
        if not self.model_reg:
            self.skipTest("no ModelRegistry row for Contact")

    async def _pending_contact(self, **rule_vals):
        """A Contact with a Pending request under a one-level rule."""
        ApprovalRule = get_model("ApprovalRule")
        ApprovalLevel = get_model("ApprovalLevel")
        rule = await ApprovalRule.create(name="Fail Closed Rule", model=self.model_reg, **rule_vals)
        level = await ApprovalLevel.create(rule=rule, sequence=10, name="Review", min_approvals=1)
        await level.update(approver_users=[["link", self.admin.id]])
        contact = (await get_model("Contact").create(name="Awaiting Sign-off"))[0]
        await get_model("ApprovalRequest").create_for_record(contact, rule)
        return contact

    async def test_a_broken_action_check_raises_instead_of_allowing(self):
        contact = await self._pending_contact(blocking_actions=["action_confirm"])
        service = get_model("ApprovalService")()
        with patch.object(get_model("ApprovalLevel"), "get_eligible_approvers", _broken_approver_lookup):
            with self.assertRaises(_LookupBroke):
                await service.is_action_blocked_by_approval(contact, "action_confirm")

    async def test_the_api_wrapper_does_not_swallow_it_either(self):
        from fullfinity.engine.api.api import _check_action_blocked_by_approval

        contact = await self._pending_contact(blocking_actions=["action_confirm"])
        with patch.object(get_model("ApprovalLevel"), "get_eligible_approvers", _broken_approver_lookup):
            with self.assertRaises(_LookupBroke):
                await _check_action_blocked_by_approval(contact, "action_confirm")

    async def test_a_broken_edit_check_raises_instead_of_allowing(self):
        contact = await self._pending_contact(block_edit=True)
        service = get_model("ApprovalService")()
        with patch.object(get_model("ApprovalLevel"), "get_eligible_approvers", _broken_approver_lookup):
            with self.assertRaises(_LookupBroke):
                await service.check_approval_edit_restriction(contact, self.admin)

    async def test_a_failed_request_creation_fails_the_save(self):
        ApprovalRule = get_model("ApprovalRule")
        ApprovalLevel = get_model("ApprovalLevel")
        rule = await ApprovalRule.create(name="Gate Everything", model=self.model_reg)
        await ApprovalLevel.create(rule=rule, sequence=10, name="Review", min_approvals=1)
        contact = (await get_model("Contact").create(name="Should Need Approval"))[0]
        service = get_model("ApprovalService")()

        async def _broken_create(cls, *args, **kwargs):
            raise _LookupBroke("request could not be created")

        with patch.object(get_model("ApprovalRequest"), "create_for_record", _broken_create):
            with self.assertRaises(_LookupBroke):
                await service.check_and_create_approval_request(contact)

    async def test_nobody_acting_is_blocked_not_a_crash(self):
        """No user (a scheduled job) is "not an approver" — answered, not raised. The old code
        crashed on `user.id` and the catch-all turned that into "not blocked"."""
        contact = await self._pending_contact(blocking_actions=["action_confirm"])
        service = get_model("ApprovalService")()
        pending = await get_model("ApprovalRequest").filter(
            model="Contact", record_id=contact.id, state="Pending"
        ).prefetch_related("rule", "current_level").first()
        self.assertFalse(await service._user_may_act_on_pending(pending, None, contact))

    async def test_a_per_record_approver_is_looked_up_with_the_record(self):
        """The checks passed no record to the approver lookup, so a rule's per-record approver
        (its approver field) was never recognised — that approver was blocked from acting on the
        very record they were asked to approve."""
        contact = await self._pending_contact(blocking_actions=["action_confirm"])
        service = get_model("ApprovalService")()
        seen = []

        async def _record_the_call(self, record=None):
            seen.append(record)
            return []

        with patch.object(get_model("ApprovalLevel"), "get_eligible_approvers", _record_the_call):
            await service.is_action_blocked_by_approval(contact, "action_confirm")
        # Loading the request may itself call the lookup with no record (a display field);
        # what matters is that the BLOCKING decision asked with the record.
        self.assertTrue(any(r is not None and r.id == contact.id for r in seen),
                        "the approver lookup was never given the record")

    async def test_a_list_keeps_pending_records_pending_when_the_walk_fails(self):
        """The batch (list view) path reset the WHOLE page to "no approval" when the can-approve
        walk failed after the pending requests were known — the single-record path already kept
        them pending."""
        contact = await self._pending_contact(blocking_actions=["action_confirm"])
        service = get_model("ApprovalService")()
        with patch.object(get_model("ApprovalLevel"), "get_eligible_approvers", _broken_approver_lookup):
            with patch.object(type(service), "_is_user_approvals_admin",
                              lambda self, user: _false()):
                data = await service.get_approval_data_for_records([contact.id], "Contact")
        self.assertTrue(data[contact.id]["awaiting_approval"], "a pending record listed as unblocked")
        self.assertEqual(data[contact.id]["approval_state"], "Pending")
        self.assertFalse(data[contact.id]["can_current_user_approve"])


async def _false():
    return False
