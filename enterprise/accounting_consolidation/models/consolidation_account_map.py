# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class ConsolidationAccountMap(Model):
    """Optional per-group account remap. Because Fullfinity accounts are shared
    records that already span companies by identity, most groups need NO mapping —
    the same account consolidates directly. This exists only for the exception: a
    subsidiary that keeps a genuinely different chart, whose accounts must roll into
    a chosen group account. When a mapping exists for a source account, its balances
    are attributed to the target account on the worksheet."""

    _verbose_name = "Consolidation Account Map"
    _name_field = "source_account"
    _order_by = ["source_account ASC"]
    _unique_together = [("group", "source_account")]

    group = ManyToOne("ConsolidationGroup", related_name="account_maps", required=True, on_delete="CASCADE")
    source_account = ManyToOne(
        "Account", related_name="consolidation_map_sources", required=True, on_delete="RESTRICT",
        description="Subsidiary Account",
        hint="The account as it appears in the subsidiary's own chart. Its balances are "
        "redirected to the group account below during consolidation.",
    )
    target_account = ManyToOne(
        "Account", related_name="consolidation_map_targets", required=True, on_delete="RESTRICT",
        description="Group Account",
        hint="The group-chart account the subsidiary account rolls up into on the worksheet.",
    )
