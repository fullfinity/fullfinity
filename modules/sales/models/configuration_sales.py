# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class ConfigurationSales(Model):
    """Extends Configuration with sales-related settings."""

    __inherit__ = "Configuration"

    sale_invoice_policy = Selection(
        choices=["Ordered Quantities", "Delivered Quantities"],
        description="Invoicing Policy",
        hint="Default billing basis for new sales orders. An order can change it, and a product with its own invoicing policy overrides it for its lines.",
        company_scoped=True, groups=["sales_manager_group"],
        default="Ordered Quantities",
    )

    # A quotation's Commitment Date is derived from the products' own customer lead
    # times; this is the company-wide buffer added on top, so a business that always
    # wants a few days' slack states it once here instead of padding every product.
    sales_delivery_buffer_days = Integer(
        default=0,
        description="Delivery Buffer (days)",
        hint="Extra days added to the promised delivery date, on top of each product's own "
        "customer lead time. 0 promises the earliest date the products allow.",
        company_scoped=True, groups=["sales_manager_group"],
    )

    # Drawn as the target line on the Sales Overview's Revenue Trend and on the Home
    # dashboard's Monthly Revenue chart (its widget names this setting in `targetSetting`). Blank is a fact — "no target", no line — not zero.
    sale_monthly_target = Float(
        nullable=True,
        description="Monthly Sales Target",
        hint="Revenue the company aims for each month, in its own currency. Drawn as a target "
        "line on the Sales Overview's Revenue Trend chart and the Home dashboard's Monthly "
        "Revenue chart; leave blank for none.",
        company_scoped=True, groups=["sales_manager_group"],
    )

    # Feature toggle: exposes quote templates (the field on the sales order and
    # the Setup link). Stored globally in Params so view `visible_setting`
    # Q-expressions can read it. No module install — templates ship with sales.
    enable_quote_templates = Boolean(
        default=False,
        description="Quote Templates",
        hint="Let salespeople start a quotation from a pre-configured template of products, terms and validity",
        groups=["sales_manager_group"],
    )

    # Feature toggle: installs/uninstalls the standalone Promotions module (coupons, gift
    # cards, loyalty). `installs_app` mirrors the module's install state and the base
    # Configuration.action_save applies the install/uninstall centrally — no hand-rolled hook.
    enable_promotions = Boolean(
        installs_app="promotions",
        description="Coupons, Gift Cards & Loyalty",
        hint="Install the Promotions module across Sales, POS, and the online store",
        groups=["sales_manager_group"],
    )
