# SPDX-License-Identifier: Apache-2.0
"""`datetime_wire` writes exactly what `strftime("%Y-%m-%dT%H:%M:%SZ")` wrote.

Every API reply's timestamps used to go through strftime, the single largest cost of serializing
a list. They are now built with isoformat; a client parsing them must see no difference at all —
not in a microsecond, a zone-aware value, or a year with fewer than four digits.

Run: ./fullfinity-server -c config.yaml test --module core -k datetime_wire
"""

from datetime import datetime, timedelta, timezone

from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import datetime_wire


class DatetimeWireTest(TestCase):
    async def test_same_string_as_strftime(self):
        values = [
            datetime(2026, 12, 6, 9, 5, 7, 123456),
            datetime(2026, 1, 1),
            datetime(2026, 6, 1, 23, 59, 59, 999999, tzinfo=timezone(timedelta(hours=5, minutes=30))),
            datetime(2026, 6, 1, 0, 0, 1, tzinfo=timezone.utc),
            datetime(999, 5, 5, 1, 2, 3),
            datetime(1, 1, 1),
            datetime(9999, 12, 31, 23, 59, 59, 999999),
        ]
        for value in values:
            self.assertEqual(datetime_wire(value), value.strftime("%Y-%m-%dT%H:%M:%SZ"), repr(value))
