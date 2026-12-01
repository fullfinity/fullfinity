# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationPos(Model):
    """Extends Configuration with point-of-sale settings."""

    __inherit__ = "Configuration"

    pos_return_window_days = Integer(
        default=15,
        description="Return Window (Days)",
        hint=(
            "How many days after a sale a POS refund is allowed. A completed sale older "
            "than this can't be refunded at the register. Set 0 for no limit."
        ),
        company_scoped=True, groups=["pos_manager_group"],
    )

    pos_require_customer = Boolean(
        default=False,
        description="Require Customer Selection",
        hint=(
            "Every sale must be rung up against a named customer. The register stops "
            "defaulting to Walk-in and offers no walk-in option, and a sale can't be paid "
            "until a customer is chosen. Turn on for B2B counters, trade desks, or anywhere "
            "each sale has to be attributable."
        ),
        company_scoped=True, groups=["pos_manager_group"],
    )

    pos_allow_on_account = Boolean(
        default=False,
        description="Allow On-Account Sales",
        hint=(
            "Show the 'On Account' option at payment — bill the whole sale to the customer as "
            "a posted invoice they pay later (per their payment terms), collecting no money at "
            "the till. Requires a customer. Turn on for B2B / credit customers."
        ),
        company_scoped=True, groups=["pos_manager_group"],
    )

    # Receipt content settings. The printed slip is a fixed appliance format; these are the
    # merchant-facing knobs on it. They flow to EVERY receipt renderer — the offline till
    # receipt (cached in ui_bootstrap), the emailed receipt, and the PDF reprint — so a change
    # here shows up identically everywhere. (Developer-authored receipt content goes on the
    # emailed/reprint PDF via pos_receipt_template inheritance, not here.)
    pos_receipt_footer = Text(
        description="Receipt Footer",
        hint=(
            "A custom message printed at the bottom of every receipt — a returns policy, a "
            "thank-you, a promo line. Blank shows the default thank-you message."
        ),
        company_scoped=True, groups=["pos_manager_group"],
    )

    pos_receipt_show_tax_id = Boolean(
        default=True,
        description="Show Tax ID on Receipt",
        hint="Print the company's tax/registration number in the receipt header.",
        company_scoped=True, groups=["pos_manager_group"],
    )

    pos_receipt_show_cashier = Boolean(
        default=True,
        description="Show Cashier on Receipt",
        hint="Print the cashier's name on the receipt.",
        company_scoped=True, groups=["pos_manager_group"],
    )

    pos_receipt_show_logo = Boolean(
        default=True,
        description="Show Logo on Receipt",
        hint=(
            "Print the company logo at the top of the receipt. Works on the browser, emailed, "
            "and PDF receipts, and on thermal printers (the logo is rasterized for them). "
            "Requires a company logo image; vector (SVG) logos can't be printed to thermal."
        ),
        company_scoped=True, groups=["pos_manager_group"],
    )
