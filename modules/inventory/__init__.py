from fullfinity.engine.base import *
from datetime import datetime, timedelta


async def post_install():
    """Create default warehouse for each existing company that doesn't have one."""
    env = env_ctx.get()
    Company = get_model("Company")
    Warehouse = get_model("Warehouse")

    # Create default warehouse for each company that doesn't have one
    # Note: Warehouse.create() automatically creates locations and operation templates
    companies = await Company.filter().all()
    for company in companies:
        existing = await Warehouse.filter(company__id__eq=company.id).first()
        if not existing:
            await Warehouse.create(
                name=f"{company.name} Warehouse",
                code="WH",
                company=company,
            )

    # Create demo data if demo mode is enabled
    from fullfinity.engine.middleware import get_param

    try:
        demo = await get_param("demo")
    except Exception:
        return
    if demo != "true":
        return

    await _create_demo_inventory()


async def _create_demo_inventory():
    """Create opening stock via adjustment moves and transfers for demo."""
    TransferMove = get_model("TransferMove")
    Transfer = get_model("Transfer")
    TransferPlan = get_model("TransferPlan")
    TransferType = get_model("TransferType")
    Warehouse = get_model("Warehouse")
    ProductVariant = get_model("ProductVariant")
    Location = get_model("Location")
    Contact = get_model("Contact")
    Lot = get_model("Lot")
    Product = get_model("Product")
    UoM = get_model("UoM")
    uom_unit = await UoM.filter(identifier="uom_unit").first()

    # Get demo warehouses
    warehouse = await Warehouse.filter(identifier="demo_warehouse_main").first()
    if not warehouse:
        return
    await warehouse.fetch_related("location_stock")
    stock_loc = warehouse.location_stock
    if not stock_loc:
        return

    east_warehouse = await Warehouse.filter(identifier="demo_warehouse_east").first()
    if east_warehouse:
        await east_warehouse.fetch_related("location_stock")

    # ── Set tracking on demo products (idempotent) ──
    ultrabook_product = await Product.filter(identifier="demo_product_ultrabook").first()
    if ultrabook_product and ultrabook_product.tracking != "Serial":
        await ultrabook_product.update(tracking="Serial")

    toner_product = await Product.filter(identifier="demo_product_toner_cartridge").first()
    if toner_product and toner_product.tracking != "Lot":
        await toner_product.update(tracking="Lot")

    # Skip if demo data already exists
    existing = await TransferMove.filter(origin="DEMO-OPENING").first()
    if existing:
        return

    # Helper to look up variants and contacts
    variant_cache = {}
    contact_cache = {}

    async def get_variant(identifier):
        if identifier not in variant_cache:
            variant_cache[identifier] = await ProductVariant.filter(identifier=identifier).first()
        return variant_cache[identifier]

    async def get_contact(identifier):
        if identifier not in contact_cache:
            contact_cache[identifier] = await Contact.filter(identifier=identifier).first()
        return contact_cache[identifier]

    # ── Create lot/serial records for tracked products ──
    today = datetime.now().date()

    # Lot batches for UltraPrint Toner Cartridge (3 batches across receipts)
    toner_lot_a = await Lot.create(
        name="TON-2024-A",
        product=toner_product,
        lot_type="Lot",
        manufacturing_date=today - timedelta(days=120),
        expiration_date=today + timedelta(days=245),
        alert_date=today + timedelta(days=215),
    )
    toner_lot_b = await Lot.create(
        name="TON-2024-B",
        product=toner_product,
        lot_type="Lot",
        manufacturing_date=today - timedelta(days=60),
        expiration_date=today + timedelta(days=365),
        alert_date=today + timedelta(days=335),
    )
    toner_lot_c = await Lot.create(
        name="TON-2025-A",
        product=toner_product,
        lot_type="Lot",
        manufacturing_date=today,
        expiration_date=today + timedelta(days=548),
        alert_date=today + timedelta(days=518),
    )

    # Serial numbers for Volta Ultrabook 15:
    # SN-LPT-0001..0060 for opening stock, SN-LPT-0061..0080 for validated receipt r2
    ultrabook_serials = []
    if ultrabook_product:
        for i in range(1, 81):
            serial = await Lot.create(
                name=f"SN-LPT-{i:04d}",
                product=ultrabook_product,
                lot_type="Serial",
            )
            ultrabook_serials.append(serial)

    # ──────────────────────────────────────────────────────────────────
    # OPENING STOCK: Adjustment moves to initialize inventory
    # ──────────────────────────────────────────────────────────────────
    opening_stock = [
        ("demo_variant_standing_desk", 80),
        ("demo_variant_ergo_chair", 50),
        ("demo_variant_glass_board", 30),
        # ultrabook: handled separately below (serial tracking)
        ("demo_variant_widescreen", 100),
        ("demo_variant_mech_keyboard", 60),
        ("demo_variant_precision_mouse", 60),
        ("demo_variant_usbc_cable", 150),
        ("demo_variant_docking_station", 60),
        ("demo_variant_copy_paper", 200),
        ("demo_variant_fineline_pen", 100),
        # toner_cartridge: handled separately below (lot tracking)
        ("demo_variant_shipping_box_large", 300),
        ("demo_variant_first_aid_kit", 20),
        ("demo_variant_safety_glasses", 40),
    ]
    for ident, qty in opening_stock:
        variant = await get_variant(ident)
        if variant:
            await TransferMove.record(
                product_variant=variant,
                quantity=qty,
                dest_location=stock_loc,
                move_type="Adjustment",
                origin="DEMO-OPENING",
            )

    # Opening stock for serial-tracked Volta Ultrabook 15 (60 units, 1 per serial)
    ultrabook_variant = await get_variant("demo_variant_ultrabook")
    if ultrabook_variant and ultrabook_serials:
        for serial in ultrabook_serials[:60]:
            await TransferMove.record(
                product_variant=ultrabook_variant,
                quantity=1,
                dest_location=stock_loc,
                move_type="Adjustment",
                origin="DEMO-OPENING",
                lot=serial,
            )

    # Opening stock for lot-tracked UltraPrint Toner Cartridge (30 + 20 = 50 total)
    toner_variant = await get_variant("demo_variant_toner_cartridge")
    if toner_variant:
        await TransferMove.record(
            product_variant=toner_variant,
            quantity=30,
            dest_location=stock_loc,
            move_type="Adjustment",
            origin="DEMO-OPENING",
            lot=toner_lot_a,
        )
        await TransferMove.record(
            product_variant=toner_variant,
            quantity=20,
            dest_location=stock_loc,
            move_type="Adjustment",
            origin="DEMO-OPENING",
            lot=toner_lot_b,
        )

    # Look up transfer types and virtual locations
    supplier_loc = await Location.filter(location_type="Supplier").first()
    customer_loc = await Location.filter(location_type="Customer").first()
    receipt_type = await TransferType.filter(code=f"{warehouse.code}-IN", warehouse__id__eq=warehouse.id).first()
    delivery_type = await TransferType.filter(code=f"{warehouse.code}-OUT", warehouse__id__eq=warehouse.id).first()
    internal_type = await TransferType.filter(code=f"{warehouse.code}-INT", warehouse__id__eq=warehouse.id).first()

    # Helper to create a transfer with plans.
    # lines: list of (identifier, qty) or (identifier, qty, lot)
    async def make_transfer(transfer_type, src, dest, contact_ident, lines, days_offset, origin, wh=None):
        contact = await get_contact(contact_ident) if contact_ident else None
        transfer = await Transfer.create(
            transfer_type=transfer_type,
            warehouse=wh or warehouse,
            source_location=src,
            dest_location=dest,
            contact=contact,
            scheduled_date=datetime.now() + timedelta(days=days_offset),
            origin=origin,
        )
        for item in lines:
            ident, qty = item[0], item[1]
            lot = item[2] if len(item) > 2 else None
            variant = await get_variant(ident)
            if variant:
                await TransferPlan.create(
                    transfer=transfer, product_variant=variant, quantity=qty, uom=uom_unit, lot=lot
                )
        return transfer

    # Helper to validate: set done_qty = planned_qty for all lines, then validate.
    async def validate_transfer(transfer):
        await transfer.fetch_related("lines")
        for line in transfer.lines or []:
            updates = {}
            if (line.done_qty or 0) < (line.planned_qty or 0):
                updates["done_qty"] = line.planned_qty
            if not line._data.get("lot_id"):
                await line.fetch_related("transfer_plan")
                if line.transfer_plan:
                    await line.transfer_plan.fetch_related("lot")
                    if line.transfer_plan.lot:
                        updates["lot"] = line.transfer_plan.lot
            if updates:
                await line.update(**updates)
        await transfer.with_ctx(skip_validate_wizard=True).action_validate()

    # ══════════════════════════════════════════════════════════════════
    # COMPLETED RECEIPTS (validated)
    # ══════════════════════════════════════════════════════════════════

    if receipt_type and supplier_loc:
        # Receipt 1: Ironbark Supply — furniture received 5 days ago
        r1 = await make_transfer(
            receipt_type,
            supplier_loc,
            stock_loc,
            "demo_vendor_ironbark_supply",
            [
                ("demo_variant_standing_desk", 30),
                ("demo_variant_ergo_chair", 20),
                ("demo_variant_glass_board", 15),
            ],
            -5,
            "PO-DEMO-001",
        )
        await r1.action_confirm()
        await validate_transfer(r1)

        # Receipt 2: NexGen Tech — electronics received 3 days ago
        # Ultrabooks each get their own serial number (SN-LPT-0061..SN-LPT-0080)
        ultrabook_r2_lines = (
            [("demo_variant_ultrabook", 1, ultrabook_serials[60 + i]) for i in range(20)]
            if ultrabook_serials
            else [("demo_variant_ultrabook", 20)]
        )
        r2 = await make_transfer(
            receipt_type,
            supplier_loc,
            stock_loc,
            "demo_vendor_nexgen_tech",
            ultrabook_r2_lines
            + [
                ("demo_variant_widescreen", 25),
                ("demo_variant_mech_keyboard", 30),
                ("demo_variant_precision_mouse", 30),
                ("demo_variant_docking_station", 20),
            ],
            -3,
            "PO-DEMO-002",
        )
        await r2.action_confirm()
        await validate_transfer(r2)

        # Receipt 3: Pacific Paper — consumables received 7 days ago
        r3 = await make_transfer(
            receipt_type,
            supplier_loc,
            stock_loc,
            "demo_vendor_pacific_paper",
            [
                ("demo_variant_copy_paper", 100),
                ("demo_variant_fineline_pen", 50),
                ("demo_variant_shipping_box_large", 200),
            ],
            -7,
            "PO-DEMO-003",
        )
        await r3.action_confirm()
        await validate_transfer(r3)

        # Receipt 4: Shenzhen Components — cables and docks received 10 days ago
        r4 = await make_transfer(
            receipt_type,
            supplier_loc,
            stock_loc,
            "demo_vendor_shenzhen_components",
            [
                ("demo_variant_usbc_cable", 100),
                ("demo_variant_docking_station", 30),
            ],
            -10,
            "PO-DEMO-004",
        )
        await r4.action_confirm()
        await validate_transfer(r4)

    # ══════════════════════════════════════════════════════════════════
    # PENDING RECEIPTS (confirmed, waiting for goods)
    # ══════════════════════════════════════════════════════════════════

    if receipt_type and supplier_loc:
        # Receipt 5: Ironbark Supply — furniture restock arriving in 2 days
        r5 = await make_transfer(
            receipt_type,
            supplier_loc,
            stock_loc,
            "demo_vendor_ironbark_supply",
            [
                ("demo_variant_standing_desk", 25),
                ("demo_variant_ergo_chair", 15),
            ],
            2,
            "PO-DEMO-005",
        )
        await r5.action_confirm()

        # Receipt 6: NexGen Tech — laptop restock arriving in 4 days
        # Serial numbers will be scanned on arrival; 20 individual lines qty=1, no lot yet
        r6 = await make_transfer(
            receipt_type,
            supplier_loc,
            stock_loc,
            "demo_vendor_nexgen_tech",
            [("demo_variant_ultrabook", 1)] * 20 + [("demo_variant_widescreen", 15)],
            4,
            "PO-DEMO-006",
        )
        await r6.action_confirm()

        # Receipt 7: Craftline Textiles — safety gear arriving in 6 days
        r7 = await make_transfer(
            receipt_type,
            supplier_loc,
            stock_loc,
            "demo_vendor_craftline_textiles",
            [
                ("demo_variant_first_aid_kit", 15),
                ("demo_variant_safety_glasses", 40),
            ],
            6,
            "PO-DEMO-007",
        )
        await r7.action_confirm()

        # Receipt 8: Pacific Paper — paper and toner arriving tomorrow
        # Toner lot pre-assigned (batch known from supplier advance notice)
        r8 = await make_transfer(
            receipt_type,
            supplier_loc,
            stock_loc,
            "demo_vendor_pacific_paper",
            [
                ("demo_variant_copy_paper", 80),
                ("demo_variant_toner_cartridge", 25, toner_lot_c),
                ("demo_variant_fineline_pen", 40),
            ],
            1,
            "PO-DEMO-008",
        )
        await r8.action_confirm()

    # ══════════════════════════════════════════════════════════════════
    # COMPLETED DELIVERIES (validated)
    # ══════════════════════════════════════════════════════════════════

    if delivery_type and customer_loc:
        # Delivery 1: Redwood Health — safety equipment shipped 4 days ago
        d1 = await make_transfer(
            delivery_type,
            stock_loc,
            customer_loc,
            "demo_customer_redwood_health",
            [
                ("demo_variant_first_aid_kit", 6),
                ("demo_variant_safety_glasses", 12),
                ("demo_variant_copy_paper", 10),
            ],
            -4,
            "SO-DEMO-001",
        )
        await d1.action_confirm()
        await validate_transfer(d1)

        # Delivery 2: NovaTech Solutions — electronics shipped 2 days ago
        # Ultrabooks auto-assigned FIFO serials (SN-LPT-0001..SN-LPT-0008)
        d2 = await make_transfer(
            delivery_type,
            stock_loc,
            customer_loc,
            "demo_customer_nova_tech",
            [
                ("demo_variant_ultrabook", 8),
                ("demo_variant_widescreen", 8),
                ("demo_variant_mech_keyboard", 8),
                ("demo_variant_precision_mouse", 8),
                ("demo_variant_docking_station", 8),
            ],
            -2,
            "SO-DEMO-002",
        )
        await d2.action_confirm()
        await validate_transfer(d2)

        # Delivery 3: Vanguard Law — office furniture shipped 6 days ago
        d3 = await make_transfer(
            delivery_type,
            stock_loc,
            customer_loc,
            "demo_customer_vanguard_law",
            [
                ("demo_variant_standing_desk", 10),
                ("demo_variant_ergo_chair", 10),
                ("demo_variant_glass_board", 4),
            ],
            -6,
            "SO-DEMO-003",
        )
        await d3.action_confirm()
        await validate_transfer(d3)

        # Delivery 4: Maple Grove Education — school supplies shipped 8 days ago
        d4 = await make_transfer(
            delivery_type,
            stock_loc,
            customer_loc,
            "demo_customer_maple_education",
            [
                ("demo_variant_standing_desk", 15),
                ("demo_variant_ergo_chair", 15),
                ("demo_variant_copy_paper", 30),
                ("demo_variant_fineline_pen", 20),
            ],
            -8,
            "SO-DEMO-004",
        )
        await d4.action_confirm()
        await validate_transfer(d4)

    # ══════════════════════════════════════════════════════════════════
    # PENDING DELIVERIES (confirmed, ready to ship)
    # ══════════════════════════════════════════════════════════════════

    if delivery_type and customer_loc:
        # Delivery 5: Oasis Interiors — consumables shipping in 3 days
        # Toner auto-assigned FIFO from TON-2024-A (oldest expiry first)
        d5 = await make_transfer(
            delivery_type,
            stock_loc,
            customer_loc,
            "demo_customer_oasis_interiors",
            [
                ("demo_variant_copy_paper", 30),
                ("demo_variant_toner_cartridge", 10),
                ("demo_variant_shipping_box_large", 50),
            ],
            3,
            "SO-DEMO-005",
        )
        await d5.action_confirm()

        # Delivery 6: Pinnacle Design — electronics shipping in 1 day
        # Ultrabooks auto-assigned FIFO serials
        d6 = await make_transfer(
            delivery_type,
            stock_loc,
            customer_loc,
            "demo_customer_pinnacle_design",
            [
                ("demo_variant_ultrabook", 5),
                ("demo_variant_widescreen", 5),
                ("demo_variant_usbc_cable", 10),
            ],
            1,
            "SO-DEMO-006",
        )
        await d6.action_confirm()

        # Delivery 7: Aurora Consulting — furniture shipping in 5 days
        d7 = await make_transfer(
            delivery_type,
            stock_loc,
            customer_loc,
            "demo_customer_aurora_consulting",
            [
                ("demo_variant_standing_desk", 8),
                ("demo_variant_ergo_chair", 8),
                ("demo_variant_glass_board", 3),
            ],
            5,
            "SO-DEMO-007",
        )
        await d7.action_confirm()

        # Delivery 8: Solaris Energy — large office setup shipping in 7 days
        d8 = await make_transfer(
            delivery_type,
            stock_loc,
            customer_loc,
            "demo_customer_solaris_energy",
            [
                ("demo_variant_standing_desk", 12),
                ("demo_variant_ergo_chair", 12),
                ("demo_variant_widescreen", 12),
                ("demo_variant_mech_keyboard", 12),
                ("demo_variant_precision_mouse", 12),
                ("demo_variant_docking_station", 12),
            ],
            7,
            "SO-DEMO-008",
        )
        await d8.action_confirm()

        # Delivery 9: BlueWave Media — mixed order shipping in 2 days
        # Ultrabooks auto-assigned FIFO serials
        d9 = await make_transfer(
            delivery_type,
            stock_loc,
            customer_loc,
            "demo_customer_bluewave_media",
            [
                ("demo_variant_ultrabook", 6),
                ("demo_variant_widescreen", 6),
                ("demo_variant_docking_station", 6),
                ("demo_variant_usbc_cable", 12),
            ],
            2,
            "SO-DEMO-009",
        )
        await d9.action_confirm()

    # ══════════════════════════════════════════════════════════════════
    # INTERNAL TRANSFERS
    # ══════════════════════════════════════════════════════════════════

    if internal_type and east_warehouse and east_warehouse.location_stock:
        # Internal 1: Completed — stock moved to East depot 5 days ago
        i1 = await make_transfer(
            internal_type,
            stock_loc,
            east_warehouse.location_stock,
            None,
            [
                ("demo_variant_standing_desk", 5),
                ("demo_variant_ergo_chair", 5),
                ("demo_variant_copy_paper", 20),
                ("demo_variant_fineline_pen", 10),
            ],
            -5,
            "INT-DEMO-001",
        )
        await i1.action_confirm()
        await validate_transfer(i1)

        # Internal 2: Pending — furniture redistribution in 1 day
        i2 = await make_transfer(
            internal_type,
            stock_loc,
            east_warehouse.location_stock,
            None,
            [
                ("demo_variant_standing_desk", 10),
                ("demo_variant_ergo_chair", 8),
                ("demo_variant_mech_keyboard", 12),
                ("demo_variant_precision_mouse", 12),
            ],
            1,
            "INT-DEMO-002",
        )
        await i2.action_confirm()

        # Internal 3: Pending — electronics redistribution in 3 days
        # Ultrabooks auto-assigned FIFO serials
        i3 = await make_transfer(
            internal_type,
            stock_loc,
            east_warehouse.location_stock,
            None,
            [
                ("demo_variant_ultrabook", 10),
                ("demo_variant_widescreen", 10),
                ("demo_variant_docking_station", 10),
            ],
            3,
            "INT-DEMO-003",
        )
        await i3.action_confirm()
