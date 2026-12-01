# SPDX-License-Identifier: Apache-2.0
import math

from fullfinity.engine.base import *


class PosCashRounding(Model):
    """A cash-rounding rule — e.g. round cash totals to the nearest 0.05.

    Card/QR tenders settle to the exact amount; only cash is rounded, so the
    rounding difference becomes a small gain/loss that the shift close posts to
    the register's cash-difference account.
    """

    _verbose_name = "Cash Rounding"
    _name_field = "name"

    name = Char(max_length=100, required=True, description="Name")
    rounding = Float(
        default=0.05,
        description="Rounding Precision",
        hint="Smallest cash unit to round to, e.g. 0.05 for nearest five cents.",
    )
    strategy = Selection(
        choices=["Half-Up", "Up", "Down"],
        default="Half-Up",
        max_length=10,
        description="Strategy",
    )
    applies_to = Selection(
        choices=["Only Cash", "All"],
        default="Only Cash",
        max_length=10,
        description="Apply To",
    )
    active = Boolean(default=True, description="Active")

    def round_amount(self, amount):
        """Round `amount` to the configured precision using the chosen strategy."""
        precision = self.rounding
        if precision <= 0:
            return amount
        units = amount / precision
        if self.strategy == "Up":
            units = math.ceil(units)
        elif self.strategy == "Down":
            units = math.floor(units)
        else:  # Half-Up
            units = math.floor(units + 0.5)
        return round(units * precision, 6)
