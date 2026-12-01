# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Cached bank list for providers that need an institution chosen before connecting.

Most aggregators present their own bank picker in the hosted widget, so this stays
empty for them. GoCardless requisitions, though, require an `institution_id` up front —
`BankFeedConnection.action_find_banks` fetches that provider's institution list for a
country and upserts it here so the connection form's bank picker (a relation combo
filtered by provider + country) can show real options.
"""

from fullfinity.engine.base import *


class BankFeedInstitution(Model):
    _verbose_name = "Bank"
    _name_field = "name"
    _order_by = ["name ASC"]

    integration = ManyToOne(
        "Integration",
        related_name="bank_feed_institutions",
        required=True,
        on_delete="CASCADE",
        description="Provider",
    )
    external_code = Char(max_length=128, description="Provider Institution Id", required=True)
    name = Char(max_length=200, description="Bank", required=True)
    country = Char(max_length=2, description="Country")
    bic = Char(max_length=16, description="BIC")
    logo = Char(max_length=512, description="Logo URL")

    connections = OneToMany(
        related_model="BankFeedConnection",
        related_name="institution",
    )
