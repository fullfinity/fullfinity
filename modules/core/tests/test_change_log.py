# SPDX-License-Identifier: Apache-2.0
"""The record change log — what earns a line, and how that line reads.

The integration side (a derived field staying silent, a `track=True` one keeping its
line, a creation logged as an event) is pinned by the ORM zoo in `orm_selftest`. What is
here is the part that has no model behind it: the emptiness rule and the composed
fallback text.
"""

import json
from datetime import date, datetime
from decimal import Decimal

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, Monetary, Float, Char, Selection
from fullfinity.modules.core.models.collaborate import (
    _is_empty_value,
    _json_safe,
    format_diff_as_html,
)


class EmptyValueTest(TestCase):
    """`None → 0.0` is the first compute of a number, not somebody's edit."""

    async def test_numeric_zero_is_empty_for_a_numeric_field(self):
        self.assertTrue(_is_empty_value(0, numeric=True))
        self.assertTrue(_is_empty_value(0.0, numeric=True))

    async def test_numeric_zero_is_a_value_everywhere_else(self):
        # Only a numeric field's zero means "nothing yet"; a string "0" is a string.
        self.assertFalse(_is_empty_value(0))
        self.assertFalse(_is_empty_value("0", numeric=True))

    async def test_a_real_edit_to_zero_is_not_empty(self):
        """Both sides have to be empty for a change to be dropped, so this pair survives —
        5 → 0 is a number somebody cleared, and the log has to say so."""
        self.assertFalse(_is_empty_value(5.0, numeric=True))
        self.assertTrue(_is_empty_value(0.0, numeric=True))

    async def test_false_is_still_empty_and_true_is_not(self):
        # A bool is an int in Python, so the numeric branch must never reach it.
        self.assertTrue(_is_empty_value(False, numeric=True))
        self.assertFalse(_is_empty_value(True, numeric=True))


class FallbackLineTest(TestCase):
    """`Message.content` — the source-language line a plain reader of the table sees."""

    def _money(self, old, new):
        return [{
            "field": "amount_due",
            "label": "Amount Due",
            "type": "Monetary",
            "old": old,
            "new": new,
            "currency": {
                "symbol": "$",
                "position": "Before",
                "rounding": 0.01,
            },
        }]

    async def test_money_is_printed_as_money(self):
        html = format_diff_as_html(self._money(0.0, 2082239.5))
        self.assertIn("$2,082,239.50", html)
        self.assertNotIn(
            "2082239.5<",
            html,
            "an amount reached the log as a raw Python float — no symbol, no separators, "
            "no currency precision",
        )

    async def test_an_unset_side_reads_as_unset(self):
        self.assertIn("—", format_diff_as_html(self._money(None, 10.0)))

    async def test_the_line_names_the_caption_not_the_column(self):
        html = format_diff_as_html([
            {"field": "commitment_date", "label": "Commitment Date", "type": "Date",
             "old": None, "new": "2026-01-01"},
        ])
        self.assertIn("Commitment Date", html)
        self.assertNotIn("commitment_date", html)


class TrackDefaultTest(TestCase):
    """`Field.is_tracked` — the resolution every change-log decision goes through."""

    async def test_an_undeclared_scalar_keeps_its_type_default(self):
        self.assertTrue(Char(description="Name").is_tracked)
        self.assertTrue(Selection(choices=["A", "B"]).is_tracked)

    async def test_a_derived_field_is_silent_unless_it_asks(self):
        self.assertFalse(Monetary(calculate="compute_total", store=True).is_tracked)
        self.assertFalse(Float(calculate="compute_qty", store=True).is_tracked)
        self.assertTrue(
            Selection(choices=["Unpaid", "Paid"], calculate="compute_status",
                      store=True, track=True).is_tracked,
        )

    async def test_an_explicit_false_still_wins_everywhere(self):
        self.assertFalse(Char(track=False).is_tracked)

    async def test_a_mirrored_value_is_tracked_on_its_source(self):
        self.assertFalse(Char(related_field="order__name", store=True).is_tracked)


class StructuredPayloadTest(TestCase):
    """`tracking_changes` is a JSON column, and the write path hands over Python types."""

    async def test_a_date_survives_as_text(self):
        # A date arrives as a `date`/`datetime`, which json.dumps refuses — and the field
        # rejects the WHOLE entry, so one unconverted value used to cost the entire line.
        self.assertEqual(_json_safe(date(2026, 1, 31)), "2026-01-31")
        self.assertEqual(
            _json_safe(datetime(2026, 1, 31, 9, 30)), "2026-01-31T09:30:00"
        )

    async def test_a_decimal_stays_a_number(self):
        # Not str(): the client formats a number by its type, and a quoted amount would
        # fall through to being printed verbatim.
        self.assertEqual(_json_safe(Decimal("12.50")), 12.5)
        self.assertIsInstance(_json_safe(Decimal("12.50")), float)

    async def test_the_whole_payload_is_serialisable(self):
        changes = [
            {"field": "commitment_date", "label": "Commitment Date", "type": "Date",
             "old": None, "new": _json_safe(date(2026, 1, 31))},
            {"field": "amount_due", "label": "Amount Due", "type": "Monetary",
             "old": _json_safe(Decimal("0")), "new": _json_safe(Decimal("12.50"))},
        ]
        json.dumps({"event": "changed", "changes": changes})
