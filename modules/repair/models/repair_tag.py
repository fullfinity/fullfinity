# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class RepairTag(Model):
    """A free-form label for classifying repair orders (Warranty, Screen, Water
    Damage, …). A model rather than a hard-coded Selection so each install can grow
    its own vocabulary."""

    _verbose_name = "Repair Tag"

    name = Char(max_length=50, required=True, description="Name")
    color = Char(max_length=7, description="Color", hint="A swatch from the tag palette.")


class FkRepairOrderTag(Model):
    """Junction: a repair order's tags."""

    _verbose_name = "Repair Order Tag"

    repair_order = ManyToOne(
        "RepairOrder",
        related_name="tag_links",
        required=True,
        on_delete="CASCADE",
    )
    tag = ManyToOne(
        "RepairTag",
        related_name="order_links",
        required=True,
        on_delete="CASCADE",
    )
