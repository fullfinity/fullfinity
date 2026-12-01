# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
import re

from fullfinity.engine.base import *


class TaxDatev(Model):
    """The DATEV tax key (BU-Schlüssel / Steuerschlüssel) a tax is exported under.

    DATEV does not take the tax a posting carried: it takes the gross amount and a key,
    and computes the VAT itself — the key decides the rate, the UStVA line and whether the
    posting belongs in the EC Sales List. So every tax that appears in the books needs
    one answer, stated on the tax: the key, or that DATEV books it without one — a supply
    DATEV must not tax (a small business's exempt sale), or a return correction DATEV books
    by posting the amount to a VAT account of its chart (Kz 39, 62, 64, 65, 69), which is
    what the export then does with the tax's own lines.

    The shipped German taxes get their key from this module's `datev_tax_keys.yaml` when it
    is installed or updated, where the key is still blank; a key somebody changed stays.
    A tax used in the exported period with neither stops the export, naming it — a posting
    without its key would reach the adviser's VAT return untaxed, and nothing in DATEV would
    say so.
    """

    __inherit__ = "Tax"

    datev_tax_key = Char(
        max_length=4,
        description="DATEV Tax Key",
        hint="The tax key (BU-Schlüssel) your tax adviser's DATEV books this tax under — "
        "e.g. 3 for 19% output VAT, 9 for 19% input VAT, 11 for an intra-EU supply.",
    )
    datev_untaxed = Boolean(
        default=False,
        description="Exported Without a DATEV Tax Key",
        hint="DATEV books this tax without a key: the lines it taxes go without one, and its "
        "own tax lines go as postings to their accounts — for a supply DATEV must not tax "
        "(§ 19 UStG) or a correction DATEV books on a VAT account of its chart, such as import "
        "VAT or the special prepayment.",
    )

    @Model.validate("datev_tax_key", "datev_untaxed")
    async def validate_datev_tax_key(self):
        key = (self.datev_tax_key or "").strip()
        if key and not re.fullmatch(r"[0-9]{1,4}", key):
            raise ValidationError(t("A DATEV tax key is one to four digits."))
        if key and self.datev_untaxed:
            raise ValidationError(t(
                "A tax is exported either under a DATEV tax key or without one — clear the key "
                "or the switch."
            ))
