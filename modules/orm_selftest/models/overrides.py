# SPDX-License-Identifier: Apache-2.0
"""A model that REDECLARES engine fields, and is extended by `__inherit__` elsewhere.

Every model inherits `identifier`, `display_name`, `created_by` … from `Model`. A model may
redeclare one deliberately — a stored, searchable display name; a narrower identifier. An
`__inherit__` extension class carries its own inherited COPY of those engine fields, and
composition used to merge that copy over the model's redeclaration: the override vanished
from the composed class the moment any module extended the model, with no error. Attendance
lost its stored display name that way. The extension lives in `overrides_ext.py`, as it
would in another module.
"""

from fullfinity.engine.base import *


class OrmEngineOverride(Model):
    _verbose_name = "ORM Engine Override"

    name = Char(max_length=255, required=True, description="Name")
    # Narrower than the engine's 255 — a redeclaration that must survive composition.
    identifier = Char(max_length=120, unique=True, description="Identifier")
    # The engine's display_name is non-stored; this one is stored and computed by the model.
    display_name = Char(
        max_length=150, store=True, calculate="compute_label", description="Label"
    )

    @Model.calculate("name")
    async def compute_label(self):
        for record in self:
            record.display_name = f"[{record.name}]" if record.name else ""
