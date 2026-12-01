# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class Field(Model):
    _verbose_name = "Field"
    name = Char(max_length=255, required=True)
    description = Char(max_length=255, description="Description")
    hint = Text(description="Hint")
    required = Boolean()
    read_only = Boolean()
    clone = Boolean(default=True)
    is_unique = Boolean(default=False, description="Unique Constraint")
    is_indexed = Boolean(default=False, description="Database Index")
    type = Selection(
        choices=[
            "Char",
            "Text",
            "Encrypted",
            "Integer",
            "BigInt",
            "Float",
            "Boolean",
            "Monetary",
            "Datetime",
            "Date",
            "JSON",
            "ManyToMany",
            "ManyToOne",
            "OneToOne",
            "OneToMany",
            "Binary",
            "File",
            "Selection",
        ],
        max_length=60,
    )
    max_length = Integer(nullable=True, description="Max Length (for Char/Selection fields)")
    # The composed choice set of a Selection field, as it stood the last time the registry was
    # written, plus each choice's removal policy: {"values": [...], "ondelete": {choice: policy}}.
    # This is a BASELINE, not documentation — it is the only record of what the field used to
    # offer, so a shrink can be detected by comparing it against the freshly composed set.
    # Watching module install/uninstall instead would miss the case that actually strands data
    # most often: a base declaration edited in code, with no module operation involved at all.
    # The policy is stored here rather than read from the class for the same reason — a choice
    # usually vanishes because the module that contributed it was uninstalled, and by then its
    # declaration is gone.
    choices = Text(description="Selection Choices (JSON)")
    on_delete = Selection(
        choices=["CASCADE", "SET NULL", "RESTRICT"], max_length=20, description="On Delete (for FK fields)"
    )
    model = ManyToOne(
        "ModelRegistry",
        related_name="fields",
        description="Model",
        on_delete="CASCADE",
        # A junction table's columns are the two foreign keys the engine generates for it;
        # there is nothing for a custom field to be added to.
        filter="Q(is_through_table=False)",
    )
    module = Char(max_length=255)
    groups = ManyToMany("Group", related_name="fields", through="FkGroupField")
    related_model = Char(max_length=255)
    related_field = Char(max_length=255)
    store = Boolean(default=True)
    company_scoped = Boolean(default=False, description="Company Scoped")


class FkGroupField(Model):
    field = ManyToOne("Field", related_name="group_field_relations", on_delete="CASCADE")
    group = ManyToOne("Group", related_name="field_group_relations", on_delete="CASCADE")
