from fullfinity.engine.base import *


async def post_update():
    """Create default pricelist for each company when module is updated."""
    env = env_ctx.get()
    Company = get_model("Company")
    Pricelist = get_model("Pricelist")

    # Get all companies
    companies = await Company.filter().all()

    for company in companies:
        # Check if company already has a pricelist
        existing = await Pricelist.filter(company=company).first()
        if existing:
            continue

        # Create default pricelist with company's currency
        await company.fetch_related("currency")
        if company.currency:
            await Pricelist.create(
                name="Default Pricelist",
                identifier="default_pricelist",
                currency=company.currency,
                company=company,
                sequence=1,
            )


async def post_install():
    """Confirm selected demo sale orders to trigger delivery order creation."""
    from fullfinity.engine.middleware import get_param

    try:
        demo = await get_param("demo")
    except Exception:
        return
    if demo != "true":
        return

    SaleOrder = get_model("SaleOrder")

    # Confirm a few demo orders (rest stay as quotes for pipeline variety)
    demo_order_identifiers = [
        "demo_order_pinnacle_001",
        "demo_order_northwind_001",
        "demo_order_tanaka_001",
    ]
    for identifier in demo_order_identifiers:
        order = await SaleOrder.filter(identifier=identifier).first()
        if order and order.state == "Quote":
            await order.action_confirm()
