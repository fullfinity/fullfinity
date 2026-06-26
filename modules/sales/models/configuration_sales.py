from fullfinity.engine.base import *


class ConfigurationSales(Model):
    """Extends Configuration with sales-related settings."""

    __inherit__ = "Configuration"

    sale_invoice_policy = Selection(
        choices=["Ordered Quantities", "Delivered Quantities"],
        description="Invoicing Policy",
        hint="Controls how invoice quantities are determined on sales orders",
        company_scoped=True,
        default="Ordered Quantities",
    )
