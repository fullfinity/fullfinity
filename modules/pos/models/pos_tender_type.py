# SPDX-License-Identifier: Apache-2.0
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
        choices=[
            "Cash",
            "Card",
            # The till DISPLAYS a dynamic QR and the customer scans it.
            "QR",
            # The CUSTOMER displays a code from their wallet and the till scans it — the
            # opposite handshake, and the dominant in-store flow wherever Alipay and WeChat
            # Pay are. A different flow, not a variation of "QR".
            "Customer QR",
            # Recorded at the till against a cheque number; banked later.
            "Cheque",
            "Customer Account",
            "Gift Card",
            "Loyalty",
            "Other",
        ],
        default="Cash",
        max_length=20,
        description="Kind",
    )
    journal = ManyToOne(
        "Journal",
        related_name="pos_tender_types",
        required=True,
        on_delete="RESTRICT",
        calculate="compute_journal",
        store=True,
        readonly=False,
        description="Journal",
        hint="Cash/Bank journal this tender's takings post to.",
        filter="Q(type__in=['Bank', 'Cash'])",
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
        filter="Q(provides__code='payments')",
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

    # Which journal a kind's takings belong in. Cash lands in the drawer; everything settled
    # electronically lands in the bank.
    _KIND_JOURNAL = {
        "Cash": "Cash",
        "Customer QR": "Bank",
        "Cheque": "Bank",
        "Card": "Bank",
        "QR": "Bank",
        "Gift Card": "Bank",
        "Loyalty": "Bank",
        "Customer Account": "Bank",
        "Other": ["Bank", "Cash"],
    }

    # Tenders that are NOT money received. Their journal says where money would land, but no
    # money lands: a gift card spends a liability the company already owes, loyalty points
    # are a discount granted, and an account tender is the customer owing the amount. Booked
    # through the journal they debited a bank account (the default journal of every kind
    # below), which overstated the bank, never relieved the gift-card liability the card's
    # sale had credited, and never charged the customer's receivable — a balanced entry with
    # the wrong accounts, so nothing ever raised.
    _KIND_CLOSE_ROLE = {
        "Loyalty": "sales_discount",
        "Customer Account": "accounts_receivable",
    }

    async def _close_account(self, register):
        """Seam: the account the shift close debits for this tender, and whether the line
        must name the sale's customer (a receivable is owed BY someone).

        Money tenders debit their journal's account. The non-money kinds above debit what
        they actually are; a gift card uses `PosRegister._gift_card_account`, the same
        account a gift card sold at this register is credited to. A module adding a
        non-money kind overrides this, calls ``super()`` for the rest.
        """
        if not self.is_cash and self.kind == "Gift Card":
            # The register's gift-card account — the SAME one a card sold here is credited
            # to, and (through the promotions bridge) the one a card spent on an order hits.
            return await register._gift_card_account(), False
        role = None if self.is_cash else self._KIND_CLOSE_ROLE.get(self.kind)
        if role is None:
            await self.fetch_related("journal", "journal__default_account")
            return (self.journal.default_account if self.journal else None), False
        account = await get_model("Account").resolve_role(role, company_id=register.company_id, required=True)
        return account, role == "accounts_receivable"

    async def _journal_for_kind(cls, kind, company_id=None):
        return await get_model("Journal").resolve_default(
            company_id or env_ctx.get().company_id, cls._KIND_JOURNAL.get(kind, ["Bank", "Cash"])
        )

    @Model.calculate("kind", "company")
    async def compute_journal(self):
        """The journal a tender's takings post to follows its kind, on every path.

        A tender created through the API, an import or code used to arrive with a required
        blank, and a form switched from Cash to Card kept a journal that was quietly WRONG
        rather than blank. Only a journal this model would itself have chosen is replaced: pick
        a Miscellaneous journal by hand and changing the kind leaves it alone — moving
        someone's takings because they corrected an unrelated field is not a convenience. A
        journal of another company is never kept.

        Compares journal TYPES with one `values()` read for the page rather than reading
        Journal records, which hydrates their non-stored overview chart (three queries each).
        """
        tenders = list(self)
        if not tenders:
            return
        journal_ids = {tender.journal_id for tender in tenders if tender.journal_id}
        current = {}
        if journal_ids:
            rows = await get_model("Journal").filter(id__in=journal_ids).values("id", "type", "company").all()
            current = {row["id"]: row for row in rows}
        auto_types = self._auto_assigned_types()
        resolved = {}
        for tender in tenders:
            if not tender.kind:
                tender.journal = tender.journal
                continue
            target = self._KIND_JOURNAL.get(tender.kind, ["Bank", "Cash"])
            targets = [target] if isinstance(target, str) else list(target)
            row = current.get(tender.journal_id)
            company_id = tender.company_id or env_ctx.get().company_id
            if row and row["company"] in (None, company_id) and (
                row["type"] in targets or row["type"] not in auto_types
            ):
                tender.journal = tender.journal          # right kind of journal, or a deliberate pick
                continue
            key = (company_id, tender.kind)
            if key not in resolved:
                resolved[key] = await self._journal_for_kind(tender.kind, company_id)
            tender.journal = resolved[key] or tender.journal

    def _auto_assigned_types(cls):
        """Every journal type this model assigns on its own, across all kinds."""
        types = set()
        for value in cls._KIND_JOURNAL.values():
            types.update([value] if isinstance(value, str) else value)
        return types

    # ------------------------------------------------------------------ register descriptor
    # How the register GROUPS and DRIVES each kind. The register ships as ONE compiled bundle,
    # so it cannot learn what a new kind means by reading its name — it used to branch on the
    # literal string ("Card" -> take it on the terminal), which meant a kind contributed by
    # another module matched none of the three groups and its button was never drawn at all.
    # No error, no warning, and the tender sitting configured in Setup. Now the server SAYS
    # which group and which flow, and the register renders whatever it is told.
    #
    # `flow` names an interaction the bundle actually implements — the set is CLOSED, because
    # a flow is code. The set of KINDS built on those flows is open, which is the whole point:
    #   amount   - take the amount showing on the keypad; no round trip (works offline)
    #   terminal - collect on a card-present terminal via the bound integration, poll status
    #   qr       - collect by dynamic QR, confirmed by webhook
    #   code     - prompt for a code, look up its balance, apply up to it (gift card)
    #   balance  - look up THIS customer's balance for the tender, apply up to it (loyalty)
    #   scan     - scan the CUSTOMER's code and charge it through the bound integration
    #   reference- take the keypad amount and record an identifier with it (a cheque number)
    #   account  - bill the whole amount to the customer's receivable, no payment taken
    _KIND_DESCRIPTORS = {
        "Cash": {"group": "cash", "flow": "amount", "icon": "Banknote"},
        "Card": {"group": "electronic", "flow": "terminal", "icon": "CreditCard"},
        "QR": {"group": "electronic", "flow": "qr", "icon": "QrCode"},
        "Customer QR": {"group": "electronic", "flow": "scan", "icon": "ScanLine"},
        "Cheque": {"group": "other", "flow": "reference", "icon": "ReceiptText"},
        "Gift Card": {"group": "other", "flow": "code", "icon": "Gift"},
        "Loyalty": {"group": "other", "flow": "balance", "icon": "Wallet"},
        "Customer Account": {"group": "other", "flow": "account", "icon": "Wallet"},
        # "Other" is any tender the shop records by hand — a voucher, a delivery app's
        # settlement. It was driven as an ACCOUNT tender, which refused it without a named
        # customer although nothing about it bills one (it posts to its own journal).
        "Other": {"group": "other", "flow": "amount", "icon": "Wallet"},
    }

    # Kinds settled through a payment provider. With none bound, the tender is a standalone
    # terminal the cashier runs by hand: driven as a terminal flow it could never be taken —
    # the register asked the server to charge a reader through a provider that does not
    # exist, and every press failed. Recorded as an amount, it is what the shop actually has.
    _PROVIDER_KINDS = ("Card", "QR", "Customer QR")

    # What an UNDESCRIBED kind gets. Deliberately the most conservative flow there is: it
    # renders, it records the amount on the keypad, it needs no customer and no connection,
    # and it cannot silently do something the module did not ask for. A tender that appears
    # and takes a payment is recoverable; one that vanishes is not.
    _DEFAULT_DESCRIPTOR = {"group": "other", "flow": "amount", "icon": "Wallet"}

    async def _ui_descriptor(cls, tender):
        """Seam: how the register should group, label and drive this tender.

        A module contributing a kind adds it in two places — the choices, and here:

            class PosTenderTypeCrypto(Model):
                __inherit__ = "PosTenderType"
                _selection_add = {"kind": ["Crypto"]}

                async def _ui_descriptor(cls, tender):
                    if tender.kind == "Crypto":
                        return {"group": "electronic", "flow": "terminal", "icon": "Bitcoin"}
                    return await super()._ui_descriptor(tender)

        `icon` is any lucide icon name — the register resolves unknown ones from the full
        registry, so a module is not limited to icons this repo happens to reference.

        Nothing else needs to change: the server never branches on `kind` (session close, GL
        posting and drawer reconciliation all key off `is_cash` and the bound `journal`), so
        a new kind posts and reconciles correctly the moment it exists.
        """
        # `is_cash` outranks the kind: it is what actually decides drawer, rounding and
        # reconciliation, so a tender counted as cash must also be TAKEN as cash. This is
        # also what preserves the old behaviour exactly — the register's cash column used to
        # be `is_cash || kind == "Cash"`.
        if tender.is_cash:
            return dict(cls._KIND_DESCRIPTORS["Cash"])
        descriptor = dict(cls._KIND_DESCRIPTORS.get(tender.kind, cls._DEFAULT_DESCRIPTOR))
        if tender.kind in cls._PROVIDER_KINDS and not tender.integration_id:
            descriptor["flow"] = "amount"
        return descriptor
