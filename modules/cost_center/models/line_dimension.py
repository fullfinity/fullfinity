# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class JournalEntryLineDimensions(Model):
    """Manual journal items are split across dimension values directly."""

    __inherit__ = "JournalEntryLine"

    dimension_splits = OneToMany(
        "DimensionSplit", related_name="journal_entry_line", description="Dimensions"
    )


class FinancialDocumentLineDimensions(Model):
    """Invoice/bill lines are split across dimension values; the split counts for balances
    once the document is posted (no propagation to the generated journal lines)."""

    __inherit__ = "FinancialDocumentLine"

    dimension_splits = OneToMany(
        "DimensionSplit", related_name="document_line", description="Dimensions"
    )
