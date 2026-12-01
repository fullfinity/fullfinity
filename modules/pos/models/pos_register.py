# SPDX-License-Identifier: Apache-2.0
from itertools import product as _cartesian

from fullfinity.engine.base import *
from fullfinity.engine.template_compiler import currency_display_dict


# Above this, enumerating a product's permitted combinations costs more than it saves —
# the payload is downloaded by every till on every boot. Such a product is served the way a
# Dynamic one is: checked server-side, and not offered while the register is offline.
_MAX_PRECOMPUTED_COMBINATIONS = 2000


async def _quantity_breaks(pricelist, variant, product, company_id, thresholds):
    """The tiers at which THIS product's price actually changes, priced by the engine.

    `thresholds` are every quantity any rule on the pricelist mentions, so most of them
    do not move this particular product — pricing at one and comparing is how we find out,
    and a tier that yields the price already in force is dropped rather than shipped. That
    keeps the payload to the breaks a cashier can really hit, and means an over-collected
    threshold costs nothing but a comparison.
    """
    if not pricelist or not thresholds:
        return []
    base = float(
        await pricelist.get_product_price(
            variant, 1.0, None, None, product.uom if product else None, company_id=company_id
        )
    )
    breaks = []
    current = base
    for threshold in thresholds:
        priced = float(
            await pricelist.get_product_price(
                variant, threshold, None, None, product.uom if product else None,
                company_id=company_id,
            )
        )
        # Only a tier that moves the price is a tier worth sending.
        if abs(priced - current) > 1e-9:
            breaks.append({"min_qty": float(threshold), "price": priced})
            current = priced
    return breaks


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

    # Live open/closed state for the register chooser (Kanban). Derived from whether
    # an 'Open' session exists — sessions are their own model, so this is computed on
    # read, never stored (a handful of registers; no recompute plumbing to keep sane).
    status = Selection(
        choices=["Open", "Closed"],
        default="Closed",
        max_length=10,
        calculate="_calc_status",
        description="Status",
    )

    company = ManyToOne(
        "Company",
        related_name="pos_registers",
        required=True,
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )

    # --- Stock ---
    # All three default to the company's warehouse and its locations, so a single-
    # warehouse / single-location shop works out of the box without ever opening the
    # picker (which the multi-warehouse / multi-location settings then hide).
    warehouse = ManyToOne(
        "Warehouse",
        related_name="pos_registers",
        required=True,
        on_delete="RESTRICT",
        default=lambda self: self._default_warehouse(),
        description="Warehouse",
    )
    stock_location = ManyToOne(
        "Location",
        related_name="pos_registers_stock",
        on_delete="RESTRICT",
        default=lambda self: self._default_stock_location(),
        description="Stock Location",
        hint="Where goods are sold from. Defaults to the warehouse's stock location.",
        filter="Q(location_type='Storage')",
    )
    customer_location = ManyToOne(
        "Location",
        related_name="pos_registers_customer",
        on_delete="RESTRICT",
        default=lambda self: self._default_customer_location(),
        description="Customer Location",
        hint="Virtual customer location goods are delivered to on each sale.",
        filter="Q(location_type='Customer')",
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
        filter="Q(type='Sale')",
    )
    invoice_journal = ManyToOne(
        "Journal",
        related_name="pos_registers_invoice",
        on_delete="SET NULL",
        description="Invoice Journal",
        hint="Sales journal (receivable default account) used when invoicing a sale.",
        filter="Q(type='Sale')",
    )
    sales_account = ManyToOne(
        "Account",
        related_name="pos_registers_sales",
        required=True,
        on_delete="RESTRICT",
        description="Sales Account",
        hint="Income account credited for net sales.",
        filter="Q(type__in=['Income', 'Other Income'])",
    )
    cash_difference_account = ManyToOne(
        "Account",
        related_name="pos_registers_cashdiff",
        on_delete="SET NULL",
        description="Cash Difference Account",
        hint="Gain/loss account for cash over/short and rounding.",
        # Over and short land on either side, so both an expense and an income account
        # are legitimate answers here.
        filter="Q(type__in=['Expense', 'Cost of Revenue', 'Other Income'])",
    )
    gift_card_account = ManyToOne(
        "Account",
        related_name="pos_registers_giftcard",
        on_delete="SET NULL",
        description="Gift Card Liability Account",
        hint="Liability credited when a gift card is sold (revenue defers to redemption).",
        filter="Q(type__in=['Current Liability', 'Non-Current Liability'])",
    )
    tip_account = ManyToOne(
        "Account",
        related_name="pos_registers_tip",
        on_delete="SET NULL",
        description="Tip Liability Account",
        hint="Liability credited for tips collected — money owed to staff, not revenue.",
        filter="Q(type__in=['Current Liability', 'Non-Current Liability'])",
    )

    async def _default_get(cls, context=None):
        # Only the REQUIRED account is pre-filled from its role. The other three are optional
        # overrides the shift close resolves from Key Accounts when blank — stamping them here
        # froze whatever the role resolved to at creation time. A register created before the
        # company's Key Accounts were mapped (the demo registers, created seconds before the
        # mappings) resolved "gift card liability" and "tip liability" by type fallback to the
        # first current liability, Tax Payable, and kept it: every gift card sold and every
        # tip at that till was booked to tax payable, and remapping Key Accounts changed nothing.
        defaults = await super()._default_get(context)
        await get_model("AccountRole").apply_role_defaults(defaults, {"sales_account": "default_income"})
        return defaults

    default_customer = ManyToOne(
        "Contact",
        related_name="pos_registers_walkin",
        on_delete="SET NULL",
        description="Default Customer",
        hint="Walk-in customer used when a sale has none.",
        filter="Q(is_customer=True) & Q(entity_type__neq='Address')",
    )

    # --- Cash management (till vs. card-only/handheld) ---
    cash_management = Boolean(
        default=True,
        description="Track Cash",
        hint=(
            "Run this register as a cash-managed till: count an opening float when opening "
            "the register, record paid in/out during the shift, and count the drawer at close "
            "for an over/short figure. Turn off for a card-only or handheld register — it then "
            "opens instantly with no cash count and skips the cash-up at close."
        ),
    )

    # --- Checkout order (retail pay-first vs. delivery commit-then-collect) ---
    print_before_payment = Boolean(
        default=False,
        description="Print Before Payment",
        hint=(
            "Commit-then-collect checkout: printing the receipt FINALIZES the sale — it is "
            "recorded (stock delivered, invoiced) the instant it prints — and payment is taken "
            "afterwards, as cash or on account. For delivery / van-sales rounds where the "
            "customer verifies the goods on the printed receipt before paying and the sale must "
            "be on the books before money changes hands. Off (default) = pay first, then print."
        ),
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
        hint=(
            "Enable the customer-facing screen. Once on, pair it from the register: a second "
            "monitor window, the POS terminal's built-in customer screen, or a separate tablet — "
            "each just opens the paired URL and mirrors the live sale over the network."
        ),
    )
    display_token = Char(
        max_length=64,
        clone=False,
        description="Display Pairing Token",
        hint=(
            "Opaque secret a paired customer display connects with. Generated on first pairing "
            "and reused across shifts/reboots so a device pairs once; rotate it to revoke every "
            "paired screen."
        ),
    )
    weighing_scale = Boolean(
        default=False,
        description="Weighing Scale",
        hint="Read weight straight from a USB/serial scale via the browser (Web Serial) — no box.",
    )
    terminal_reference = Char(
        max_length=120,
        description="Card Reader ID",
        hint="This till's card-present device (e.g. a Stripe reader 'tmr_...'). Only needed "
        "for a Card tender settled on an internet-connected reader.",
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

    async def _default_warehouse(self):
        """The acting company's main warehouse (`Warehouse.main_for_company`) — the single
        default in a shop that hasn't turned on multi-warehouse. Same company the `company`
        field defaults to, so the two never disagree."""
        company = await get_user_company(self)
        if company:
            return await get_model("Warehouse").main_for_company(company.id)
        return None

    async def _default_stock_location(self):
        """The default warehouse's stock location — where sales draw from."""
        warehouse = await self._default_warehouse()
        if warehouse:
            await warehouse.fetch_related("location_stock")
            return warehouse.location_stock
        return None

    async def _default_customer_location(self):
        """The shared virtual customer location goods are delivered to on each sale."""
        Location = get_model("Location")
        return (
            await Location.filter(identifier="location_customers").first()
            or await Location.filter(location_type="Customer").first()
        )

    async def resolved_stock_location(self):
        """The stock location to sell from — explicit override, else the warehouse stock."""
        await self.fetch_related("stock_location", "warehouse", "warehouse__location_stock")
        if self.stock_location:
            return self.stock_location
        return self.warehouse.location_stock if self.warehouse else None

    @Model.calculate("sessions", "sessions__state")
    async def _calc_status(self):
        """Open when the register has a live session, else Closed."""
        Session = get_model("RegisterSession")
        register_ids = [record.id for record in self if record.id]
        open_registers = set(
            await Session.filter(register__in=register_ids, state="Open").values_list("register", flat=True).all()
        ) if register_ids else set()
        for record in self:
            record.status = "Open" if record.id in open_registers else "Closed"

    async def open_register_action(self):
        """Launch the fullscreen selling surface for this register.

        A URL, not a window action: the till is its own route rather than a view inside the
        app shell. It used to be a client action, which meant the register was painted over
        a fully live shell — a boot fetched chat presence, the activity stream, onboarding
        progress and a push subscription before it fetched a product, and the shell went on
        polling underneath for the rest of the shift. A register expected to keep selling
        with no connection cannot carry that.

        The register's id is in the path, so a reload lands back on the same till.
        """
        return {
            "type": "url",
            "url": f"/app/pos/{self.id}",
        }

    async def _gift_card_account(self):
        """Seam: the account gift cards sold and spent at this register book against.

        Gift cards exist only with the promotions bridge, which answers this through
        `GiftCard.liability_account` — the one account every channel's gift cards are owed
        on — after this register's own override. Base answers with the override alone, so
        there is never a second way to resolve it."""
        if self.gift_card_account:
            return self.gift_card_account
        raise UserError(t(
            "Gift cards at the register need Coupons, Gift Cards & Loyalty switched on in "
            "Sales → Setup."
        ))

    async def _ui_features(cls, register):
        """Seam: optional capabilities the register UI should offer for this install.

        Base has none. A bridge overrides this and adds its own key — the register gates
        the affordance on it rather than showing a control whose backing method is not
        installed."""
        return {}

    @Model.client_callable
    async def resolve_configuration(cls, register_id, product_id, value_ids):
        """The variant for a chosen combination, MATERIALISING it if it does not exist.

        The register resolves a selection against the catalogue it preloaded, which covers
        everything it can sell disconnected: an Always combination is pre-generated, and a
        Never value needs no variant at all. A **Dynamic** one may have no row yet, and
        minting a SKU is a server act — an id the books have never seen cannot be invented
        at a till and reconciled afterwards. So the register asks here, and only when it is
        online; while offline those products are not offered (`needs_server` on the
        template tells it which).

        Returns the same shape the catalogue gives a product, so the client rings it up
        through exactly the path a tapped tile takes.
        """
        register = await cls.filter(id=register_id).prefetch_related("pricelist", "company").first()
        if not register:
            raise MissingError(t("Register not found."))
        product = await get_model("Product").filter(id=product_id).first()
        if not product:
            raise MissingError(t("Product not found."))

        AttributeValue = get_model("ProductAttributeValue")
        # The WHOLE selection, line-carried options included — `check_combination` says so
        # itself: a rule may legitimately speak about either kind. Sending only the
        # variant-defining half would silently skip every rule that names an option.
        chosen = await AttributeValue.filter(id__in=list(value_ids or [])).all()
        variant, _variant_values, no_variant_values = await product.get_or_create_variant(chosen)

        await product.fetch_related("uom", "sale_taxes")
        pricelist = register.pricelist
        price = (
            await pricelist.get_product_price(
                variant, 1.0, None, None, product.uom, company_id=register.company_id
            )
            if pricelist
            else await variant.get_sale_price()
        )
        await variant.get_display_name()
        return {
            "variant_id": variant.id,
            "product_id": product.id,
            "name": variant.display_name or product.name,
            "price": float(price or 0.0),
            "breaks": [],
            "barcode": variant.barcode,
            "uom_id": product.uom.id if product.uom else None,
            "uom_rounding": float(product.uom.rounding) if product.uom and product.uom.rounding else 0.001,
            "tracking": product.tracking,
            "taxes": [
                {
                    "rate": float(t_.rate or 0),
                    "inclusive": t_.computation_method == "Inclusive",
                    # The rest of what the till's lineTax needs to match Tax.compute_tax.
                    "compounds": bool(t_.affect_subsequent_taxes),
                    "sequence": t_.sequence,
                    "label": t_.name,
                }
                for t_ in (product.sale_taxes or [])
            ],
            # The Never-mode values the caller sent back, so the client does not have to
            # work out which of its selections the variant absorbed.
            "value_ids": sorted(av.id for av in (variant.attribute_values or [])),
            "line_option_ids": sorted(v.id for v in no_variant_values),
        }

    @Model.client_callable
    async def ui_bootstrap(cls, register_id):
        """Everything the register UI needs to start: register meta, the open session
        (if any), the sellable catalog (price + barcode + on-hand), and the tenders."""
        register = await cls.filter(id=register_id).first()
        if not register:
            raise MissingError(t("Register {register_id} not found.", register_id=register_id))
        await register.fetch_related(
            "tender_types", "default_customer", "company", "company__currency",
            "pricelist", "pricelist__currency",
        )
        pricelist = register.pricelist
        # Resolved ONCE for the catalogue, not per variant: the thresholds belong to the
        # pricelist, and asking it per product would re-read its rules for every row.
        break_thresholds = await pricelist.quantity_break_thresholds() if pricelist else []
        next_price_change = await pricelist.next_price_change() if pricelist else None
        # Currency follows the PRICELIST when there is one — the same rule the storefront
        # follows. Pricing the catalogue in one currency and labelling it with another
        # prints a receipt whose symbol contradicts its figures.
        currency = (
            pricelist.currency
            if pricelist and pricelist.currency
            else (register.company.currency if register.company else None)
        )
        stock_loc = await register.resolved_stock_location()
        StockLevel = get_model("StockLevel")
        ProductVariant = get_model("ProductVariant")
        Product = get_model("Product")

        from fullfinity.engine.utils import _generate_file_url, build_file_url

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
                "logo": build_file_url(co.image, size=256) if co.image else None,
            }
            if co
            else {}
        )

        # Category hierarchy, so the UI can filter by a category *and its descendants*.
        # POS categories only — see the grouping note below. Still namespaced ("pos:3")
        # because the register treats a category id as an opaque key, and a prefixed one
        # cannot be mistaken for an internal category id by anything reading the payload.
        cat_parent = {}  # namespaced id -> namespaced parent id (or None)
        cat_name = {}  # namespaced id -> display name
        for c in await get_model("PosCategory").filter(active=True).all():
            cat_name[f"pos:{c.id}"] = c.name
            cat_parent[f"pos:{c.id}"] = f"pos:{c.parent_id}" if c.parent_id else None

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
            await v.fetch_related(
                "product", "product__uom", "product__sale_taxes", "product__category", "attribute_values"
            )
            prod = v.product
            if not prod or not prod.sale_allowed or not prod.available_in_pos:
                continue
            # Distinguish sibling variants on the grid: a template with two+ variants
            # (e.g. a desk in Bamboo/Walnut) renders one tile each, so append the
            # variant's attribute values to the name — otherwise they look duplicated.
            variant_name = prod.name
            if v.attribute_values:
                values = ", ".join(av.name for av in v.attribute_values if av.name)
                if values:
                    variant_name = f"{prod.name} ({values})"
            on_hand = None
            lots = []
            # A kit carries no stock level of its own — its components hold the quantity —
            # so the register shows it as untracked rather than reporting a hard zero.
            stocked = prod.track_inventory and not prod.is_kit
            if stocked and stock_loc:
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
                    on_hand = float(sum(lvl.quantity for lvl in levels if lvl.lot))
                    lots = [
                        {"id": lvl.lot.id, "name": lvl.lot.name, "qty": float(lvl.quantity)}
                        for lvl in levels
                        if lvl.lot and (lvl.quantity) > 0
                    ]
                else:
                    on_hand = float(sum(lvl.quantity for lvl in levels))
            img_id = v.image or (prod.image if prod else None)
            taxes = [
                {
                    "rate": float(t.rate or 0),
                    "inclusive": t.computation_method == "Inclusive",
                    # The rest of what the till's lineTax needs to match Tax.compute_tax.
                    "compounds": bool(t.affect_subsequent_taxes),
                    "sequence": t.sequence,
                    "label": t.name,
                }
                for t in (prod.sale_taxes or [])
            ]
            # ONLY the POS category groups the grid. The internal product category is an
            # accounting and inventory classification — it answers "what kind of thing is
            # this on the books", and its tree is shaped for reporting, root category and
            # all. The POS category answers a different question: what does the cashier
            # reach for, and in what order. Falling back to the internal one put the
            # accounting tree in front of the counter, which is how a category literally
            # named "All" ended up as a chip beside the register's own All, and how two
            # different chips could carry the same word.
            #
            # A product with no POS category is simply ungrouped — it is still sold, still
            # searched, still scanned, and still under All. That reads as "the grid has not
            # been organised yet", which is true and fixable in Setup, rather than as a
            # taxonomy nobody chose for this purpose.
            group_id = f"pos:{prod.pos_category_id}" if prod.pos_category_id else None
            cat_path = _cat_path(group_id) if group_id else []
            used_cats.update(cat_path)
            products.append(
                {
                    "variant_id": v.id,
                    "name": variant_name,
                    # Through the register's pricelist when it has one. The field has
                    # always been on the register and configurable in the back office, and
                    # nothing ever read it: the catalogue was priced at list price, the
                    # client sent that price back as `unit_price`, and `add_line`'s
                    # pricelist branch could therefore never run. A shop that set up a
                    # pricelist rang every sale at list price and nothing said otherwise.
                    "price": float(
                        await pricelist.get_product_price(
                            v, 1.0, None, None, prod.uom,
                            # The REGISTER's company, not whoever is signed in: a till
                            # belongs to one company, and any currency conversion the
                            # pricelist performs must resolve its rates against that one.
                            company_id=register.company_id,
                        )
                        if pricelist
                        else await v.get_sale_price()
                    ),
                    # Quantity breaks as ANSWERS, not rules. The till has to price
                    # offline, and it cannot run the rule engine — scope, UoM conversion,
                    # date windows and arbitrary formulas that chain off another
                    # pricelist. So every tier is priced here and the client picks one by
                    # comparing a number. Empty for the common case of no breaks.
                    "breaks": await _quantity_breaks(
                        pricelist, v, prod, register.company_id, break_thresholds
                    ),
                    "barcode": v.barcode,
                    "uom_id": prod.uom.id if prod.uom else None,
                    "uom_rounding": float(prod.uom.rounding) if prod.uom and prod.uom.rounding else 0.001,
                    "track": bool(stocked),
                    "on_hand": on_hand,
                    # A tile is the grid cell's full width (~200-300px across the register's
                    # 2-6 column layouts), so the 512 rendition covers it at 2x. The grid
                    # renders every sellable variant at once — the source photos would be
                    # the largest thing the register ever downloads.
                    "image": build_file_url(img_id, size=512) if img_id else None,
                    "taxes": taxes,
                    "tracking": prod.tracking,
                    "lots": lots,
                    "category": cat_name.get(group_id, "Uncategorized"),
                    "category_path": cat_path,
                    # WHICH TEMPLATE this combination belongs to, and which values define
                    # it. The grid draws one tile per template — a desk in four finishes is
                    # one product, not four — and the chooser resolves a selection back to
                    # a variant by matching these ids. Both happen entirely on the client,
                    # against the catalogue it already holds, so a configurable product can
                    # be rung up with no connection.
                    "product_id": prod.id,
                    "value_ids": sorted(av.id for av in (v.attribute_values or [])),
                }
            )

        # ── The TEMPLATE layer: what the grid draws, and what the chooser asks ─────────
        #
        # The grid used to render one tile per variant, which turns a desk offered in four
        # finishes into four tiles whose names differ by a word — the loop above even
        # appends the attribute values to the name to stop them looking duplicated, which is
        # the workaround admitting the problem. A product with three attributes of four
        # values is 64 tiles nobody can scan.
        #
        # So one tile per product, and the choice is asked once, in a chooser, exactly as it
        # is on an order line. The variants stay in the payload above — a barcode scan and a
        # cart line are still about one combination — and everything here is the layer that
        # groups them.
        template_ids = {p["product_id"] for p in products}
        templates = []
        Rule = get_model("ProductConfigurationRule")
        for prod in await Product.filter(id__in=list(template_ids)).all() if template_ids else []:
            groups = []
            needs_server = False
            attribute_lines = await prod.get_configurable_attribute_lines()
            for line in attribute_lines:
                await line.fetch_related("attribute", "value_ids")
                # DYNAMIC means the chosen combination may have no row yet, and minting one
                # is a server act — an id the books have never seen cannot be invented at a
                # disconnected till and reconciled later. Such a product is hidden while the
                # register is offline (the client honours this flag); everything else sells
                # disconnected, because Always combinations are all pre-generated and a
                # Never value never needed a variant in the first place.
                if line.create_variant == "Dynamic":
                    needs_server = True
                groups.append(
                    {
                        "lineId": line.id,
                        "name": line.attribute.name if line.attribute else "",
                        "displayType": (line.attribute.display_type if line.attribute else None) or "Radio",
                        # Whether answering this picks a VARIANT or annotates the line.
                        "mode": line.create_variant or "Always",
                        "values": [
                            {
                                "id": value.id,
                                "name": value.name,
                                "htmlColor": value.html_color or "",
                                "isCustom": bool(value.is_custom),
                                "priceExtra": float(value.price_extra),
                            }
                            for value in (line.value_ids or [])
                        ],
                    }
                )
            # WHICH COMBINATIONS THE RULES PERMIT, as answers rather than as rules — the
            # same bargain the quantity breaks above strike. A configuration rule is
            # evaluated by a search over the unanswered attributes, and the till cannot run
            # that offline; shipping the rules for the client to re-evaluate would put a
            # second implementation of them in the browser, and two implementations of a
            # rule are two answers to it. So the permitted combinations are enumerated here
            # and the register only ever asks whether a selection is in the list.
            #
            # Empty means unrestricted — a product with no rules permits everything, and
            # saying so with a list of every combination would be the largest thing in the
            # payload for no information.
            combinations = []
            rules = await Rule.load_for(prod)
            if rules and attribute_lines:
                option_sets = [[v.id for v in (line.value_ids or [])] for line in attribute_lines]
                total = 1
                for opts in option_sets:
                    total *= max(len(opts), 1)
                if total <= _MAX_PRECOMPUTED_COMBINATIONS:
                    for combo in _cartesian(*option_sets):
                        if Rule.first_violation(rules, frozenset(combo)) is None:
                            combinations.append(sorted(combo))
                else:
                    # Too wide to enumerate. The server still owns the answer, so the
                    # product is treated like a Dynamic one: available while connected,
                    # hidden when not, and every selection checked server-side.
                    needs_server = True

            templates.append(
                {
                    "id": prod.id,
                    "name": prod.name,
                    "attributes": groups,
                    "needs_server": needs_server,
                    "combinations": combinations,
                }
            )

        # All customers, cached locally so any of them can be attached to a sale
        # offline. Kept lean (id/name/phone) so the full list stays a small payload.
        # Address rows are excluded: a commercial flag marks the whole tree, addresses
        # included (see Contact._mirror_commercial_flags_from_company), and a place is
        # not somebody a sale can be rung up against.
        Contact = get_model("Contact")
        customers = []
        for c in await (
            Contact.filter(is_customer=True, active=True)
            .exclude(entity_type="Address")
            .order_by("name ASC")
            .prefetch_related("pricelist", "parent", "parent__pricelist")
            .all()
        ):
            cust = {
                "id": c.id,
                "name": c.name,
                "phone": c.phone or "",
                "email": c.email or "",
                "type": c.entity_type or "",
                "tax_number": c.tax_number or "",
                "street": c.street or "",
                # Whether this customer is priced on their own pricelist. Not the prices
                # themselves — those need the rule engine, which is why the till asks the
                # server for them. This is only so an OFFLINE till knows whether the
                # figures on screen are this customer's or the shelf's, instead of warning
                # on every cash sale or silently charging the wrong price.
                "has_account_pricing": bool(
                    c.pricelist_id or (c.parent and c.parent.pricelist_id)
                ),
                "city": c.city or "",
                "zip": c.zip or "",
                "credit_limit": float(c.credit_limit),      # 0 = unlimited
                "on_credit_hold": bool(c.credit_limit_on_hold),
                "receivable_balance": 0.0,                        # last-synced open AR (offline pre-check)
            }
            # The live balance is the only costly bit — compute it just for credit-limited / on-hold
            # customers, so the register can pre-check offline without a per-customer query storm.
            if (c.credit_limit and c.credit_limit > 0) or c.credit_limit_on_hold:
                chk = await c.check_credit_limit(0)
                cust["receivable_balance"] = float(chk.get("current_receivable") or 0)
            customers.append(cust)

        session = await get_model("RegisterSession").filter(register=register_id, state="Open").first()

        # Receipt content settings (company-scoped), cached here so the offline register can
        # render the till receipt without the server. Booleans default to True when unset.
        Config = get_model("Configuration")
        cid = register.company_id
        _rc_tax = await Config.get_config("pos_receipt_show_tax_id", cid)
        _rc_cashier = await Config.get_config("pos_receipt_show_cashier", cid)
        _rc_logo = await Config.get_config("pos_receipt_show_logo", cid)
        _rc_logo = True if _rc_logo is None else bool(_rc_logo)
        # Each tender carries a DESCRIPTOR — which column the register draws it in, which
        # interaction drives it, which icon. The register used to branch on the literal kind,
        # so a kind contributed by another module matched no group and its button was never
        # drawn. See PosTenderType._ui_descriptor.
        TenderType = get_model("PosTenderType")
        tenders_payload = [
            {
                "id": t.id,
                "name": t.name,
                "kind": t.kind,
                "is_cash": bool(t.is_cash),
                **(await TenderType._ui_descriptor(t)),
            }
            for t in (register.tender_types or [])
        ]

        receipt_cfg = {
            "footer": (await Config.get_config("pos_receipt_footer", cid)) or "",
            "show_tax_id": True if _rc_tax is None else bool(_rc_tax),
            "show_cashier": True if _rc_cashier is None else bool(_rc_cashier),
            "show_logo": _rc_logo,
            "logo": None,
        }
        # Rasterize the company logo once, server-side, and cache both forms (PNG data URI +
        # 1-bit thermal raster) in the payload so the offline register can print it.
        if _rc_logo and co and co.image:
            import io

            from ._receipt_logo import build_receipt_logo
            from fullfinity.engine.utils import attachment_bytes

            att = await get_model("Attachment").filter(id=co.image).first()
            logo_bytes = await attachment_bytes(att) if att else None
            if logo_bytes is not None:
                receipt_cfg["logo"] = build_receipt_logo(io.BytesIO(logo_bytes))

        return {
            "register": {
                "id": register.id,
                "name": register.name,
                "code": register.code,
                "cash_management": bool(register.cash_management),
                "print_before_payment": bool(register.print_before_payment),
                "allow_on_account": bool(
                    await get_model("Configuration").get_config("pos_allow_on_account", register.company_id)
                ),
                # No walk-in: the register must not default a customer, offers no walk-in
                # option, and cannot take payment until one is chosen. Rides in the bootstrap
                # (rather than being read per sale) so it still holds with the cable
                # unplugged — an offline sale is exactly where a silent walk-in would slip
                # through, and `checkout` refuses one on sync anyway.
                "require_customer": bool(
                    await get_model("Configuration").get_config("pos_require_customer", register.company_id)
                ),
            },
            "hardware": {
                "receipt_printer": register.receipt_printer or "Browser",
                "receipt_printer_url": (register.receipt_printer_url or "").rstrip("/"),
                "auto_print_receipt": bool(register.auto_print_receipt),
                "cash_drawer": bool(register.cash_drawer),
                "customer_display": bool(register.customer_display),
                "weighing_scale": bool(register.weighing_scale),
                "allow_offline_card": bool(register.allow_offline_card),
            },
            # The currency's half of an amount (symbol, its side, rounding); the register
            # punctuates it in the operator's language.
            "currency": currency_display_dict(currency) or {"symbol": "", "position": "Before", "rounding": 0.01},
            "session": ({"id": session.id, "name": session.name, "state": session.state} if session else None),
            "default_customer": (
                {"id": register.default_customer.id, "name": register.default_customer.name}
                if register.default_customer
                else None
            ),
            "tenders": tenders_payload,
            # What this install can DO, as opposed to what it holds. The register is one
            # compiled bundle shipped to every customer, so it cannot infer from its own
            # code whether an optional bridge is present — it would offer a button that
            # calls a method the server does not have. Bridges add their key here.
            "features": await cls._ui_features(register),
            # A cached price is a snapshot, and a dated rule flips overnight. A till that
            # has not reconnected past this date is charging yesterday's prices, and only
            # the server knows when that happens.
            "prices_stale_after": next_price_change.isoformat() if next_price_change else None,
            "products": products,
            # One entry per product behind those variants — what the grid draws a tile for,
            # and the questions the chooser asks when it is tapped.
            "product_templates": templates,
            "customers": customers,
            # parent_id lets the register render the category tree (two-tier chips).
            # Every ancestor of a used category is itself in used_cats (added via
            # _cat_path above), so the hierarchy is always complete.
            "categories": [
                {"id": cid, "name": cat_name.get(cid, "?"), "parent_id": cat_parent.get(cid)}
                for cid in used_cats
            ],
            "company": company_info,
            "receipt": receipt_cfg,
        }

    @Model.client_callable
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

    # --- Customer display (networked, pair-once) -----------------------------
    # The display is any browser pointed at the paired URL — a second-monitor window,
    # the terminal's built-in customer screen, or a separate tablet. It connects to
    # `/pos/display/ws` with this token (no login) and receives the live sale over the
    # shared ws:fanout relay, so *how* the screen is attached is irrelevant.

    def _display_url(self, origin):
        from fullfinity.engine.context import env_ctx

        db = env_ctx.get().db_name
        base = (origin or "").rstrip("/")
        return f"{base}/pos/display?token={self.display_token}&db={db}"

    @Model.client_callable
    async def pair_display(cls, register_id, origin):
        """Return the paired customer-display URL for this register (minting the token on
        first use) plus a scannable QR of it, so a phone/tablet or the terminal's built-in
        screen can be pointed at it once. `origin` is the caller's public origin (the model
        can't know the external host behind a proxy)."""
        import secrets

        register = await cls.filter(id=register_id).first()
        if not register:
            raise MissingError(t("Register {register_id} not found.", register_id=register_id))
        if not register.display_token:
            # Cashiers pair the customer display; pos_user is read-only on PosRegister (write is
            # manager). Pairing their own register is authorized — elevate the token write.
            with elevate():
                await register.update(display_token=secrets.token_urlsafe(24))
        url = register._display_url(origin)

        import segno

        qr = segno.make(url, error="m").svg_data_uri(scale=6, dark="#111111", light="#ffffff")
        return {"token": register.display_token, "url": url, "qr": qr}

    @Model.client_callable
    async def rotate_display_token(cls, register_id, origin):
        """Mint a fresh token, revoking every currently-paired screen. Returns the new
        paired URL + QR (same shape as pair_display)."""
        import secrets

        register = await cls.filter(id=register_id).first()
        if not register:
            raise MissingError(t("Register {register_id} not found.", register_id=register_id))
        # Same as pair_display: elevate the manager-only PosRegister token write for the cashier.
        with elevate():
            await register.update(display_token=secrets.token_urlsafe(24))
        url = register._display_url(origin)

        import segno

        qr = segno.make(url, error="m").svg_data_uri(scale=6, dark="#111111", light="#ffffff")
        return {"token": register.display_token, "url": url, "qr": qr}

    @Model.client_callable
    async def push_display(cls, register_id, state):
        """Mirror the live sale to this register's paired customer display(s). Best-effort:
        caches the latest state (so a screen opened mid-sale catches up on connect) and fans
        it out over the WS relay. No-op when nothing is paired. Never raises — a display is
        cosmetic and must never block ringing a sale."""
        register = await cls.filter(id=register_id).first()
        token = register.display_token if register else None
        if not token:
            return {"paired": False}
        try:
            import json

            from fullfinity.engine.valkey import get_async_valkey
            from fullfinity.engine.websocket import publish_to_token

            aws = get_async_valkey("websockets_valkey")
            # Last-known state, TTL'd — replayed to a screen the moment it (re)connects.
            await aws.set(f"posdisp:state:{token}", json.dumps(state), ex=3600)
            await publish_to_token(f"posdisp:{token}", state)
        except Exception:
            pass
        return {"paired": True}


class FkPosRegisterTenderType(Model):
    """Junction for PosRegister <-> PosTenderType. Carries no payload of its own.

    It held `terminal_reference` — the till's card reader — which forced the register form
    to edit accepted tenders as a two-column grid, so that a field almost every install
    leaves blank could be typed into. The reader is a property of the LANE, not of the
    lane-and-tender pair: a till has one card reader, and it now lives on `PosRegister`
    beside the other hardware it sits next to. Accepting a tender is a plain link again, and
    the form says so with a MultiCombo.

    Still declared rather than auto-generated so the existing table keeps its name and its
    rows — deleting the class to let the engine generate one would be a table rename.
    """

    _verbose_name = "Register Tender"

    pos_register = ManyToOne(
        "PosRegister", related_name="tender_links", required=True, on_delete="CASCADE", description="Register"
    )
    pos_tender_type = ManyToOne(
        "PosTenderType", related_name="register_links", required=True, on_delete="CASCADE", description="Tender Type"
    )
