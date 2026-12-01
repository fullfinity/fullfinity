# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class FieldServiceTag(Model):
    """A free-form label for classifying field service orders (Install, Warranty,
    Inspection, …). A model rather than a hard-coded Selection so each install can grow
    its own vocabulary."""

    _verbose_name = "Field Service Tag"

    name = Char(max_length=50, required=True, description="Name")
    color = Char(max_length=7, description="Color", hint="A swatch from the tag palette.")


class FkFieldServiceOrderTag(Model):
    """Junction: a field service order's tags."""

    _verbose_name = "Field Service Order Tag"

    order = ManyToOne(
        "FieldServiceOrder",
        related_name="tag_links",
        required=True,
        on_delete="CASCADE",
    )
    tag = ManyToOne(
        "FieldServiceTag",
        related_name="order_links",
        required=True,
        on_delete="CASCADE",
    )
