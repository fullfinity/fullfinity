# SPDX-License-Identifier: Apache-2.0
"""An SMS opt-out suppresses the number, however either side spelled it.

The bug this pins: suppression compared phone numbers as raw text, so an opt-out recorded
as "+1 (415) 555-0112" never matched a recipient stored as "+14155550112" — the person who
unsubscribed kept receiving campaign messages, and nothing raised. Phone fields now store
E.164 (see core `test_phone_numbers`), and the suppression lookup compares in that form.

Run: ./fullfinity-server -c config.yaml test --module campaign -k test_phone_suppression
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestPhoneSuppression(TestCase):
    async def test_an_opt_out_in_one_spelling_suppresses_the_other(self):
        SuppressionList = get_model("SuppressionList")
        await SuppressionList.suppress_phone("+1 (415) 555-0115")
        suppressed = await SuppressionList.suppressed_phones(["+14155550115", "+14155550116"])
        self.assertEqual(suppressed, {"+14155550115"})

    async def test_the_callers_spelling_is_returned(self):
        SuppressionList = get_model("SuppressionList")
        await SuppressionList.suppress_phone("+14155550120")
        suppressed = await SuppressionList.suppressed_phones(["+1 415-555-0120"])
        self.assertEqual(suppressed, {"+1 415-555-0120"})

    async def test_suppressing_twice_in_two_spellings_keeps_one_entry(self):
        SuppressionList = get_model("SuppressionList")
        first = await SuppressionList.suppress_phone("+1 (415) 555-0121")
        second = await SuppressionList.suppress_phone("+14155550121")
        self.assertEqual(first.id, second.id)

    async def test_an_inactive_opt_out_does_not_suppress(self):
        SuppressionList = get_model("SuppressionList")
        entry = await SuppressionList.suppress_phone("+14155550122")
        await entry.update(active=False)
        self.assertEqual(await SuppressionList.suppressed_phones(["+14155550122"]), set())
