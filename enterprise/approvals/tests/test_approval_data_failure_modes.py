# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""What `get_approval_data_for_record` reports when it CANNOT answer fully.

Two failure modes used to land on the same reply — the defaults, which say
`approval_state: "None", awaiting_approval: False`: a confident claim that no approval was
ever involved with this record.

  * **No user in context.** A scheduled job, an install hook and a public portal request
    all run with nobody acting. The permission check dereferenced `user.id` and raised,
    and the handler swallowed it.
  * **Anything else going wrong** after a Pending request had already been found.

Both then reported the record as NOT awaiting approval — failing open. A record blocked on
someone's sign-off rendered as unblocked, and nothing surfaced it. Failing the other way
(blocked, no buttons) is visible and safe; this direction is neither.

So: no user is an answer, not an error; and a pending state, once resolved, survives a
later failure — only the permissions degrade.

Run with:
    ./fullfinity-server -c config.yaml test --module approvals -k ApprovalDataFailureModes
"""

from unittest.mock import patch

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class ApprovalDataFailureModesTest(TestCase):
    async def _record(self):
        """Any tracked record will do — approval data is keyed on (model, record_id)."""
        Contact = get_model("Contact")
        contact = await Contact.create(name="Approval Data Probe")
        return await Contact.filter(id=contact[0].id).first()

    async def _pending_request(self, record):
        """A Pending ApprovalRequest against that record, as a raised approval leaves one."""
        ApprovalRequest = get_model("ApprovalRequest")
        request = await ApprovalRequest.create(
            model="Contact", record_id=record.id, state="Pending",
        )
        return await ApprovalRequest.filter(id=request[0].id).first()

    # --- no user in context is an ANSWER ---------------------------------------------

    async def test_no_user_in_context_is_not_an_error(self):
        """The crash was `user.id` on None. Nobody acting means nobody can approve — which
        is a fact to report, not an exception to swallow."""
        service = get_model("ApprovalService")()
        record = await self._record()
        request = await self._pending_request(record)

        self.assertFalse(await service._can_user_approve_request(request, None))
        self.assertFalse(await service._can_user_cancel_request(request, None))
        self.assertFalse(await service._is_user_approvals_admin(None))

    # --- a known Pending state survives a failure -------------------------------------

    async def test_a_pending_record_is_never_reported_as_unblocked(self):
        """The one outcome that must not happen: a record waiting on sign-off answering
        "no approval involved" because the permission check fell over."""
        service = get_model("ApprovalService")()
        record = await self._record()
        await self._pending_request(record)

        # Fail the permission check the way the real bug did — after `pending` is resolved.
        async def _explode(self, request, user):
            raise RuntimeError("permission lookup fell over")

        with patch.object(type(service), "_can_user_approve_request", _explode):
            data = await service.get_approval_data_for_record(record)

        self.assertTrue(data["awaiting_approval"], "a pending record was reported as unblocked")
        self.assertEqual(data["approval_state"], "Pending")
        # Only the permissions degrade — the buttons stay off, which is the safe direction.
        self.assertFalse(data["can_current_user_approve"])
        self.assertFalse(data["can_current_user_reject"])
        self.assertFalse(data["can_current_user_cancel"])

    async def test_a_failure_with_no_pending_request_still_reports_defaults(self):
        """Nothing was known, so there is nothing to preserve — defaults are honest here."""
        service = get_model("ApprovalService")()
        record = await self._record()

        async def _explode(*args, **kwargs):
            raise RuntimeError("query fell over")

        with patch.object(type(service), "_default_approval_data",
                          lambda self: {"approval_state": "None", "approval_request_id": None,
                                        "awaiting_approval": False,
                                        "can_current_user_approve": False,
                                        "can_current_user_reject": False,
                                        "can_current_user_cancel": False,
                                        "approval_level_name": ""}):
            with patch.object(type(service), "_can_user_approve_request", _explode):
                data = await service.get_approval_data_for_record(record)

        self.assertFalse(data["awaiting_approval"])
        self.assertEqual(data["approval_state"], "None")

    async def test_the_happy_path_still_answers_normally(self):
        """The guards must not have turned an ordinary read into a permanent 'no'."""
        service = get_model("ApprovalService")()
        record = await self._record()

        data = await service.get_approval_data_for_record(record)

        self.assertFalse(data["awaiting_approval"])
        self.assertEqual(data["approval_state"], "None")
