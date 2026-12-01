# SPDX-License-Identifier: Apache-2.0
"""A field may not be named after something a record already answers to.

`record.env`, `record.db_name`, `record.user_id` resolve to the ENGINE's value before the field
machinery is consulted, and `conn`/`db_manager`/`ctx` are properties on `Model`. A field by
one of those names was accepted, read back the engine's value, and dropped every write — no
error anywhere. The metaclass now refuses it; these tests pin that the refusal covers every
such name, including a property added to `Model` later.
"""

from fullfinity.engine.base import Char, Model
from fullfinity.engine.exceptions import ORMError
from fullfinity.engine.models import RESERVED_FIELD_NAMES, _RESERVED_ATTRS
from fullfinity.engine.testing import TestCase


class ReservedFieldNamesTest(TestCase):
    async def test_every_name_a_record_already_answers_to_is_reserved(self):
        properties = {
            name
            for klass in Model.__mro__
            for name, value in vars(klass).items()
            if not name.startswith("_") and isinstance(value, property)
        }
        bypassed = {name for name in _RESERVED_ATTRS if not name.startswith("_")}
        missing = (properties | bypassed) - RESERVED_FIELD_NAMES
        assert not missing, (
            f"{sorted(missing)} is answered by every record, so a field by that name would lose "
            f"its writes silently — add it to RESERVED_FIELD_NAMES in engine/models.py"
        )

    async def test_a_field_named_after_an_engine_attribute_is_refused(self):
        accepted = []
        for reserved in sorted(RESERVED_FIELD_NAMES):
            try:
                type(
                    "ReservedNameProbe",
                    (Model,),
                    {"__module__": __name__, "_verbose_name": "Probe", reserved: Char(max_length=10)},
                )
            except ORMError:
                continue
            accepted.append(reserved)
        assert not accepted, f"a model was allowed a field named {accepted} — its writes would be lost"
