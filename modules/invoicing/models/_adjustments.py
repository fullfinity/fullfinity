# SPDX-License-Identifier: Apache-2.0
"""What an invoice-wide adjustment line can be (`FinancialDocumentLine.adjustment`).

An allowance lowers the invoice (a negative line), a charge raises it (a positive one). The
words are the stored values; the codes a standard names them by (UNCL 5189 / UNCL 7161) are
mapped only where an e-invoice is written.

Prefixed helper module — not a model file.
"""

INVOICE_ALLOWANCES = ["Discount", "Special Rebate", "Turnover Bonus"]
INVOICE_CHARGES = ["Freight", "Packing", "Rush Delivery", "Other Charge"]
