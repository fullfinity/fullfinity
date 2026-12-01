# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class StockAdjustmentReason(Model):
    """Why a manual stock adjustment was made, picked per row in the adjust-quantity dialog.

    The move records the reason's NAME as its origin text when the adjustment is applied,
    so stock history never depends on this row surviving: renaming, archiving or deleting a
    reason leaves past moves reading what they read the day they were recorded. Nothing
    looks a reason up by identifier or code, and a row with no reason records a plain
    manual adjustment — so every shipped reason may be renamed or retired freely.
    """

    _verbose_name = "Adjustment Reason"
    _order_by = ["sequence ASC", "name ASC"]

    name = Char(
        max_length=100,
        required=True,
        description="Reason",
        translate=True,
    )
    active = Boolean(default=True, description="Active")
    code = Char(
        max_length=20,
        required=True,
        unique=True,
        description="Code",
    )
    sequence = Integer(default=10, description="Sequence")
    description = Text(description="Description", translate=True)
