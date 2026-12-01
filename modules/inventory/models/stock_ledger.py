# SPDX-License-Identifier: Apache-2.0
from contextvars import ContextVar

from fullfinity.engine.base import *

# Internal flag: the one sanctioned writer of an existing entry — re-threading the running
# balance behind a back-dated entry, and restating the cost a re-costed move was valued at.
# Nothing a person can do edits a ledger entry.
_ledger_rethread_ctx: ContextVar[bool] = ContextVar("_ledger_rethread_ctx", default=False)


class StockLedger(Model):
    """
    Immutable audit trail for all inventory transactions.
    Each record represents a change to stock quantity at a specific location.
    This model is write-once and cannot be modified or deleted.
    """

    _verbose_name = "Stock Ledger Entry"
    _name_field = "reference"
    _order_by = ["transaction_date DESC", "id DESC"]
    # Composite indexes for common query patterns
    _composite_indexes = [
        ("product", "location", "lot"),
        ("product", "location"),
        ("company", "transaction_date"),
    ]

    # Transaction identification
    transaction_date = Datetime(
        required=True,
        description="Transaction Date",
        index=True,
    )
    reference = Char(
        max_length=100,
        description="Reference",
        hint="Source reference",
    )
    transaction_type = Selection(
        # Same omission as TransferMove.move_type: a dropship is a real stock transaction
        # (Suppliers -> Customers) that simply never passes through our own locations, and
        # the ledger has to be able to record it or the transfer cannot be validated.
        choices=["Receipt", "Delivery", "Internal", "Adjustment", "Scrap", "Count", "Dropship"],
        required=True,
        max_length=20,
        description="Transaction Type",
    )

    # Product and lot
    product = ManyToOne(
        "Product",
        related_name="ledger_entries",
        required=True,
        description="Product",
        on_delete="RESTRICT",
    )
    uom = ManyToOne(
        "UoM",
        related_name="ledger_entries",
        description="Unit of Measure",
        on_delete="RESTRICT",
    )
    lot = ManyToOne(
        "Lot",
        related_name="ledger_entries",
        description="Lot/Serial",
        on_delete="RESTRICT",
    )

    # Location
    location = ManyToOne(
        "Location",
        related_name="ledger_entries",
        required=True,
        description="Location",
        on_delete="RESTRICT",
    )
    warehouse = ManyToOne(
        "Warehouse",
        related_name="ledger_entries",
        description="Warehouse",
        on_delete="RESTRICT",
    )

    # Company scoping for multi-company data isolation
    company = ManyToOne(
        "Company",
        related_name="ledger_entries",
        description="Company",
        related_field="location__warehouse__company",
        on_delete="RESTRICT",
    )
    currency = ManyToOne(
        "Currency",
        related_name="ledger_entries",
        description="Currency",
        default=lambda self: self.get_default_currency(),
        on_delete="RESTRICT",
    )

    # Quantities
    quantity_in = Float(
        default=0.0,
        precision="uom__rounding",
        description="Quantity In",
        hint="Stock received at this location",
        suffix_field="uom",
    )
    quantity_out = Float(
        default=0.0,
        precision="uom__rounding",
        description="Quantity Out",
        hint="Stock removed from this location",
        suffix_field="uom",
    )
    quantity_change = Float(
        default=0.0,
        precision="uom__rounding",
        description="Net Change",
        calculate="compute_quantity_change",
        store=True,
        suffix_field="uom",
    )
    running_balance = Float(
        default=0.0,
        precision="uom__rounding",
        description="Running Balance",
        hint="Balance after this transaction",
        suffix_field="uom",
    )

    # Cost tracking
    unit_cost = Monetary(
        default=0.0,
        description="Unit Cost",
        currency_field="currency",
    )
    total_cost = Monetary(
        default=0.0,
        description="Total Cost",
        currency_field="currency",
        calculate="compute_total_cost",
        store=True,
    )

    # Related documents
    transfer_move = ManyToOne(
        "TransferMove",
        related_name="ledger_entries",
        description="Transfer Move",
        on_delete="SET NULL",
    )
    transfer = ManyToOne(
        "Transfer",
        related_name="ledger_entries",
        description="Transfer",
        on_delete="SET NULL",
    )
    inventory_count = ManyToOne(
        "InventoryCount",
        related_name="ledger_entries",
        description="Inventory Count",
        on_delete="SET NULL",
    )
    scrap_order = ManyToOne(
        "ScrapOrder",
        related_name="ledger_entries",
        description="Scrap Order",
        on_delete="SET NULL",
    )

    # User tracking
    user = ManyToOne(
        "User",
        related_name="ledger_entries",
        description="Created By",
        on_delete="RESTRICT",
        filter="Q(groups__identifier='core_internal')",
    )
    note = Text(description="Notes")

    async def get_default_currency(self):
        """Get currency from company."""
        company = await get_user_company(self)
        if company:
            await company.fetch_related("currency")
            return company.currency
        return None

    @Model.calculate("quantity_in", "quantity_out")
    async def compute_quantity_change(self):
        """Net change = in - out."""
        for record in self:
            record.quantity_change = record.quantity_in - record.quantity_out

    @Model.calculate("quantity_change", "unit_cost")
    async def compute_total_cost(self):
        """Total cost impact of this transaction."""
        for record in self:
            record.total_cost = abs(record.quantity_change) * record.unit_cost

    async def create_entry(
        cls,
        product,
        location,
        quantity_in=0,
        quantity_out=0,
        transaction_type="Adjustment",
        reference=None,
        lot=None,
        unit_cost=0,
        transfer_move=None,
        transfer=None,
        inventory_count=None,
        scrap_order=None,
        note=None,
        uom=None,
        transaction_date=None,
    ):
        """
        Create a ledger entry and compute running balance.
        This is the preferred way to create ledger entries.

        ``transaction_date`` is when the stock actually moved (a move's effective date;
        now when omitted). The running balance is a balance in DATE order, so an entry dated
        behind later ones takes the balance as it stood then, and every later entry of the
        same series moves by its net change — the balance after each entry stays true.
        """
        from datetime import datetime
        from fullfinity.engine.context import env_ctx

        env = env_ctx.get()

        with elevate():
            # Get warehouse, company, and currency from location
            await location.fetch_related("warehouse")
            warehouse = location.warehouse
            company = None
            currency = None
            if warehouse:
                await warehouse.fetch_related("company")
                company = warehouse.company
                if company:
                    await company.fetch_related("currency")
                    currency = company.currency
            if currency is None:
                # A customer or vendor location belongs to no company, but the cost on its
                # side of a move is just as real — and it is the MOVE's cost, held in the
                # currency the move is valued in. Left blank, every receipt and delivery
                # wrote a counterpart entry whose cost had no currency at all.
                if transfer_move is not None:
                    await transfer_move.fetch_related("currency")
                    currency = transfer_move.currency
                if currency is None:
                    currency = await get_user_company_currency(cls)

            # Compute running balance. Filter by lot: None means "no lot" (IS NULL),
            # not "any lot", so we must use lot__isnull when lot is None.
            if lot is None:
                lot_filter = {"lot__isnull": True}
            else:
                lot_filter = {"lot": lot}
            when = transaction_date or utc_now()
            series = cls.filter(product=product, location=location, **lot_filter)
            last_entry = (
                await series.filter(transaction_date__lte=when)
                .order_by("transaction_date DESC", "id DESC")
                .first()
            )

            previous_balance = last_entry.running_balance if last_entry else 0
            net_change = (quantity_in or 0) - (quantity_out or 0)
            new_balance = previous_balance + net_change

            if net_change:
                # Entries dated after this one already counted a balance without it.
                later = await series.filter(transaction_date__gt=when).all()
                token = _ledger_rethread_ctx.set(True)
                try:
                    for entry in later:
                        await entry.update(running_balance=entry.running_balance + net_change)
                finally:
                    _ledger_rethread_ctx.reset(token)

            # UOM from caller (transaction), fallback to product UOM
            if not uom:
                await product.fetch_related("uom")
                uom = product.uom

            # Create the entry
            entry = await cls.create(
                transaction_date=when,
                reference=reference,
                transaction_type=transaction_type,
                product=product,
                uom=uom,
                lot=lot,
                location=location,
                warehouse=warehouse,
                company=company,
                currency=currency,
                quantity_in=quantity_in,
                quantity_out=quantity_out,
                running_balance=new_balance,
                unit_cost=unit_cost,
                transfer_move=transfer_move,
                transfer=transfer,
                inventory_count=inventory_count,
                scrap_order=scrap_order,
                user=env.user,
                note=note,
            )

            return entry

    async def create_for_transfer_move(cls, transfer_move):
        """Create ledger entries for a transfer move."""
        await transfer_move.fetch_related("product_variant", "location_from", "location_to", "lot", "transfer", "uom")
        if not transfer_move.product_variant:
            return []

        await transfer_move.product_variant.fetch_related("product")
        product = transfer_move.product_variant.product
        if not product:
            return []

        reference = transfer_move.origin
        if not reference and transfer_move.transfer:
            # transfer is already loaded (accessed in the condition above); name is a
            # scalar on it, so read it directly — it is not a prefetchable relation.
            reference = transfer_move.transfer.name

        entries = []
        qty = transfer_move.quantity

        if transfer_move.location_from:
            entries.append(
                await cls.create_entry(
                    product=product,
                    location=transfer_move.location_from,
                    lot=transfer_move.lot,
                    quantity_out=qty,
                    transaction_type=transfer_move.move_type,
                    reference=reference,
                    unit_cost=transfer_move.unit_cost,
                    transfer_move=transfer_move,
                    transfer=transfer_move.transfer,
                    uom=transfer_move.uom,
                    transaction_date=transfer_move.move_date,
                )
            )

        if transfer_move.location_to:
            entries.append(
                await cls.create_entry(
                    product=product,
                    location=transfer_move.location_to,
                    lot=transfer_move.lot,
                    quantity_in=qty,
                    transaction_type=transfer_move.move_type,
                    reference=reference,
                    unit_cost=transfer_move.unit_cost,
                    transfer_move=transfer_move,
                    transfer=transfer_move.transfer,
                    uom=transfer_move.uom,
                    transaction_date=transfer_move.move_date,
                )
            )

        return entries

    async def restate_move_cost(cls, transfer_move, unit_cost):
        """Carry a re-costed move's unit cost onto its ledger entries — the sanctioned edit a
        back-dated movement makes when it changes what a later move was valued at."""
        entries = await cls.filter(transfer_move=transfer_move.id).all()
        token = _ledger_rethread_ctx.set(True)
        try:
            for entry in entries:
                await entry.update(unit_cost=unit_cost)
        finally:
            _ledger_rethread_ctx.reset(token)

    async def update(cls, records, **vals):
        """Prevent modifications after creation."""
        if _ledger_rethread_ctx.get():
            return await super().update(records, **vals)
        raise UserError("Stock ledger entries cannot be modified. Create a new adjustment entry to correct errors.")

    async def delete(cls, records):
        """Override delete to prevent deletion."""
        raise UserError("Stock ledger entries cannot be deleted. They form an immutable audit trail.")
