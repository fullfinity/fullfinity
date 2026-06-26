from fullfinity.engine.base import *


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
        hint="Source document reference",
    )
    transaction_type = Selection(
        choices=["Receipt", "Delivery", "Internal", "Adjustment", "Scrap", "Count"],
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
    )
    quantity_out = Float(
        default=0.0,
        precision="uom__rounding",
        description="Quantity Out",
        hint="Stock removed from this location",
    )
    quantity_change = Float(
        default=0.0,
        precision="uom__rounding",
        description="Net Change",
        calculate="compute_quantity_change",
        store=True,
    )
    running_balance = Float(
        default=0.0,
        precision="uom__rounding",
        description="Running Balance",
        hint="Balance after this transaction",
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
            record.quantity_change = (record.quantity_in or 0) - (record.quantity_out or 0)

    @Model.calculate("quantity_change", "unit_cost")
    async def compute_total_cost(self):
        """Total cost impact of this transaction."""
        for record in self:
            record.total_cost = abs(record.quantity_change or 0) * (record.unit_cost or 0)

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
    ):
        """
        Create a ledger entry and compute running balance.
        This is the preferred way to create ledger entries.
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

            # Compute running balance. Filter by lot: None means "no lot" (IS NULL),
            # not "any lot", so we must use lot__isnull when lot is None.
            if lot is None:
                lot_filter = {"lot__isnull": True}
            else:
                lot_filter = {"lot": lot}
            last_entry = (
                await cls.filter(
                    product=product,
                    location=location,
                    **lot_filter,
                )
                .order_by("transaction_date DESC", "id DESC")
                .first()
            )

            previous_balance = last_entry.running_balance if last_entry else 0
            net_change = (quantity_in or 0) - (quantity_out or 0)
            new_balance = previous_balance + net_change

            # UOM from caller (transaction), fallback to product UOM
            if not uom:
                await product.fetch_related("uom")
                uom = product.uom

            # Create the entry
            entry = await cls.create(
                transaction_date=datetime.now(),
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
            await transfer_move.transfer.fetch_related("name")
            reference = transfer_move.transfer.name

        entries = []
        qty = transfer_move.quantity or 0

        if transfer_move.location_from:
            entries.append(
                await cls.create_entry(
                    product=product,
                    location=transfer_move.location_from,
                    lot=transfer_move.lot,
                    quantity_out=qty,
                    transaction_type=transfer_move.move_type,
                    reference=reference,
                    unit_cost=transfer_move.unit_cost or 0,
                    transfer_move=transfer_move,
                    transfer=transfer_move.transfer,
                    uom=transfer_move.uom,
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
                    unit_cost=transfer_move.unit_cost or 0,
                    transfer_move=transfer_move,
                    transfer=transfer_move.transfer,
                    uom=transfer_move.uom,
                )
            )

        return entries

    async def update(cls, records, **vals):
        """Prevent modifications after creation."""
        raise UserError("Stock ledger entries cannot be modified. Create a new adjustment entry to correct errors.")

    async def delete(cls, records):
        """Override delete to prevent deletion."""
        raise UserError("Stock ledger entries cannot be deleted. They form an immutable audit trail.")
