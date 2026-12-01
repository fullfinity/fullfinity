# SPDX-License-Identifier: Apache-2.0
"""The condition goods come back in — one vocabulary, ordered once.

Ordered from best to worst: a summary over several units (a rental line returned in more
than one row, or over more than one return) is the worst condition among them, so a line
with one damaged unit reads Damaged however its rows were entered.
"""

RETURN_CONDITIONS = ["Good", "Damaged", "Lost"]


def worst_condition(*conditions):
    """The worst of ``conditions`` by ``RETURN_CONDITIONS``, ignoring blanks; None if all
    are blank."""
    known = [c for c in conditions if c]
    if not known:
        return None
    return max(known, key=RETURN_CONDITIONS.index)
