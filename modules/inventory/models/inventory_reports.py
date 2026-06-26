from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from datetime import datetime, timedelta


class InventoryAgingReport(Model):
    """
    Inventory aging report.
    """

    _verbose_name = "Inventory Aging"
    _order_by = ["age_days DESC", "id DESC"]

    active = Boolean(default=True, description="Active")
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="aging_reports",
        description="Product",
        on_delete="SET NULL",
    )
    location = ManyToOne(
        "Location",
        related_name="aging_reports",
        description="Location",
        on_delete="SET NULL",
    )
    lot = ManyToOne(
        "Lot",
        related_name="aging_reports",
        description="Lot/Serial",
        on_delete="SET NULL",
    )
    owner = ManyToOne(
        "Contact",
        related_name="aging_reports_owner",
        description="Owner",
        on_delete="SET NULL",
    )
    package = ManyToOne(
        "Package",
        related_name="aging_reports_package",
        description="Package",
        on_delete="SET NULL",
    )
    quantity = Float(default=0.0, precision=3, description="Quantity")
    last_move_date = Datetime(description="Last Move Date")
    age_days = Integer(default=0, description="Age (Days)")
    company = ManyToOne(
        "Company",
        related_name="aging_reports",
        description="Company",
        on_delete="SET NULL",
    )

    async def rebuild(cls):
        """Rebuild aging report from stock levels and transfer moves."""
        # Use bulk_delete for efficient batch deletion instead of one-by-one
        await cls.filter().bulk_delete()

        env = env_ctx.get()
        StockLevel = get_model("StockLevel")
        TransferMove = get_model("TransferMove")

        stock_levels = (
            await StockLevel.filter(quantity__gt=0)
            .prefetch_related(
                "product_variant",
                "location",
                "lot",
                "owner",
                "package",
            )
            .all()
        )

        today = datetime.now().date()
        created = 0

        for stock_level in stock_levels:
            filters = {
                "product_variant": stock_level.product_variant,
            }
            if stock_level.lot:
                filters["lot"] = stock_level.lot

            move = (
                await TransferMove.filter(
                    (Q(location_from=stock_level.location) | Q(location_to=stock_level.location)),
                    **filters,
                )
                .order_by("move_date DESC", "id DESC")
                .first()
            )

            last_move_date = move.move_date if move else None
            age_days = 0
            if last_move_date:
                age_days = max(0, (today - last_move_date.date()).days)

            company = None
            if stock_level.location:
                await stock_level.location.fetch_related("warehouse")
                if stock_level.location.warehouse:
                    await stock_level.location.warehouse.fetch_related("company")
                    company = stock_level.location.warehouse.company

            await cls.create(
                product_variant=stock_level.product_variant,
                location=stock_level.location,
                lot=stock_level.lot,
                owner=stock_level.owner,
                package=stock_level.package,
                quantity=stock_level.quantity,
                last_move_date=last_move_date,
                age_days=age_days,
                company=company,
            )
            created += 1

        return created


class InventoryTurnoverReport(Model):
    """
    Inventory turnover report.
    """

    _verbose_name = "Inventory Turnover"
    _order_by = ["turnover_rate_90 DESC", "id DESC"]

    active = Boolean(default=True, description="Active")
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="turnover_reports",
        description="Product",
        on_delete="SET NULL",
    )
    location = ManyToOne(
        "Location",
        related_name="turnover_reports",
        description="Location",
        on_delete="SET NULL",
    )
    quantity_on_hand = Float(default=0.0, precision=3, description="On Hand")
    outgoing_30 = Float(default=0.0, precision=3, description="Outgoing (30d)")
    outgoing_90 = Float(default=0.0, precision=3, description="Outgoing (90d)")
    turnover_rate_90 = Float(
        default=0.0,
        precision=4,
        description="Turnover Rate (90d)",
        hint="Outgoing 90d / On Hand.",
    )
    company = ManyToOne(
        "Company",
        related_name="turnover_reports",
        description="Company",
        on_delete="SET NULL",
    )

    async def rebuild(cls):
        """Rebuild turnover report from transfer moves."""
        # Use bulk_delete for efficient batch deletion instead of one-by-one
        await cls.filter().bulk_delete()

        env = env_ctx.get()
        StockLevel = get_model("StockLevel")
        TransferMove = get_model("TransferMove")

        stock_levels = (
            await StockLevel.filter(quantity__gt=0)
            .prefetch_related(
                "product_variant",
                "location",
            )
            .all()
        )

        today = datetime.now()
        start_30 = today - timedelta(days=30)
        start_90 = today - timedelta(days=90)
        created = 0

        for stock_level in stock_levels:
            outgoing_30 = (
                await TransferMove.filter(
                    product_variant=stock_level.product_variant,
                    location_from=stock_level.location,
                    move_type="Delivery",
                    move_date__gte=start_30,
                ).sum("quantity")
                or 0
            )

            outgoing_90 = (
                await TransferMove.filter(
                    product_variant=stock_level.product_variant,
                    location_from=stock_level.location,
                    move_type="Delivery",
                    move_date__gte=start_90,
                ).sum("quantity")
                or 0
            )

            turnover = 0
            if stock_level.quantity and stock_level.quantity > 0:
                turnover = outgoing_90 / stock_level.quantity

            company = None
            if stock_level.location:
                await stock_level.location.fetch_related("warehouse")
                if stock_level.location.warehouse:
                    await stock_level.location.warehouse.fetch_related("company")
                    company = stock_level.location.warehouse.company

            await cls.create(
                product_variant=stock_level.product_variant,
                location=stock_level.location,
                quantity_on_hand=stock_level.quantity,
                outgoing_30=outgoing_30,
                outgoing_90=outgoing_90,
                turnover_rate_90=turnover,
                company=company,
            )
            created += 1

        return created


class InventoryDeadStockReport(Model):
    """
    Dead stock report for items with no movement for a threshold.
    """

    _verbose_name = "Dead Stock"
    _order_by = ["days_since_move DESC", "id DESC"]

    active = Boolean(default=True, description="Active")
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="dead_stock_reports",
        description="Product",
        on_delete="SET NULL",
    )
    location = ManyToOne(
        "Location",
        related_name="dead_stock_reports",
        description="Location",
        on_delete="SET NULL",
    )
    quantity = Float(default=0.0, precision=3, description="Quantity")
    last_move_date = Datetime(description="Last Move Date")
    days_since_move = Integer(default=0, description="Days Since Move")
    threshold_days = Integer(default=180, description="Threshold (Days)")
    company = ManyToOne(
        "Company",
        related_name="dead_stock_reports",
        description="Company",
        on_delete="SET NULL",
    )

    async def rebuild(cls, threshold_days=180):
        """Rebuild dead stock report from stock levels and transfer moves."""
        # Use bulk_delete for efficient batch deletion instead of one-by-one
        await cls.filter().bulk_delete()

        env = env_ctx.get()
        StockLevel = get_model("StockLevel")
        TransferMove = get_model("TransferMove")

        stock_levels = (
            await StockLevel.filter(quantity__gt=0)
            .prefetch_related(
                "product_variant",
                "location",
            )
            .all()
        )

        today = datetime.now().date()
        created = 0

        for stock_level in stock_levels:
            move = (
                await TransferMove.filter(
                    Q(product_variant=stock_level.product_variant)
                    & (Q(location_from=stock_level.location) | Q(location_to=stock_level.location))
                )
                .order_by("move_date DESC", "id DESC")
                .first()
            )

            last_move_date = move.move_date if move else None
            days_since_move = 0
            if last_move_date:
                days_since_move = max(0, (today - last_move_date.date()).days)

            if days_since_move < threshold_days:
                continue

            company = None
            if stock_level.location:
                await stock_level.location.fetch_related("warehouse")
                if stock_level.location.warehouse:
                    await stock_level.location.warehouse.fetch_related("company")
                    company = stock_level.location.warehouse.company

            await cls.create(
                product_variant=stock_level.product_variant,
                location=stock_level.location,
                quantity=stock_level.quantity,
                last_move_date=last_move_date,
                days_since_move=days_since_move,
                threshold_days=threshold_days,
                company=company,
            )
            created += 1

        return created
