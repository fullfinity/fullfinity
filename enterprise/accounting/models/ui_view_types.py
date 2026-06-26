from fullfinity.engine.base import *


class UiViewAccountingTypes(Model):
    """Adds accounting-specific view types to UiView via _selection_add."""

    __inherit__ = "UiView"

    _selection_add = {
        "type": ["FinancialReport", "CustomerStatements", "BankReconciliation"],
    }
