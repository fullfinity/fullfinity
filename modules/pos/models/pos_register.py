from fullfinity.engine.base import *


class PosRegister(Model):
    """A configured point-of-sale station (till). Holds where stock is drawn from,
    which tenders are accepted, and the accounts the shift close posts to.

    `code` prefixes sale numbers so they are unique per register without a server
    round-trip (offline-safe numbering).
    """

    _verbose_name = "Register"
    _name_field = "name"
    _track = True

    name = Char(max_length=100, required=True, description="Name")
    code = Char(
        max_length=20,
        required=True,
        description="Code",
        hint="Short prefix for sale numbers, e.g. 'R1'.",
    )
    active = Boolean(default=True, description="Active")

    company = ManyToOne(
        "Company",
        related_name="pos_registers",
        required=True,
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )

    # --- Stock ---
    warehouse = ManyToOne(
        "Warehouse",
        related_name="pos_registers",
        required=True,
        on_delete="RESTRICT",
        description="Warehouse",
    )
    stock_location = ManyToOne(
        "Location",
        related_name="pos_registers_stock",
        on_delete="RESTRICT",
        description="Stock Location",
        hint="Where goods are sold from. Defaults to the warehouse's stock location.",
    )
    customer_location = ManyToOne(
        "Location",
        related_name="pos_registers_customer",
        on_delete="RESTRICT",
        description="Customer Location",
        hint="Virtual customer location goods are delivered to on each sale.",
    )

    # --- Pricing / tax ---
    pricelist = ManyToOne(
        "Pricelist",
        related_name="pos_registers",
        on_delete="SET NULL",
        description="Pricelist",
    )
    tax_rule = ManyToOne(
        "TaxRule",
        related_name="pos_registers",
        on_delete="SET NULL",
        description="Tax Rule",
    )
    cash_rounding = ManyToOne(
        "PosCashRounding",
        related_name="registers",
        on_delete="SET NULL",
        description="Cash Rounding",
    )
    loyalty_program = ManyToOne(
        "LoyaltyProgram",
        related_name="pos_registers",
        on_delete="SET NULL",
        description="Loyalty Program",
        hint="Customers earn/redeem points on this program at the register.",
    )

    # --- Tenders & accounting ---
    tender_types = ManyToMany(
        "PosTenderType",
        through="FkPosRegisterTenderType",
        related_name="registers",
        description="Tender Types",
    )
    sale_journal = ManyToOne(
        "Journal",
        related_name="pos_registers",
        required=True,
        on_delete="RESTRICT",
        description="Sales Journal",
        hint="The shift close posts its summary entry to this journal.",
    )
    invoice_journal = ManyToOne(
        "Journal",
        related_name="pos_registers_invoice",
        on_delete="SET NULL",
        description="Invoice Journal",
        hint="Sales journal (receivable default account) used when invoicing a sale.",
    )
    sales_account = ManyToOne(
        "Account",
        related_name="pos_registers_sales",
        required=True,
        on_delete="RESTRICT",
        description="Sales Account",
        hint="Income account credited for net sales.",
    )
    cash_difference_account = ManyToOne(
        "Account",
        related_name="pos_registers_cashdiff",
        on_delete="SET NULL",
        description="Cash Difference Account",
        hint="Gain/loss account for cash over/short and rounding.",
    )
    gift_card_account = ManyToOne(
        "Account",
        related_name="pos_registers_giftcard",
        on_delete="SET NULL",
        description="Gift Card Liability Account",
        hint="Liability credited when a gift card is sold (revenue defers to redemption).",
    )
    tip_account = ManyToOne(
        "Account",
        related_name="pos_registers_tip",
        on_delete="SET NULL",
        description="Tip Liability Account",
        hint="Liability credited for tips collected — money owed to staff, not revenue.",
    )

    default_customer = ManyToOne(
        "Contact",
        related_name="pos_registers_walkin",
        on_delete="SET NULL",
        description="Default Customer",
        hint="Walk-in customer used when a sale has none.",
    )

    # --- Hardware (browser/network-routed, no local box) ---
    receipt_printer = Selection(
        choices=["None", "Browser", "Epson ePOS", "Star WebPRNT"],
        default="Browser",
        max_length=20,
        description="Receipt Printer",
        hint=(
            "Browser prints via the OS print dialog (any printer). Epson ePOS / Star "
            "WebPRNT talk straight to a network receipt printer over HTTP — no local box."
        ),
    )
    receipt_printer_url = Char(
        max_length=255,
        description="Printer Address",
        hint="Network printer base URL for ePOS/WebPRNT, e.g. http://192.168.1.50",
    )
    auto_print_receipt = Boolean(
        default=False,
        description="Auto-print Receipt",
        hint="Print the receipt automatically when a sale is finalized.",
    )
    cash_drawer = Boolean(
        default=False,
        description="Cash Drawer",
        hint="Kick the drawer (via the network printer's pulse port) when cash is tendered.",
    )
    customer_display = Boolean(
        default=False,
        description="Customer Display",
        hint="Enable the customer-facing screen — open it as a second window on a second monitor.",
    )
    weighing_scale = Boolean(
        default=False,
        description="Weighing Scale",
        hint="Read weight straight from a USB/serial scale via the browser (Web Serial) — no box.",
    )
    allow_offline_card = Boolean(
        default=False,
        description="Allow Offline Card/QR",
        hint=(
            "Let card/QR tenders be taken while offline, captured out-of-band (standalone "
            "terminal / manual). The sale is buffered and the tender booked on reconnect — "
            "no live gateway charge, so reconcile against the terminal batch."
        ),
    )

    async def resolved_stock_location(self):
        """The stock location to sell from — explicit override, else the warehouse stock."""
        await self.fetch_related("stock_location", "warehouse", "warehouse__location_stock")
        if self.stock_location:
            return self.stock_location
        return self.warehouse.location_stock if self.warehouse else None

    async def ui_registers(cls):
        """The registers the UI can open (for the home/chooser), each with its open
        session (if any) so the card can show Open/Closed at a glance."""
        Session = get_model("RegisterSession")
        out = []
        for r in await cls.filter(active=True).order_by("name ASC").all():
            s = await Session.filter(register=r.id, state="Open").first()
            info = None
            if s:
                await s.fetch_related("cashier")
                info = {
                    "id": s.id,
                    "name": s.name,
                    "opened_at": s.opened_at.isoformat() if s.opened_at else None,
                    "cashier": s.cashier.name if s.cashier else None,
                }
            out.append({"id": r.id, "name": r.name, "code": r.code, "open_session": info})
        return out

    async def ui_bootstrap(cls, register_id):
        """Everything the register UI needs to start: register meta, the open session
        (if any), the sellable catalog (price + barcode + on-hand), and the tenders."""
        register = await cls.filter(id=register_id).first()
        if not register:
            raise MissingError(f"Register {register_id} not found.")
        await register.fetch_related("tender_types", "default_customer", "company", "company__currency")
        currency = register.company.currency if register.company else None
        stock_loc = await register.resolved_stock_location()
        StockLevel = get_model("StockLevel")
        ProductVariant = get_model("ProductVariant")

        from fullfinity.engine.utils import _generate_file_url

        co = register.company
        company_info = (
            {
                "name": co.name or "",
                "street": ", ".join(p for p in [co.street, co.street2] if p),
                "city": ", ".join(p for p in [co.city, co.zip] if p),
                "phone": co.phone or "",
                "email": co.email or "",
                "website": co.website or "",
                "tax_number": co.tax_number or "",
                "logo": _generate_file_url(co.image) if co.image else None,
            }
            if co
            else {}
        )

        # Category hierarchy, so the UI can filter by a category *and its descendants*.
        Category = get_model("ProductCategory")
        all_cats = await Category.filter().all()
        cat_parent = {c.id: c.parent_id for c in all_cats}
        cat_name = {c.id: c.name for c in all_cats}

        def _cat_path(cat_id):
            path, seen, cur = [], set(), cat_id
            while cur and cur not in seen:
                seen.add(cur)
                path.append(cur)
                cur = cat_parent.get(cur)
            return path

        used_cats = set()
        products = []
        for v in await ProductVariant.filter(active=True).prefetch_related("product").all():
            await v.fetch_related("product", "product__uom", "product__sale_taxes", "product__category")
            prod = v.product
            if not prod or not prod.sale_allowed:
                continue
            on_hand = None
            lots = []
            if prod.track_inventory and stock_loc:
                # Show *sellable* on-hand: lot/serial products can only be sold from
                # lotted stock, so unlotted quantity (a data inconsistency) is excluded.
                levels = (
                    await StockLevel.filter(
                        product_variant=v.id,
                        location=stock_loc.id,
                    )
                    .prefetch_related("lot")
                    .all()
                )
                if prod.tracking in ("Lot", "Serial"):
                    on_hand = float(sum((lvl.quantity or 0) for lvl in levels if lvl.lot))
                    lots = [
                        {"id": lvl.lot.id, "name": lvl.lot.name, "qty": float(lvl.quantity or 0)}
                        for lvl in levels
                        if lvl.lot and (lvl.quantity or 0) > 0
                    ]
                else:
                    on_hand = float(sum((lvl.quantity or 0) for lvl in levels))
            img_id = v.image or (prod.image if prod else None)
            taxes = [
                {
                    "rate": float(t.rate or 0),
                    "inclusive": t.computation_method == "Inclusive",
                    "label": t.label or t.name,
                }
                for t in (prod.sale_taxes or [])
            ]
            cat_path = _cat_path(prod.category_id) if prod.category_id else []
            used_cats.update(cat_path)
            products.append(
                {
                    "variant_id": v.id,
                    "name": prod.name,
                    "price": float(await v.get_sale_price()),
                    "barcode": v.barcode,
                    "uom_id": prod.uom.id if prod.uom else None,
                    "uom_rounding": float(prod.uom.rounding) if prod.uom and prod.uom.rounding else 0.001,
                    "track": bool(prod.track_inventory),
                    "on_hand": on_hand,
                    "image": _generate_file_url(img_id) if img_id else None,
                    "taxes": taxes,
                    "tracking": prod.tracking,
                    "lots": lots,
                    "category": prod.category.name if prod.category else "Uncategorized",
                    "category_path": cat_path,
                }
            )

        # All customers, cached locally so any of them can be attached to a sale
        # offline. Kept lean (id/name/phone) so the full list stays a small payload.
        Contact = get_model("Contact")
        customers = [
            {
                "id": c.id,
                "name": c.name,
                "phone": c.phone or "",
                "email": c.email or "",
                "type": c.entity_type or "",
                "tax_number": c.tax_number or "",
                "street": c.street or "",
                "city": c.city or "",
                "zip": c.zip or "",
            }
            for c in await Contact.filter(is_customer=True, active=True).order_by("name ASC").all()
        ]

        session = await get_model("RegisterSession").filter(register=register_id, state="Open").first()
        return {
            "register": {"id": register.id, "name": register.name, "code": register.code},
            "hardware": {
                "receipt_printer": register.receipt_printer or "Browser",
                "receipt_printer_url": (register.receipt_printer_url or "").rstrip("/"),
                "auto_print_receipt": bool(register.auto_print_receipt),
                "cash_drawer": bool(register.cash_drawer),
                "customer_display": bool(register.customer_display),
                "weighing_scale": bool(register.weighing_scale),
                "allow_offline_card": bool(register.allow_offline_card),
            },
            "currency": (
                {"symbol": currency.symbol or "", "rounding": currency.rounding or 0.01}
                if currency
                else {"symbol": "", "rounding": 0.01}
            ),
            "session": ({"id": session.id, "name": session.name, "state": session.state} if session else None),
            "default_customer": (
                {"id": register.default_customer.id, "name": register.default_customer.name}
                if register.default_customer
                else None
            ),
            "tenders": [
                {"id": t.id, "name": t.name, "kind": t.kind, "is_cash": bool(t.is_cash)}
                for t in (register.tender_types or [])
            ],
            "products": products,
            "customers": customers,
            "categories": [{"id": cid, "name": cat_name.get(cid, "?")} for cid in used_cats],
            "company": company_info,
        }

    async def create_customer(
        cls, name, phone=None, email=None, street=None, city=None, tax_number=None, entity_type=None
    ):
        """Create a customer from the register and return it for immediate selection."""
        if not (name or "").strip():
            raise UserError("Customer name is required.")
        clean = lambda v: (v or "").strip() or None  # noqa: E731
        c = await get_model("Contact").create(
            name=name.strip(),
            phone=clean(phone),
            email=clean(email),
            street=clean(street),
            city=clean(city),
            tax_number=clean(tax_number),
            entity_type=clean(entity_type) or "Person",
            is_customer=True,
        )
        return {
            "id": c.id,
            "name": c.name,
            "phone": c.phone or "",
            "email": c.email or "",
            "type": c.entity_type or "",
            "tax_number": c.tax_number or "",
            "street": c.street or "",
            "city": c.city or "",
            "zip": c.zip or "",
        }

    async def lookup_gift_card(cls, code):
        """Resolve a gift-card code to its id + spendable balance for the register's
        Gift Card tender. Raises if the code is unknown, not a gift card, or unusable."""
        Coupon = get_model("Coupon")
        coupon = await Coupon.filter(code=(code or "").strip()).first()
        if not coupon:
            raise UserError(f"Gift card '{code}' not found.")
        if coupon.coupon_type != "Gift Card":
            raise UserError(f"'{code}' is not a gift card.")
        valid, reason = await coupon.is_valid()
        if not valid:
            raise UserError(f"Gift card '{code}' cannot be used: {reason}")
        return {"id": coupon.id, "code": coupon.code, "balance": float(coupon.current_balance or 0)}

    async def lookup_loyalty(cls, register_id, customer_id):
        """The customer's redeemable loyalty balance at this register (points + the
        cash value they're worth), for the Loyalty tender. Empty when the register has
        no program or there's no customer."""
        register = await cls.filter(id=register_id).first()
        if not register:
            raise MissingError("Register not found.")
        await register.fetch_related("loyalty_program")
        program = register.loyalty_program
        if not program or not customer_id:
            return {"points": 0.0, "value": 0.0, "min_redeem_value": 0.0}
        LoyaltyCard = get_model("LoyaltyCard")
        card = await LoyaltyCard.for_contact(customer_id, program)
        points = float(card.points or 0)
        return {
            "points": points,
            "value": float(program.value_of(points)),
            "min_redeem_value": float(program.value_of(program.min_redeem_points or 0)),
        }


class FkPosRegisterTenderType(Model):
    """Junction for PosRegister <-> PosTenderType, carrying the per-till card reader.

    Explicit (not auto-generated) so it can hold `terminal_reference`: the physical
    card-present device is a property of the *lane*, not the payment method. One
    shared "Card" tender can therefore be accepted at many registers, each driving
    its own reader. `PosRegister.tender_types` (the M2M) still reads these rows.
    """

    _verbose_name = "Register Tender"

    pos_register = ManyToOne(
        "PosRegister", related_name="tender_links", required=True, on_delete="CASCADE", description="Register"
    )
    pos_tender_type = ManyToOne(
        "PosTenderType", related_name="register_links", required=True, on_delete="CASCADE", description="Tender Type"
    )
    terminal_reference = Char(
        max_length=120,
        description="Terminal / Reader ID",
        hint="This register's card-present device for the tender (e.g. a Stripe reader "
        "'tmr_...'). Only needed for a Card tender on an internet-connected reader.",
    )
