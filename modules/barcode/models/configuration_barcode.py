from fullfinity.engine.base import *


class ConfigurationBarcode(Model):
    """Extend Configuration with the default barcode rule set selector."""

    __inherit__ = "Configuration"

    barcode_rule_set = ManyToOne(
        "BarcodeRuleSet",
        related_name="config_rule_sets",
        description="Barcode Rule Set",
        hint="Default rule set used to parse and resolve scanned barcodes.",
        company_scoped=True,
        on_delete="SET NULL",
    )
