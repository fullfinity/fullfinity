# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""An approved record needs approving again only when something the approval was about changes.

Saving an already-approved record that still matched its rule used to raise a fresh approval
request on EVERY save — correcting a phone number on an approved record sent it back to the
approvers. An approval is about the fields its rule reads (the trigger condition's fields) plus
the ones listed in "Re-Approve When Changed"; the values of those are stamped on the request
when the last level signs off, and a later save asks again only when one of them differs.

Also the fixture for ledger `data` id=1 (`migrations.snapshot_standing_approvals`).

Run with:
    ./fullfinity-server -c config.yaml test --module approvals -k test_reapproval
"""
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class ReapprovalTest(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.admin = await cls.ensure_admin_user()
        cls.model_reg = await get_model("ModelRegistry").filter(model__eq="Contact").first()

    async def setUp(self):
        self.act_as(self.admin)
        self.Request = get_model("ApprovalRequest")
        self.service = await get_model("ApprovalService").new({})
        self.rule = (await get_model("ApprovalRule").create(
            name="City Review",
            model=self.model_reg,
            trigger_condition={
                "type": "condition", "field": "city", "operator": "contains", "value": "Testo",
            },
            reapproval_fields=["email"],
        ))[0]
        level = (await get_model("ApprovalLevel").create(
            rule=self.rule, sequence=10, name="Review", min_approvals=1))[0]
        await level.update(approver_users=[["link", self.admin.id]])

    async def _save(self, contact, **vals):
        if vals:
            await contact.update(**vals)
        return await self.service.check_and_create_approval_request(contact)

    async def _pending(self, contact):
        return await self.Request.filter(
            model="Contact", record_id=contact.id, state="Pending").count()

    async def _approved_contact(self):
        contact = (await get_model("Contact").create(
            name="Reapproval Contact", city="Testopolis", email="a@example.com", phone="111"))[0]
        request = await self._save(contact)
        self.assertIsNotNone(request)
        await request.action_approve()
        request = await self.Request.filter(id=request.id).first()
        self.assertEqual(request.state, "Approved")
        return contact, request

    async def test_material_fields_are_trigger_plus_listed(self):
        self.assertEqual(self.rule.material_fields(), ["city", "email"])

    async def test_approval_stamps_what_it_approved(self):
        _contact, request = await self._approved_contact()
        self.assertEqual(request.approved_values, {"city": "Testopolis", "email": "a@example.com"})

    async def test_unrelated_edit_keeps_the_approval(self):
        contact, _request = await self._approved_contact()
        self.assertIsNone(await self._save(contact, phone="222", website="https://example.com"))
        self.assertEqual(await self._pending(contact), 0)

    async def test_listed_field_change_asks_again(self):
        contact, _request = await self._approved_contact()
        self.assertIsNotNone(await self._save(contact, email="b@example.com"))
        self.assertEqual(await self._pending(contact), 1)

    async def test_trigger_field_change_asks_again(self):
        contact, _request = await self._approved_contact()
        # Still matches the rule ("Testo…"), but the value the approval was given for moved.
        self.assertIsNotNone(await self._save(contact, city="Testoville"))
        self.assertEqual(await self._pending(contact), 1)

    async def test_changing_back_is_still_approved(self):
        contact, _request = await self._approved_contact()
        await contact.update(email="b@example.com")
        self.assertIsNone(await self._save(contact, email="a@example.com"))
        self.assertEqual(await self._pending(contact), 0)

    async def test_edit_after_rejection_resubmits(self):
        contact = (await get_model("Contact").create(
            name="Rejected Contact", city="Testopolis", email="r@example.com"))[0]
        request = await self._save(contact)
        await request.action_reject(comments="No")
        self.assertIsNotNone(await self._save(contact, phone="333"))
        self.assertEqual(await self._pending(contact), 1)

    async def test_snapshot_standing_approvals_hook(self):
        """Ledger `data` id=1: an approval granted before stamps existed is stamped with the
        record's current values, so its first unrelated edit does not ask again."""
        from fullfinity.enterprise.approvals.migrations import snapshot_standing_approvals

        contact, request = await self._approved_contact()
        await self.Request.update([request], approved_values=None)  # as written before the fix

        await snapshot_standing_approvals(self.env)
        await snapshot_standing_approvals(self.env)  # idempotent

        request = await self.Request.filter(id=request.id).first()
        self.assertEqual(request.approved_values, {"city": "Testopolis", "email": "a@example.com"})
        self.assertIsNone(await self._save(contact, phone="444"))
