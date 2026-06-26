from fullfinity.engine.base import *


class CrmStage(Model):
    _verbose_name = "Stage"
    _order_by = ["sequence ASC"]

    sequence = Integer(default=10)
    name = Char(max_length=255, index=True, description="Stage Name")
    probability = Float(default=0, description="Probability (%)")
    is_won = Boolean(default=False, description="Is Won Stage")
    is_lost = Boolean(default=False, description="Is Lost Stage")
    fold = Boolean(default=False, description="Folded by default in Kanban")
