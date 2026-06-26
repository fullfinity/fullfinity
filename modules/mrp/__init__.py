from fullfinity.engine.base import *
from . import models


async def post_install():
    """Create production locations for existing warehouses that don't have one."""
    env = env_ctx.get()
    Warehouse = get_model("Warehouse")
    Location = get_model("Location")

    warehouses = await Warehouse.filter().all()
    for warehouse in warehouses:
        await warehouse.fetch_related("location_production", "location_root")
        if not warehouse.location_production and warehouse.location_root:
            prod_loc = await Location.create(
                name="Production",
                warehouse=warehouse,
                parent=warehouse.location_root,
                location_type="Production",
            )
            await warehouse.update(location_production=prod_loc)

    # Create demo BOMs and manufacturing orders if demo mode is enabled
    from fullfinity.engine.middleware import get_param

    try:
        demo = await get_param("demo")
    except Exception:
        return
    if demo != "true":
        return

    Product = get_model("Product")
    ProductVariant = get_model("ProductVariant")
    Bom = get_model("Bom")
    BomLine = get_model("BomLine")
    BomOperation = get_model("BomOperation")
    ManufacturingOrder = get_model("ManufacturingOrder")

    UoM = get_model("UoM")
    uom_unit = await UoM.filter(identifier="uom_unit").first()

    # Helper to get product and variant from a variant identifier
    async def get_variant(variant_identifier):
        variant = await ProductVariant.filter(identifier=variant_identifier).first()
        if not variant:
            return None, None
        await variant.fetch_related("product")
        return variant.product, variant

    # ── BOM: Workstation Kit (desk + chair + board) ──
    desk_prod, desk_var = await get_variant("demo_variant_standing_desk")
    chair_prod, chair_var = await get_variant("demo_variant_ergo_chair")
    board_prod, board_var = await get_variant("demo_variant_glass_board")
    laptop_prod, laptop_var = await get_variant("demo_variant_ultrabook")
    monitor_prod, monitor_var = await get_variant("demo_variant_widescreen")
    keyboard_prod, keyboard_var = await get_variant("demo_variant_mech_keyboard")
    mouse_prod, mouse_var = await get_variant("demo_variant_precision_mouse")

    if not all([desk_var, chair_var, board_var]):
        return

    # Check if BOM already exists (idempotent)
    existing_bom = await Bom.filter(identifier="demo_bom_workstation_kit").first()
    if existing_bom:
        return

    # Create Workstation Kit product
    kit_product = await Product.create(
        name="Complete Workstation Kit",
        default_code="KIT-WS",
        sale_price=890.00,
        cost_price=530.00,
        sale_allowed=True,
        identifier="demo_product_workstation_kit",
    )
    kit_variant = await ProductVariant.filter(product=kit_product[0]).first()

    bom_ws = await Bom.create(
        identifier="demo_bom_workstation_kit",
        product=kit_product[0],
        quantity=1.0,
        uom=uom_unit,
        type="Normal",
    )

    # Fetch work centers for BOM operations
    WorkCenter = get_model("WorkCenter")
    wc_assembly = await WorkCenter.filter(identifier="demo_wc_assembly").first()
    wc_quality = await WorkCenter.filter(identifier="demo_wc_quality").first()
    wc_packaging = await WorkCenter.filter(identifier="demo_wc_packaging").first()

    if not all([wc_assembly, wc_quality, wc_packaging]):
        return

    # BOM operations
    await BomOperation.create(
        bom=bom_ws[0],
        name="Assemble workstation components",
        sequence=10,
        work_center=wc_assembly,
        setup_time=10.0,
        duration_per_unit=45.0,
        cleanup_time=5.0,
        note="Assemble desk frame, mount monitor arm, organize cable management.",
    )

    await BomOperation.create(
        bom=bom_ws[0],
        name="Quality inspection",
        sequence=20,
        work_center=wc_quality,
        setup_time=5.0,
        duration_per_unit=15.0,
        cleanup_time=0.0,
        note="Verify desk height mechanism, chair adjustment, and board mounting.",
    )

    await BomOperation.create(
        bom=bom_ws[0],
        name="Package for delivery",
        sequence=30,
        work_center=wc_packaging,
        setup_time=5.0,
        duration_per_unit=20.0,
        cleanup_time=5.0,
        note="Wrap components, add documentation, and palletize.",
    )

    # BOM lines (components)
    await BomLine.create(
        bom=bom_ws[0],
        component_variant=desk_var,
        quantity=1.0,
        uom=uom_unit,
        sequence=10,
    )
    await BomLine.create(
        bom=bom_ws[0],
        component_variant=chair_var,
        quantity=1.0,
        uom=uom_unit,
        sequence=20,
    )
    await BomLine.create(
        bom=bom_ws[0],
        component_variant=board_var,
        quantity=1.0,
        uom=uom_unit,
        sequence=30,
    )

    # ── BOM: IT Desk Setup (laptop + monitor + keyboard + mouse) ──
    if all([laptop_var, monitor_var, keyboard_var, mouse_var]):
        it_kit = await Product.create(
            name="IT Desk Setup Kit",
            default_code="KIT-IT",
            sale_price=1986.00,
            cost_price=1234.00,
            sale_allowed=True,
            identifier="demo_product_it_desk_kit",
        )
        it_kit_variant = await ProductVariant.filter(product=it_kit[0]).first()

        bom_it = await Bom.create(
            identifier="demo_bom_it_desk_kit",
            product=it_kit[0],
            quantity=1.0,
            uom=uom_unit,
            type="Normal",
        )

        await BomLine.create(
            bom=bom_it[0],
            component_variant=laptop_var,
            quantity=1.0,
            uom=uom_unit,
            sequence=10,
        )
        await BomLine.create(
            bom=bom_it[0],
            component_variant=monitor_var,
            quantity=1.0,
            uom=uom_unit,
            sequence=20,
        )
        await BomLine.create(
            bom=bom_it[0],
            component_variant=keyboard_var,
            quantity=1.0,
            uom=uom_unit,
            sequence=30,
        )
        await BomLine.create(
            bom=bom_it[0],
            component_variant=mouse_var,
            quantity=1.0,
            uom=uom_unit,
            sequence=40,
        )

    # ── Manufacturing Order: 5 Workstation Kits ──
    main_wh = await Warehouse.filter(identifier="demo_warehouse_main").first()
    if main_wh and kit_variant:
        await ManufacturingOrder.create(
            identifier="demo_mo_workstation_batch",
            product_variant=kit_variant,
            bom=bom_ws[0],
            quantity=5.0,
            uom=uom_unit,
            warehouse=main_wh,
            state="Draft",
            note="Batch production of 5 workstation kits for Pinnacle Design order.",
        )
