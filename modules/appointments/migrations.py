# SPDX-License-Identifier: Apache-2.0
"""Appointments data migrations — hooks referenced by `complex`/`data` ledger entries."""


async def appointment_type_timezone_to_selection(env):
    """`complex` hook for AppointmentType.timezone: free-text Char -> the timezone Selection.

    The value was typed; it is now chosen from the same list `User.timezone` uses (IANA
    names, underscores shown as spaces). A typed IANA name is carried across as its choice;
    anything that is not a zone becomes UTC, which is what the availability maths assumed for it anyway.
    """
    from fullfinity.engine.migration_helpers import narrow_to_selection
    from fullfinity.modules.core.timezones import TIMEZONE_CHOICES

    await narrow_to_selection(
        env, "AppointmentType", "timezone", TIMEZONE_CHOICES,
        using="replace(timezone, '_', ' ')", fallback="UTC",
    )
