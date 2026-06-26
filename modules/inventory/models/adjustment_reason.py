from fullfinity.engine.base import *


class StockAdjustmentReason(Model):
    _verbose_name = "Adjustment Reason"
    _order_by = ["sequence ASC", "name ASC"]

    name = Char(
        max_length=100,
        required=True,
        description="Reason",
    )
    active = Boolean(default=True, description="Active")
    code = Char(
        max_length=20,
        required=True,
        unique=True,
        description="Code",
    )
    sequence = Integer(default=10, description="Sequence")
    description = Text(description="Description")
