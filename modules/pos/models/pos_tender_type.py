from fullfinity.engine.base import *


class PosTenderType(Model):
    """A way to pay at the register (cash, card, QR/account-to-account, gift card,
    customer account). Binds the tender to the `Journal` its takings post to.

    `kind` drives behaviour, not a provider: `is_cash` tenders count toward the
    cash drawer and rounding; Card/QR tenders are settled electronically through a
    bound `integration` (a `PaymentIntegration`) — a card-present terminal for Card,
    a dynamic QR confirmed by webhook for QR. The provider SDK lives in the
    integration; the register never imports it.

    The physical card **reader** is NOT here — it belongs to the till, so it lives
    on the register↔tender link (`FkPosRegisterTenderType.terminal_reference`). That
    way one shared "Card" tender can be used by many registers, each driving its own
    reader.
    """

    _verbose_name = "Tender Type"
    _name_field = "name"

    name = Char(max_length=100, required=True, description="Name")
    kind = Selection(
        choices=["Cash", "Card", "QR", "Customer Account", "Gift Card", "Loyalty", "Other"],
        default="Cash",
        max_length=20,
        description="Kind",
    )
    journal = ManyToOne(
        "Journal",
        related_name="pos_tender_types",
        required=True,
        on_delete="RESTRICT",
        description="Journal",
        hint="Cash/Bank journal this tender's takings post to.",
    )
    is_cash = Boolean(
        default=False,
        description="Counts as Cash",
        hint="Drawer tender — included in the cash count, reconciliation and rounding.",
    )
    integration = ManyToOne(
        "Integration",
        related_name="pos_tender_types_integration",
        on_delete="SET NULL",
        description="Payment Provider",
        hint="The payment integration that settles this tender electronically "
        "(card terminal for Card, dynamic QR for QR). Leave empty for manual tenders.",
    )
    company = ManyToOne(
        "Company",
        related_name="pos_tender_types",
        required=True,
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )
    active = Boolean(default=True, description="Active")
