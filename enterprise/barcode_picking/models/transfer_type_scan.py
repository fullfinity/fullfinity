# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class TransferTypeScan(Model):
    """Scan-flow configuration for the barcode picking app, per transfer type.

    These flags shape the one generic scan loop so a single screen serves receive /
    deliver / internal / putaway: whether the operator confirms a destination scan,
    must capture a lot/serial, and must scan goods into a package. They belong to the
    enterprise picking app (not the base engine), so their values are license-gated.
    """

    __inherit__ = "TransferType"

    scan_dest = Boolean(
        default=False,
        description="Scan Destination",
        hint="Require the operator to scan the destination location for each move (putaway).",
    )
    scan_lot = Boolean(
        default=False,
        description="Always Scan Lot/Serial",
        hint="Force a lot/serial scan even for untracked products. Tracked products always "
        "require one regardless of this flag.",
    )
    require_package = Boolean(
        default=False,
        description="Scan into Package",
        hint="Require goods to be scanned into a result package (pack flow).",
    )
