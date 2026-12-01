# SPDX-License-Identifier: Apache-2.0
"""Forwarding a transfer validation's own action out of the wizard that triggered it.

A wizard's return value is the only thing the client acts on, so a wizard that calls
``action_validate`` on the user's behalf must hand back whatever validation returned —
auto-printed labels (`{"type": "report", ...}`), or a further gate wizard — instead of
replacing it with its own close. Returning it verbatim would leave the dialog open
(a `report` result is a keep-open type, for wizards that generate several documents),
so the `close` flag rides along to say "this one is done".
"""


def forward_validation_result(result):
    """Return the client action for a wizard that just validated a transfer."""
    if isinstance(result, dict):
        return {**result, "close": True}
    return {"type": "close", "reload": True}
