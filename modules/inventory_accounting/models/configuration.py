# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationInventoryAccounting(Model):
    """Extends Configuration with perpetual-inventory-accounting settings.

    When ``perpetual_inventory`` is enabled for a company, every inventory value
    movement (receipt, delivery, scrap, adjustment) posts a balanced journal entry
    on ``inventory_journal``, and landed costs post their capitalization entry.
    When it is off (the default), inventory valuation stays purely in the cost-layer
    ledger and no journal entries are posted — the historical behavior.
    """

    __inherit__ = "Configuration"

    perpetual_inventory = Boolean(
        default=False,
        description="Automated Inventory Valuation",
        hint="Post a journal entry for every inventory value movement (receipts, "
        "deliveries, scrap, adjustments) and for landed costs. When off, inventory "
        "value is tracked only in the cost ledger with no accounting entries.",
        company_scoped=True, groups=["invoicing_admin"],
    )
    inventory_journal = ManyToOne(
        "Journal",
        related_name="config_inventory_journal",
        description="Inventory Journal",
        hint="Journal used for automated inventory valuation entries (typically a "
        "Miscellaneous journal). Leave blank to use the company's first Miscellaneous "
        "journal automatically.",
        company_scoped=True, groups=["invoicing_admin"],
        on_delete="SET NULL",
        default=lambda self: self._resolve_journal_default("Miscellaneous"),
        filter="Q(type='Miscellaneous')",
    )
    # Stock valuation, GRNI and inventory-adjustment accounts are the `stock_valuation`,
    # `grni` and `stock_adjustment` roles. Each setting named one role at the role's own
    # granularity, so it could only ever hold what Setup → Key Accounts already says.
    # A new product category seeds its accounts from the roles instead (see
    # product_category.py), and the postings resolve them directly.

    # The journal setting is a true OVERRIDE: blank persists (nothing prefills the form, so
    # a deliberately-empty setting is never pinned by the next save) and reads RESOLVE to
    # the company's first Miscellaneous journal, through the `default=` on the field itself,
    # so consumers just read the setting instead of re-implementing the fallback.
