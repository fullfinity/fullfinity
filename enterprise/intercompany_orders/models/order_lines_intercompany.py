# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class SaleOrderLineIntercompany(Model):
    __inherit__ = "SaleOrderLine"

    # On a line created from another company's purchase order line: that line's id. A plain
    # number, not a relation — the line belongs to another company, which a relation from
    # this company's record may not point at.
    intercompany_line = Integer(
        nullable=True,
        description="Inter-Company Line",
        clone=False,
    )


class PurchaseOrderLineIntercompany(Model):
    __inherit__ = "PurchaseOrderLine"

    # On a line created from another company's sale order line: that line's id (see above).
    intercompany_line = Integer(
        nullable=True,
        description="Inter-Company Line",
        clone=False,
    )
