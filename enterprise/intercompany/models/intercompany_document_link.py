# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class IntercompanyDocumentLink(Model):
    """One invoice or credit note and the bill or debit note it created in another company.

    The two documents belong to different companies, and a company's record cannot point at
    another company's, so neither document holds the link: this record does, and it belongs
    to no company. Its relations are SET NULL on purpose — a CASCADE would make each document
    an owner, and a row is visible only where all its owners are.
    """

    _verbose_name = "Inter-Company Document Link"
    _name_field = "source_number"

    source = ManyToOne(
        "FinancialDocument",
        related_name="intercompany_mirrors",
        on_delete="SET NULL",
        description="Source Document",
    )
    mirror = ManyToOne(
        "FinancialDocument",
        related_name="intercompany_sources",
        on_delete="SET NULL",
        description="Created Document",
    )
    source_company = ManyToOne(
        "Company",
        related_name="intercompany_links_sent",
        on_delete="SET NULL",
        description="From Company",
    )
    mirror_company = ManyToOne(
        "Company",
        related_name="intercompany_links_received",
        on_delete="SET NULL",
        description="To Company",
    )
    source_number = Char(max_length=255, description="Source Number")
    # The created document's number once its company posts it. Kept here because the
    # sending company cannot read the other company's document to find out.
    mirror_number = Char(max_length=255, description="Created Document Number")

    async def net_price(cls, line):
        """The unit price and discount a line is carried to the other company at.

        As they stand, unless a tax on the line is included in its price: the other company
        applies its own taxes, so it is charged the net amount per unit instead (and the
        discount, already taken, is not applied twice). One answer for every document a
        line is carried onto — invoices and orders alike."""
        inclusive = any(tax.computation_method == "Inclusive" for tax in (line.taxes or []))
        if not inclusive or not line.quantity:
            return line.unit_price, line.discount
        return line.subtotal / line.quantity, 0.0
