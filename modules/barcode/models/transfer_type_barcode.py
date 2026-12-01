# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class TransferTypeBarcode(Model):
    """Extend TransferType with label-print automation.

    `print_on_done` is an engine/printing concern (any transfer can auto-print labels
    at validation), so it lives in base barcode — not the picking app. The scan-flow
    flags (scan_dest / scan_lot / require_package) belong to the picking app.
    """

    __inherit__ = "TransferType"

    print_on_done = Boolean(
        default=False,
        description="Print Labels on Validation",
        hint="Automatically print lot/package labels when a transfer of this type is validated.",
    )
