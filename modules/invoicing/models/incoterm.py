# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class Incoterm(Model):
    """
    International Commercial Terms (Incoterms) define responsibilities
    of sellers and buyers for delivery of goods under sales contracts.
    """

    _verbose_name = "Incoterm"
    _order_by = ["code ASC"]

    name = Char(
        max_length=255,
        description="Name",
        required=True,
        translate=True,
    )
    code = Char(
        max_length=10,
        description="Code",
        required=True,
        unique=True,
    )
    description = Text(
        description="Description",
    )
    active = Boolean(
        default=True,
        description="Active",
    )
