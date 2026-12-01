# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Endpoint access-control tests — the category that drives an action through the REAL
/api/execute endpoint as a limited ROLE (ACL enforced), instead of calling the model method
directly under the harness's ambient elevate().

Most tests call methods directly (fine for business logic, blind to access control). These use
`act_as_role` to run the endpoint call as a real marketing user with permissions ON — exactly
as production runs it — proving the endpoint enforces the caller's ACL rather than bypassing it.

This is the regression guard for the audience-read leak: `audience_count` used to run elevated,
so a marketing user could point it at ANY model (e.g. payroll, CRM leads they can't see) and get
a live count — a cross-model count oracle. With /api/execute running as the user, the read it's
allowed to do works and the read it isn't is denied.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import AccessError, get_model
from fullfinity.engine.api.api import execute_method


class _Req:
    """Minimal stand-in for a FastAPI Request carrying a JSON body."""

    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


def _req(**request_body):
    return _Req({"request_body": request_body})


class TestAudienceCountEndpointACL(TestCase):
    async def test_audience_count_endpoint_enforces_read_acl(self):
        # Fixtures are staged elevated (setup), outside the role block.
        Contact = get_model("Contact")
        for i in range(2):
            await Contact.create(name=f"aclend{i}", email=f"aclend{i}@aclend.io")

        # A marketing user CAN read Contacts (via core_internal) → the endpoint lets it through.
        async with self.act_as_role("marketing_user_group"):
            ok = await execute_method(
                "Automation", "audience_count", request=_req(target_model="Contact", audience_filter=None)
            )
        self.assertIn("count", ok["result"], "a readable target must return a count, not error")

        # The SAME user has NO CrmLead access → the endpoint denies the read (the leak, closed).
        async with self.act_as_role("marketing_user_group"):
            with self.assertRaises(AccessError):
                await execute_method(
                    "Automation", "audience_count", request=_req(target_model="CrmLead", audience_filter=None)
                )

    async def test_audience_count_still_elevated_would_have_leaked(self):
        # Sanity anchor: the SAME call the role is denied above succeeds when NOT constrained to
        # the role (i.e. under the harness's ambient elevate) — proving the denial above is the
        # ACL doing its job, not the model being unqueryable. Runs elevated (no act_as_role).
        res = await get_model("Automation").audience_count(target_model="CrmLead", audience_filter=None)
        self.assertIn("count", res)
