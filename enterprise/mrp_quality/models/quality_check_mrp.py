from fullfinity.engine.base import *


class QualityCheckMrp(Model):
    """Links a check to the manufacturing context it gates."""

    __inherit__ = "QualityCheck"

    work_order = ManyToOne(
        "WorkOrder",
        related_name="quality_checks",
        description="Work Order",
        on_delete="CASCADE",
    )
    manufacturing_order = ManyToOne(
        "ManufacturingOrder",
        related_name="quality_checks",
        description="Manufacturing Order",
        on_delete="CASCADE",
    )
