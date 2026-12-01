# SPDX-License-Identifier: Apache-2.0
"""Events data migrations — hooks referenced by `complex`/`data` ledger entries."""


async def event_timezone_to_selection(env):
    """`complex` hook for Event.timezone: free-text Char -> the timezone Selection.

    The value was typed; it is now chosen from the same list `User.timezone` uses (IANA
    names, underscores shown as spaces). A typed IANA name is carried across as its choice;
    anything that is not a zone is cleared (the field is informational).
    """
    from fullfinity.engine.migration_helpers import narrow_to_selection
    from fullfinity.modules.core.timezones import TIMEZONE_CHOICES

    await narrow_to_selection(
        env, "Event", "timezone", TIMEZONE_CHOICES,
        using="replace(timezone, '_', ' ')", fallback=None,
    )


async def event_type_timezone_to_selection(env):
    """`complex` hook for EventType.default_timezone: free-text Char -> the timezone Selection.

    The value was typed; it is now chosen from the same list `User.timezone` uses (IANA
    names, underscores shown as spaces). A typed IANA name is carried across as its choice;
    anything that is not a zone is cleared (the type then sets no default).
    """
    from fullfinity.engine.migration_helpers import narrow_to_selection
    from fullfinity.modules.core.timezones import TIMEZONE_CHOICES

    await narrow_to_selection(
        env, "EventType", "default_timezone", TIMEZONE_CHOICES,
        using="replace(default_timezone, '_', ' ')", fallback=None,
    )
