# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class TaxOss(Model):
    __inherit__ = "Tax"

    eu_vat_rate = ManyToOne(
        "EuVatRate",
        related_name="taxes",
        description="EU VAT Rate",
        hint="The destination country's rate this tax charges an EU consumer under the One-Stop "
        "Shop. Its sales are reported on the OSS return, not the domestic VAT return.",
        on_delete="RESTRICT",
    )
