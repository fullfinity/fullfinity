# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import UserError
from fullfinity.engine.utils import round_float
import secrets
import string










# Quantities are floats, so "did this reach a whole set?" needs a tolerance — otherwise
# three 1/3 kg lines add up to 0.9999999999999999 and the promotion silently misses.










class GiftCard(Model):
    """
    Stored value that pays for an order.

    A gift card is not a discount rule: it does not reduce a price, it settles part of
    what is owed — which is why it reaches an order as a tender rather than a deduction.
    Normally one is born by being SOLD (a product flagged `is_gift_card`, one card per
    unit at confirmation); creating one by hand is the exception, for a comp or a
    goodwill gesture.
    """

    _verbose_name = "Gift Card"
    _name_field = "code"
    _track = True
    _order_by = ["created_date DESC"]
    # Once a card is live it is money owed to whoever holds it: its code, value and currency
    # are what was sold and booked, so they no longer change (and the card is voided, not
    # deleted). What stays open is who holds it and how long it lasts — a gift handed on, an
    # expiry extended — plus the workflow itself: spending, refunding and reloading move the
    # state between Active and Depleted on a card that is already live.
    _controlled_edits = [{
        "rows": False,
        "id": "issued",
        "condition": "Q(state__in=['Active', 'Depleted', 'Expired', 'Cancelled'])",
        "exclusions": [
            "state", "active", "name", "recipient", "recipient_email", "recipient_message", "date_end",
        ],
        "message": "This gift card has been issued, so its code and value are fixed. Void it and issue a new card to change them.",
    }]

    # === Identity ===
    code = Char(
        max_length=50,
        description="Code",
        required=True,
        unique=True,
    )
    name = Char(
        max_length=255,
        description="Name",
        hint="Internal description",
    )
    active = Boolean(
        default=True,
        description="Active",
    )

    # === State ===
    state = Selection(
        choices=["Draft", "Active", "Depleted", "Expired", "Cancelled"],
        default="Active",
        description="Status",
    )

    # =========================================================================
    # BALANCE
    # =========================================================================

    initial_balance = Monetary(
        description="Initial Balance",
        default=0.0,
        currency_field="currency",
    )
    current_balance = Monetary(
        description="Current Balance",
        calculate="compute_current_balance",
        store=True,
        currency_field="currency",
    )

    # Gift card ownership
    purchaser = ManyToOne(
        "Contact",
        related_name="purchased_gift_cards",
        description="Purchased By",
        on_delete="SET NULL",
        filter="Q(is_customer=True) & Q(entity_type__neq='Address')",
    )
    recipient = ManyToOne(
        "Contact",
        related_name="received_gift_cards",
        description="Recipient",
        on_delete="SET NULL",
        hint="Person who can spend this card (optional)",
    )
    # Whose card this is, in one field — because "the recipient" and "the buyer" are
    # the same person for every card sold through the shop (the order path fills in
    # `purchaser` and leaves `recipient` blank), and a different person only when
    # someone deliberately names one. The portal scopes on this: `recipient` alone
    # would show a self-bought card to nobody, `purchaser` alone would show a gift to
    # the person who gave it away rather than the person holding it.
    holder = ManyToOne(
        "Contact",
        related_name="held_gift_cards",
        on_delete="SET NULL",
        store=True,
        calculate="compute_holder",
        description="Held By",
        hint="Who can spend this card — the recipient when one is named, otherwise the buyer",
    )
    recipient_email = Char(
        max_length=255,
        description="Recipient Email",
    )
    recipient_message = Text(
        description="Gift Message",
    )

    # Where the card came from — said outright, so an order, the portal and the books can name
    # a card by what it IS (a customer who only spent points should not read "Gift Cards"
    # on their quote) without reading its code's prefix.
    source = Selection(
        choices=["Sold", "Issued", "Loyalty Redemption"],
        default="Issued",
        description="Origin",
        hint="Sold as a product, issued by hand (a comp or goodwill gesture), or minted from a customer's loyalty points",
    )
    redeemed_points = Float(
        nullable=True,
        description="Points Redeemed",
        hint="The loyalty points this store credit was minted from",
    )

    # Source (for gift cards generated from orders)
    source_order = ManyToOne(
        "SaleOrder",
        related_name="generated_gift_cards",
        description="Source Order",
        on_delete="SET NULL",
    )
    source_line = ManyToOne(
        "SaleOrderLine",
        related_name="generated_gift_cards",
        description="Source Line",
        on_delete="SET NULL",
    )

    # =========================================================================
    # COMMON FIELDS
    # =========================================================================

    currency = ManyToOne(
        "Currency",
        related_name="gift_cards",
        description="Currency",
        # Required, and the card's own company's currency unless stated. A blank one did
        # more than render the balance as a bare number: redemption checks the card's
        # currency against the order's only when the card HAS one, so a blank card could
        # be spent at face value against an order in any currency.
        required=True,
        default=lambda self: get_company_currency(self),
        on_delete="RESTRICT",
    )

    # Restrictions
    # Validity Period
    date_start = Date(
        description="Start Date",
    )
    date_end = Date(
        description="End Date",
        hint="Card can no longer be spent after this date",
    )

    # Tracking
    transaction_count = Integer(
        description="Transactions",
        aggregate=Count("transactions"),
        store=True,
    )

    # Relations
    transactions = OneToMany(
        "GiftCardTransaction",
        related_name="gift_card",
        description="Transactions",
    )

    # Dates
    created_date = Datetime(
        description="Created",
        default=lambda self: utc_now(),
    )
    activated_date = Datetime(
        description="Activated",
    )

    # Company
    company = ManyToOne(
        "Company",
        related_name="gift_cards",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        required=True,
    )

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================


    @Model.calculate("transactions", "transactions__amount", "initial_balance", "currency")
    async def compute_current_balance(self):
        """Compute current balance from transactions (gift cards only)."""
        for record in self:

            balance = record.initial_balance
            for tx in record.transactions or []:
                balance += tx.amount

            rounding = record.currency.rounding if record.currency else 0.01
            record.current_balance = round_float(balance, rounding=rounding)

    # =========================================================================
    # VALIDATION
    # =========================================================================





    async def is_valid(self, contact=None, amount: float = None) -> tuple[bool, str]:
        """Can this card be presented right now, for this amount?

        A gift card is stored value, so "valid" means it is live, still in date, held by
        whoever is presenting it, and has the balance to cover what is being asked of it.
        There are no usage limits or product scopes here — those belong to a discount
        rule, which this is not.
        """
        if self.state == "Draft":
            return False, t("This gift card has not been activated.")
        if self.state == "Depleted":
            return False, t("This gift card has no remaining balance.")
        if self.state == "Expired":
            return False, t("This gift card has expired.")
        if self.state == "Cancelled":
            return False, t("This gift card has been cancelled.")
        if not self.active:
            return False, t("This gift card is no longer active.")

        today = await company_today(self.company_id)
        if self.date_start and today < self.date_start:
            return False, t("This gift card is not yet valid.")
        if self.date_end and today > self.date_end:
            return False, t("This gift card has expired.")

        # A card issued to someone is theirs to spend.
        if self.recipient and contact:
            await self.fetch_related("recipient")
            if self.recipient.id != contact.id:
                return False, t("This gift card belongs to another customer.")

        if amount and amount > 0:
            if (self.current_balance) < amount:
                return False, t("Insufficient balance. Available: {balance}", balance=self.current_balance)

        return True, ""



    # =========================================================================
    # NAVIGATION
    # =========================================================================

    async def action_view_transactions(self):
        """Open this gift card's balance history — the log behind the Transactions chip."""
        await self.fetch_related("transactions")
        transaction_ids = [transaction.id for transaction in (self.transactions or [])]
        if not transaction_ids:
            raise UserError(t("This gift card has no transactions yet."))
        # One record opens AS that record — a count that reads "1" should not hand
        # back a one-row list to click through. Same rule as the Deliveries,
        # Purchases and Invoices buttons.
        if len(transaction_ids) == 1:
            return await get_action(
                model="GiftCardTransaction", record_id=transaction_ids[0]
            )
        return await get_action(
            identifier="gift_card_transaction_action",
            global_filter=f"Q(id__in={transaction_ids})",
        )


    # =========================================================================
    # GIFT CARD METHODS
    # =========================================================================

    async def get_usable_amount(self, order_total: float) -> float:
        """Get the amount that can be used from this gift card."""

        if self.state != "Active":
            return 0.0

        if self.date_end and await company_today(self.company_id) > self.date_end:
            return 0.0

        return min(self.current_balance, order_total)

    # =========================================================================
    # ACTIONS
    # =========================================================================

    @Model.method
    async def action_activate(cls, records):
        """Activate the card so it can be spent."""
        for record in records:
            if record.state not in ["Draft"]:
                raise UserError(t("Only draft gift cards can be activated."))

        await cls.update(records, state="Active", activated_date=utc_now())

    @Model.method
    async def action_cancel(cls, records):
        """Void the card."""
        for record in records:
            if record.state not in ["Draft", "Active"]:
                raise UserError(t("Only draft or active gift cards can be voided."))

        await cls.update(records, state="Cancelled")

    async def use_balance(self, amount: float, order=None, description: str = None):
        """Spend `amount` from this card (a Usage transaction).

        An instance method, called on the one card being spent. It was declared
        `(cls, records, amount, …)`, which the engine dispatches as a records method that
        receives keyword arguments only through `**kwargs` — so `amount` never arrived and
        confirming ANY sales order with a gift card applied raised a TypeError.
        """
        record = self

        is_valid, error = await record.is_valid(amount=amount)
        if not is_valid:
            raise UserError(error)

        env = env_ctx.get()
        CouponTransaction = get_model("GiftCardTransaction")

        await record.fetch_related("company")
        await CouponTransaction.create(
            gift_card=record,
            transaction_type="Usage",
            amount=-abs(amount),
            order=order,
            description=description or f"Used on order {order.name if order else ''}",
            company=record.company,
        )

    async def restore_balance(self, amount: float, order=None, description: str = None):
        """Put `amount` back on this card — the reverse of `use_balance` (a Refund
        transaction). A card that the spend had emptied is usable again."""
        await self.fetch_related("company")
        await get_model("GiftCardTransaction").create(
            gift_card=self,
            transaction_type="Refund",
            amount=abs(amount),
            order=order,
            description=description,
            company=self.company,
        )
        if self.state == "Depleted":
            await type(self).update([self], state="Active")

    @Model.method
    async def reload_balance(cls, records, **kwargs):
        """Add balance to gift card."""
        amount = kwargs.get("amount", 0)
        description = kwargs.get("description")
        record = records[0]

        if record.state not in ["Active", "Depleted"]:
            raise UserError("Can only reload active or depleted gift cards.")

        env = env_ctx.get()
        CouponTransaction = get_model("GiftCardTransaction")

        await record.fetch_related("company")
        await CouponTransaction.create(
            gift_card=record,
            transaction_type="Reload",
            amount=abs(amount),
            description=description or "Balance reload",
            company=record.company,
        )

        if record.state == "Depleted":
            await cls.update([record], state="Active")

    async def sync_depleted_state(self):
        """Write the Active -> Depleted transition a spent balance implies.

        `state` is a stored WORKFLOW field, not a computed one — Draft, Expired and
        Cancelled are all set by hand — so the balance compute cannot own it. Assigning it
        from inside `compute_current_balance` looked like it worked and did not: a compute
        persists the fields it is declared to compute, so the new state lived in memory and
        the card came back Active with nothing left on it. The operation that moves the
        balance writes the transition instead, which is what `reload_balance` already does
        for the way back.
        """
        if self.state != "Active":
            return
        if (self.current_balance) > 0:
            return
        await type(self).update([self], state="Depleted")

    # =========================================================================
    # CODE GENERATION
    # =========================================================================

    @Model.calculate("recipient", "purchaser")
    async def compute_holder(self):
        for record in self:
            record.holder = record.recipient or record.purchaser

    async def generate_unique_code(cls, prefix: str = "GC-") -> str:
        """A fresh card number, in the GC-XXXX-XXXX-XXXX form people read aloud.

        The alphabet drops 0/O and 1/I: these get typed off a printed card or read down
        a phone, where those pairs are the ones that get mistaken for each other.
        """
        chars = string.ascii_uppercase + string.digits
        chars = chars.replace("0", "").replace("O", "").replace("I", "").replace("1", "")

        while True:
            raw = "".join(secrets.choice(chars) for _ in range(12))
            code = prefix + "-".join(raw[i : i + 4] for i in range(0, len(raw), 4))
            if not await cls.filter(code=code).first():
                return code

    # =========================================================================
    # ACCOUNTING — one answer, asked by every channel that sells or spends a card
    # =========================================================================

    async def sells_a_card(cls, variant) -> bool:
        """Whether a line selling `variant` sells a gift card — THE one answer.

        Every consequence follows from it, wherever the card is sold: the line is untaxed
        (`TaxRule.line_taxes`), it is booked to `liability_account` rather than revenue, and
        a card is minted per unit. A variant id or record; None sells nothing."""
        if variant is None:
            return False
        if isinstance(variant, (int, str)):
            variant = await get_model("ProductVariant").filter(id=variant).first()
            if variant is None:
                return False
        await variant.fetch_related("product")
        return bool(variant.product and variant.product.is_gift_card)

    async def liability_account(cls, company_id):
        """The account a company's gift cards are owed on.

        A card sold is money held for the customer, not revenue; a card spent settles that
        debt. Selling at the register, selling on an order, spending at the register and
        spending on an order all ask THIS, so the credit and the debit always meet on one
        account — the `gift_card_liability` Key Account."""
        return await get_model("Account").resolve_role(
            "gift_card_liability", company_id=company_id, required=True
        )

    async def redemption_journal(cls, company_id):
        """The book a gift card spent on an order is recorded in, as a customer payment.

        Identified by its ACCOUNT, not by a name or a setting: the company's cash-type
        journal whose account is `liability_account`. So it cannot drift from the one
        answer — remap the Key Account and the next redemption finds (or opens) the journal
        on the new account. Created on first use, like the outstanding-receipts account,
        because a fresh company should be able to take a gift card without a setup step.
        """
        account = await cls.liability_account(company_id)
        Journal = get_model("Journal")
        journal = await Journal.filter(company=company_id, type="Cash", default_account=account.id).first()
        if journal:
            return journal
        # A trusted consequence of spending a card (the salesperson holds no accounting
        # setup rights), so the one-time journal and its entry series are created elevated.
        with elevate():
            # Its entries number like any cash book's: same kind of series as the company's.
            template = await Journal.resolve_default(company_id, "Cash")
            await template.fetch_related("numbering_sequence")
            sequence = await get_model("Sequence").create(
                name=t("Gift Cards"),
                identifier=f"gift_card_journal_seq_{company_id}",
                model=template.numbering_sequence.model_id,
                prefix="GCJ-",
            )
            return (await Journal.create(
                name=t("Gift Cards"),
                type="Cash",
                company=company_id,
                numbering_sequence=sequence[0].id,
                default_account=account.id,
                # A payment posts to this when the company uses the outstanding-funds flow.
                # There is nothing in transit — the card's value was already held — so both
                # sides are the liability.
                payment_debit_account=account.id,
                payment_credit_account=account.id,
            ))[0]

    def unit_values(cls, total, quantity, rounding=0.01):
        """A line selling `quantity` gift cards for `total` → one value per card.

        One card per unit, each worth one unit's share, the last absorbing the rounding so
        the cards add up to exactly what was paid. 2 × 50 is two 50 cards, not two 100s.
        """
        units = max(1, int(round(quantity or 1)))
        share = round_float(total / units, rounding=rounding)
        values = [share] * units
        values[-1] = round_float(total - share * (units - 1), rounding=rounding)
        return values

    async def create_gift_card_from_order_line(
        cls, line, amount, recipient_email: str = None, recipient_message: str = None
    ):
        """Mint ONE card of `amount` for a gift-card product sold on an order line.

        The caller decides the value (see `unit_values`): this used to take the whole line's
        subtotal and was called once per unit, so 2 × 50 minted two cards of 100.
        """
        await line.fetch_related("order", "order__contact", "order__company", "order__currency")

        code = await cls.generate_unique_code()

        gift_card = await cls.create(
            code=code,
            name=f"Gift Card - {line.order.name}",
            initial_balance=amount,
            currency=line.order.currency,
            purchaser=line.order.contact,
            recipient_email=recipient_email,
            recipient_message=recipient_message,
            source_order=line.order,
            source_line=line,
            source="Sold",
            company=line.order.company,
            state="Active",
            activated_date=utc_now(),
        )

        return gift_card




class GiftCardTransaction(Model):
    """One movement on a card's balance — a load, a spend, a refund, an adjustment."""

    _verbose_name = "Gift Card Transaction"
    _name_field = "description"
    _order_by = ["created_date DESC"]

    gift_card = ManyToOne(
        "GiftCard",
        related_name="transactions",
        required=True,
        on_delete="CASCADE",
        description="Gift Card",
    )
    transaction_type = Selection(
        choices=["Initial", "Usage", "Reload", "Refund", "Adjustment", "Expiry"],
        default="Usage",
        description="Type",
        required=True,
    )
    amount = Monetary(
        description="Amount",
        required=True,
        hint="Positive for credits, negative for debits",
        currency_field="currency",
    )
    # Currency the transaction is expressed in — the gift card's.
    currency = ManyToOne(
        "Currency",
        related_name="gift_card_transactions_currency",
        description="Currency",
        related_field="gift_card__currency",
        store=False,
        on_delete="SET NULL",
    )
    order = ManyToOne(
        "SaleOrder",
        related_name="gift_card_transactions",
        description="Order",
        on_delete="SET NULL",
    )
    description = Char(
        max_length=255,
        description="Description",
    )
    created_date = Datetime(
        description="Date",
        default=lambda self: utc_now(),
        required=True,
    )
    company = ManyToOne(
        "Company",
        related_name="gift_card_transactions",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        required=True,
    )

    async def create(cls, records):
        """A transaction moves the balance, so it also settles the card's state.

        Depletion is a consequence of this write and is written by it — see
        `GiftCard.sync_depleted_state` for why it cannot ride along inside the balance
        compute.
        """
        result = await super().create(records)

        cards = {}
        for transaction in result:
            await transaction.fetch_related("gift_card")
            if transaction.gift_card is not None:
                cards[transaction.gift_card.id] = transaction.gift_card
        for card in cards.values():
            await card.sync_depleted_state()

        return result
