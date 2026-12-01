# SPDX-License-Identifier: Apache-2.0
"""The answers a planner can give when a bar is dragged on a Gantt board.

One vocabulary, shared by every board that offers the choice. These exact strings are
what a Gantt view declares in `reschedule_modes`, what the picker sends back, and what
a model's `reschedule_method` dispatches on — so they are written once, here, and two
boards cannot drift into naming the same choice differently.

They stay ENGLISH on the wire. `reschedule_modes` is deliberately absent from
`TRANSLATABLE_KEYS`: the arch is translated per user before it reaches the browser, so
a translated value would come back as the mode and match nothing — silently, since an
unknown mode is indistinguishable from a planner who picked the default. The client
renders each through `t()` at display time instead, which is where a label belongs.
"""

from fullfinity.engine.base import ConfigurationError

# Every dependent moves by the same signed delta. Gaps a planner deliberately left
# survive, which is what makes this the safe default for pushing a whole job out.
SHIFT_THE_CHAIN = "Shift the Chain"

# Re-run the scheduler over everything downstream: constraints re-derived, real
# capacity and working calendars honoured. Absorbs a delay into whatever slack exists
# instead of propagating it whole.
REPLAN_WHAT_FOLLOWS = "Re-plan What Follows"

# Write the dates as dropped and move nothing else. The board is left showing the
# links this broke, which is the only thing that makes the choice legitimate.
MOVE_ONLY_THIS = "Move Only This"

RESCHEDULE_MODES = (SHIFT_THE_CHAIN, REPLAN_WHAT_FOLLOWS, MOVE_ONLY_THIS)


def resolve_reschedule_mode(mode, supported=RESCHEDULE_MODES):
    """Normalise the mode a board sent.

    Blank means the caller offered no choice (an older board, or a drag from a view
    that declares no `reschedule_modes`) — that resolves to the first supported mode,
    which keeps a board that never asks behaving exactly as it did.

    An unknown value RAISES rather than falling back. A typo'd mode in a view's
    `reschedule_modes` would otherwise present the planner with a choice that quietly
    does something else, and nothing downstream could tell the difference.
    """
    if not mode:
        return supported[0]
    if mode not in supported:
        # A misconfiguration, not something a user did — the audience is whoever wrote
        # the view, so it names the identifiers and shows a traceback.
        raise ConfigurationError(
            f"Unknown Gantt reschedule mode {mode!r}. This board's reschedule_modes "
            "must be drawn from: " + ", ".join(repr(m) for m in supported)
        )
    return mode
