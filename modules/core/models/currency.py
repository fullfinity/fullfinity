# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class Currency(Model):
    _verbose_name = "Currency"
    name = Char(max_length=3, description="Name", required=True)
    symbol = Char(max_length=10, description="Symbol")
    rounding = Float(default=0.01, description="Rounding Factor", precision=6)
    active = Boolean(default=False, description="Active")  # Currencies must be explicitly enabled
    position = Selection(
        choices=["Before", "After"],
        description="Symbol Position",
        default="Before",
        max_length=20,
    )
    # A currency owns its symbol, the side the symbol sits on, and (through `rounding`) its
    # decimal places — nothing else about how an amount is written. The decimal mark, the
    # thousands separator and the digit grouping are the READER's, read from their Language:
    # an English reader writes €1,234.56 and a German one €1.234,56 for the same money.
    plural = Char(max_length=255, description="Plural Name")
