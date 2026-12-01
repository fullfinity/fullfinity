# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class UoMEInvoice(Model):
    """The standard code an e-invoice states a quantity's unit in."""

    _verbose_name = "Unit of Measure (E-Invoice)"
    __inherit__ = "UoM"

    # UN/ECE Recommendation 20 (BT-130). Without it a quantity in kilograms or hours goes out
    # as "one" (C62): the document validates and states a different quantity than was sold.
    unece_code = Char(
        max_length=3,
        description="UN/ECE Unit Code",
        hint="The UN/ECE Recommendation 20 code e-invoices state this unit in — KGM for "
        "kilogram, HUR for hour, C62 for one.",
    )
