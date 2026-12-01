# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationBarcode(Model):
    """Extend Configuration with the default barcode rule set selector."""

    __inherit__ = "Configuration"

    barcode_rule_set = ManyToOne(
        "BarcodeRuleSet",
        related_name="config_rule_sets",
        description="Barcode Rule Set",
        hint="Default rule set used to parse and resolve scanned barcodes. Leave blank to use the standard GS1 rule set.",
        company_scoped=True, groups=["inventory_manager_group"],
        on_delete="SET NULL",
        # Blank RESOLVES to the seeded GS1 rule set. This setting is why the contract
        # exists: a fresh install has never opened the settings form, so the picker was
        # empty and read as "barcodes are not set up" while scanning worked the whole time.
        default=lambda self: self._resolve_default_rule_set(),
    )

    async def _resolve_default_rule_set(self):
        """The rule set scanning falls back to — the GS1 set the module seeds, resolved by
        its identifier through the same helper scanning uses."""
        return await get_model("BarcodeRuleSet")._shipped_rule_set()
