# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class BarcodeRule(Model):
    """One mapping rule within a nomenclature.

    GS1 parsing itself is standardised (see services/gs1.py); rules exist mainly to
    (a) map legacy / vendor / non-GS1 schemes to a record type via a regex `pattern`,
    and (b) document/enable the GS1 Application Identifiers a rule set accepts.
    """

    _verbose_name = "Barcode Rule"
    _name_field = "name"
    _order_by = ["sequence ASC", "name ASC"]

    rule_set = ManyToOne(
        "BarcodeRuleSet",
        related_name="rules",
        required=True,
        on_delete="CASCADE",
        description="Rule Set",
    )
    name = Char(max_length=255, required=True, description="Rule Name", translate=True)
    sequence = Integer(default=10, description="Sequence")
    rule_type = Selection(
        choices=[
            "Product",
            "Lot",
            "Serial",
            "Package",
            "Location",
            "Packaging",
            "Quantity",
            "Weight",
            "Expiry",
            "Date",
        ],
        required=True,
        description="Type",
        hint="What a barcode matching this rule identifies.",
    )
    encoding = Selection(
        choices=["Any", "EAN-13", "EAN-8", "UPC-A", "GS1-128", "Code-128", "QR", "DataMatrix"],
        default="Any",
        description="Encoding",
    )
    pattern = Char(
        max_length=255,
        description="Pattern",
        hint="Regex for plain/legacy barcodes. Leave empty when the rule is driven by a GS1 Application Identifier.",
    )
    gs1_ai = Char(
        max_length=8,
        description="GS1 AI",
        hint="GS1 Application Identifier, e.g. 01=GTIN, 10=lot, 21=serial, 310x=net weight, 17=expiry.",
    )
    active = Boolean(default=True, description="Active")
