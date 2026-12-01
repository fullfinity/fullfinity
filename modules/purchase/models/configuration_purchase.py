# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationPurchase(Model):
    """Extends Configuration with purchase-related settings."""

    __inherit__ = "Configuration"

    # Billing policy
    purchase_bill_policy = Selection(
        choices=["Ordered Quantities", "Received Quantities"],
        description="Purchase Billing Policy",
        hint="Default billing basis for new purchase orders. An order can change it, and a product with its own billing policy overrides it for its lines.",
        company_scoped=True, groups=["purchase_manager_group"],
        default="Ordered Quantities",
    )

    # A purchase order's Expected Date is derived from the vendor's own lead time on
    # the ordered products; this is the company-wide buffer added on top, for a
    # business that would rather plan on the vendor being a few days late.
    purchase_receipt_buffer_days = Integer(
        default=0,
        description="Receipt Buffer (days)",
        hint="Extra days added to the expected receipt date, on top of the vendor's own "
        "lead time. 0 expects delivery exactly on the vendor's quoted lead time.",
        company_scoped=True, groups=["purchase_manager_group"],
    )

    # What a confirmed purchase order teaches the vendor price list. Adding a vendor the
    # first time they are bought from is the useful default; overwriting the agreed price
    # with whatever the last order paid is opt-in, because one promotional order would
    # otherwise reprice every one after it.
    purchase_vendor_price_learning = Selection(
        choices=["Off", "Add New Vendors", "Add and Update Prices"],
        default="Add New Vendors",
        description="Learn Vendor Prices",
        hint="What confirming a purchase order records in the product's vendor prices.",
        company_scoped=True, groups=["purchase_manager_group"],
    )

    # Default terms and conditions for purchase orders
    purchase_terms_conditions = Text(
        description="Default Purchase Terms & Conditions",
        hint="Default terms and conditions displayed on printed purchase orders",
        company_scoped=True, groups=["purchase_manager_group"],
    )

    # Dropshipping needs no toggle: it is delivered by the `sale_purchase` bridge, which is
    # `implicit: true` and auto-installs whenever both Sales and Purchase are present. Whether a
    # given PO is a dropship is a per-order/route decision (operation type "Dropship"), not a
    # company-wide switch. A toggle here would only install/uninstall an already-implicit bridge
    # — the "implicit XOR toggle" conflict — which is exactly what uninstalled sale_purchase on
    # the first settings save. So there is deliberately no dropship field or action_save override.

    # Purchase requisitions (internal purchase requests routed for approval before
    # ordering). Off by default — most companies raise a PO/RFQ directly. Global (not
    # company-scoped) so it can gate the Requisitions menu via visible_setting.
    purchase_use_requisitions = Boolean(
        default=False,
        description="Purchase Requisitions",
        hint="Enable internal purchase requests that are approved and then turned into "
        "purchase orders. Leave off to order directly via RFQ/PO.",
        groups=["purchase_manager_group"],
    )
