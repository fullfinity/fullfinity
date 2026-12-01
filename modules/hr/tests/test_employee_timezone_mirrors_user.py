# SPDX-License-Identifier: Apache-2.0
"""Guard: Employee.timezone offers exactly the choices User.timezone does.

An employee's timezone is synced from the linked user, so any value User.timezone
can hold must be a legal Employee.timezone choice too — otherwise the sync writes a
value the field rejects. Both now read one committed list rather than each rebuilding
it from `pytz.all_timezones`, which is also what keeps the append-only schema gate
deterministic across machines (see core/tests/test_timezone_choices_are_pinned.py).
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

from fullfinity.modules.core.timezones import TIMEZONE_CHOICES


class TestEmployeeTimezoneMirrorsUser(TestCase):
    async def test_employee_and_user_share_one_choice_list(self):
        Employee = get_model("Employee")
        User = get_model("User")

        self.assertEqual(
            list(Employee._fields["timezone"].choices),
            list(TIMEZONE_CHOICES),
            "Employee.timezone no longer uses the committed TIMEZONE_CHOICES list.",
        )
        self.assertEqual(
            list(Employee._fields["timezone"].choices),
            list(User._fields["timezone"].choices),
            "Employee.timezone must mirror User.timezone exactly — a timezone synced from "
            "the linked user has to be a legal Employee choice too.",
        )
