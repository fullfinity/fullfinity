# SPDX-License-Identifier: Apache-2.0
"""Spreading a document-level discount over lines — shared by the sales order and the till."""

from fullfinity.engine.utils import spread_rounded


def allocate_rounded(amounts: dict, total: float, rounding: float) -> dict:
    """Round each line's share so the shares sum to `total` exactly.

    The split is `spread_rounded`'s (largest remainder, ties to the lower line id), so the
    per-line amounts, the order's discount, and the invoice lines split from them all
    agree to the cent. Only lines with a positive amount take a share. Keys are strings:
    the result is stored as JSON.
    """
    if not amounts or total <= 0:
        return {}
    raw = sorted((line_id, amount) for line_id, amount in amounts.items() if amount > 0)
    if not raw:
        return {}
    shares = spread_rounded([amount for _line_id, amount in raw], total, rounding or 0.01)
    return {str(line_id): share for (line_id, _amount), share in zip(raw, shares) if share}
