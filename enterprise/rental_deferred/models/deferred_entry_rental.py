# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class DeferredEntryRental(Model):
    """A deferral of rental income knows the rental whose term it spreads over."""

    __inherit__ = "DeferredEntry"

    rental_order = ManyToOne(
        "RentalOrder",
        related_name="deferred_entries",
        on_delete="SET NULL",
        description="Rental Order",
        hint="The rental whose term this income is recognized over.",
    )
