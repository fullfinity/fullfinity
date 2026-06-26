from fullfinity.engine.base import *


class QualityTeam(Model):
    _verbose_name = "Quality Team"
    _name_field = "name"
    _order_by = ["name ASC"]

    name = Char(max_length=255, required=True, description="Team Name")
    responsible = ManyToOne(
        "User",
        related_name="quality_teams",
        description="Responsible",
        on_delete="SET NULL",
    )
    active = Boolean(default=True, description="Active")
