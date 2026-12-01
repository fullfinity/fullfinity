# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class SubscriptionCloseReason(Model):
    """Why a subscription ended — distinguishes churn (lost revenue) from a
    clean end-of-term close in reporting."""

    _verbose_name = "Close Reason"
    _name_field = "name"
    _order_by = ["sequence ASC", "name ASC"]

    name = Char(max_length=255, required=True, description="Reason", translate=True)
    # Stable handle used by the engine to pick a reason (e.g. dunning churns with
    # "non_payment", the portal cancels with "customer_cancellation").
    code = Char(max_length=64, description="Code")
    is_churn = Boolean(
        default=True,
        description="Counts as Churn",
        hint="On = lost revenue (voluntary/involuntary churn); Off = a planned end-of-term close",
    )
    sequence = Integer(default=10, description="Sequence")
    active = Boolean(default=True, description="Active")
