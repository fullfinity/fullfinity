from fullfinity.engine.base import *


class QualityControlPointMrp(Model):
    """Adds the manufacturing binding mode to a control point: instead of a control location,
    it fires on a specific operation or work center. A point uses one binding mode or the other."""

    __inherit__ = "QualityControlPoint"

    operation = ManyToOne(
        "BomOperation",
        related_name="quality_control_points",
        description="Operation",
        hint="Fire this check when a work order for this operation starts.",
        on_delete="CASCADE",
    )
    work_center = ManyToOne(
        "WorkCenter",
        related_name="quality_control_points",
        description="Work Center",
        on_delete="CASCADE",
    )
