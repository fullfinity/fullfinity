# SPDX-License-Identifier: Apache-2.0
"""Records only the register creates are not offered a New button in the back office.

A session is opened and cashed up at the register; an offline card payment is taken there
with no connection. Both lists offered New, and a row typed in would be a shift or a
payment that never happened.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestSystemCreatedLists(TestCase):
    async def test_sessions_and_offline_payments_offer_no_new(self):
        WindowAction = get_model("WindowAction")
        for identifier in ("pos_session_action", "pos_offline_tender_action"):
            action = await WindowAction.filter(identifier=identifier).get()
            self.assertIs((action.action_ctx or {}).get("create"), False, identifier)
