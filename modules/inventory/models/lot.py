# SPDX-License-Identifier: Apache-2.0
from datetime import timedelta

from fullfinity.engine.base import *

from .stock_level import _PHYSICAL_LOCATION_TYPES
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.context import env_ctx, name_search_ctx

from ._expiry import derive_expiry_dates


def _add_months(day, months):
    """`day` plus `months` calendar months (31 Jan + 1 month is 28/29 Feb), or None."""
    from dateutil.relativedelta import relativedelta

    return day + relativedelta(months=months) if day and months else None


class Lot(Model):
    _verbose_name = "Lot/Serial Number"
    _track = True
    _order_by = ["name ASC"]
    _unique_together = [("name", "product")]
    # Once a lot exists it identifies physical goods that have already moved, so its
    # identity (number, product, type) is fixed. `reference` is not identity — it's the
    # operator's own note-to-self about where the batch came from, and it is routinely
    # learned or corrected after the goods are received, so it stays editable for life.
    # Two mutually-exclusive freeze rules, because `lot_state` is editable in every state
    # except Recalled. They cannot be one rule: a field stays writable if ANY matching rule
    # exempts it, so a blanket "always" rule exempting `lot_state` would defeat a second
    # rule freezing it. Keying rule A on "not Recalled" means exactly one rule ever matches.
    _controlled_edits = [
        {
            "rows": False,
            "id": "lot_identity",
            "condition": "Q(id__isnull=False, lot_state__neq='Recalled')",
            "exclusions": [
                "reference", "expiration_date", "alert_date", "manufacturing_date",
                "removal_date", "lot_state",
                # Derived from the lot's moves and its product — they change as it ships.
                "delivered_to", "delivered_on", "warranty_end",
            ],
        },
        {
            "rows": False,
            # A recall is a safety decision about goods already in customers' hands, so it
            # is not undone by an ordinary field write from an import, a script or the
            # generic API. `lot_state` is absent from these exclusions — i.e. frozen — and
            # `action_reinstate` is the only way back.
            "id": "lot_recalled",
            "condition": "Q(lot_state='Recalled')",
            "exclusions": [
                "reference", "expiration_date", "alert_date", "manufacturing_date",
                "removal_date", "delivered_to", "delivered_on", "warranty_end",
            ],
        },
    ]

    name = Char(
        max_length=100,
        required=True,
        description="Lot/Serial Number",
        hint="Unique identifier for this lot or serial number",
    )
    product = ManyToOne(
        "Product",
        related_name="lots",
        required=True,
        description="Product",
        on_delete="CASCADE",
    )
    company = ManyToOne(
        "Company",
        related_name="lots",
        description="Company",
        on_delete="CASCADE",
        hint="Leave blank to share this lot across companies (the usual case — which "
        "company holds the goods is recorded on the stock, not on the lot)",
    )
    # Not stamped with the creating user's company, and not required.
    #
    # A lot or serial identifies a physical batch of goods. WHICH company holds that batch
    # is already recorded by the stock itself: StockLevel, StockLedger, CostLayer,
    # TransferLine and LotTraceability all derive their company from the location the goods
    # sit in. The lot claiming a company of its own could only ever agree with them by
    # coincidence — and it didn't: a user whose default company was A, receiving goods into
    # company B's warehouse, created a lot belonging to A holding stock belonging to B.
    #
    # Leaving it blank also makes an intercompany transfer coherent: one lot record, with
    # stock levels in both companies, instead of the goods sitting in B while the lot that
    # identifies them belongs to A.

    # The product's tracking decides it (`compute_lot_type`); a caller may still say.
    lot_type = Selection(
        choices=["Lot", "Serial"],
        max_length=20,
        description="Type",
        hint="Lot: Can have multiple units.\nSerial: Unique single unit.",
        calculate="compute_lot_type",
        store=True,
        readonly=False,
    )
    reference = Char(
        max_length=255,
        description="Internal Reference",
        hint="Optional internal reference code",
        searchable=True,
    )

    # Dates
    # The expiry dates follow from the product's shelf life (`compute_expiry_dates`) on
    # every path — a receipt, the produce wizard, a scan, an import, the form.
    expiration_date = Date(
        description="Expiration Date",
        hint="Date when the lot expires",
        calculate="compute_expiry_dates",
        store=True,
        readonly=False,
    )
    alert_date = Date(
        description="Alert Date",
        hint="Date to trigger an expiration alert",
        calculate="compute_expiry_dates",
        store=True,
        readonly=False,
    )
    manufacturing_date = Date(
        description="Manufacturing Date",
        hint="Date when the lot was manufactured",
    )
    removal_date = Date(
        description="Removal Date",
        hint="Date when the lot should be removed from stock",
        calculate="compute_expiry_dates",
        store=True,
        readonly=False,
    )
    lot_state = Selection(
        choices=["Active", "On Hold", "Released", "Recalled"],
        default="Active",
        max_length=20,
        description="Status",
        hint=(
            "Active: available for use.\n"
            "On Hold: blocked pending inspection.\n"
            "Released: cleared after hold.\n"
            "Recalled: blocked from picking; only an Inventory Manager can lift it, and the lot returns to On Hold rather than straight to Active."
        ),
    )

    # The product's unit, read through for display: the on-hand figure is meaningless
    # without it, and its rounding is what says how many decimals that figure has (2 kg
    # is not 2.000 kg, and a serialized unit is whole).
    uom = ManyToOne(
        "UoM",
        related_name="lots",
        related_field="product__uom",
        store=False,
        on_delete="SET NULL",
        description="Unit",
    )

    # Computed: quantity on hand for this lot
    qty_on_hand = Float(
        default=0.0,
        precision="uom__rounding",
        suffix_field="uom",
        description="On Hand",
        calculate="compute_qty_on_hand",
        store=False,
    )
    # Who has it and since when — the customer the lot or serial was last delivered to, read
    # off its own move history (`compute_delivery`), and so the warranty that follows from it.
    # Stored, because the portal finds a customer's products by it and a record rule cannot
    # filter on a value that is not a column.
    delivered_to = ManyToOne(
        "Contact",
        related_name="delivered_lots",
        description="Delivered To",
        hint="The customer this lot or serial was last delivered to. Cleared when it comes back.",
        calculate="compute_delivery",
        store=True,
        on_delete="SET NULL",
    )
    delivered_on = Date(
        description="Delivered On",
        calculate="compute_delivery",
        store=True,
    )
    warranty_end = Date(
        description="Warranty Until",
        hint="The delivery date plus the product's warranty.",
        calculate="compute_warranty_end",
        store=True,
    )
    warranty_status = Selection(
        choices=["Under Warranty", "Warranty Expired"],
        description="Warranty",
        calculate="compute_warranty_status",
        store=False,
    )
    # Read where the product is, for a reader who may not open products (a customer in the
    # portal): stored with the lot, so showing it needs no access to the catalogue.
    product_name = Char(
        max_length=255,
        description="Product Name",
        related_field="product__name",
        store=True,
    )

    # What this lot's stock is carried at, in the books of the company being acted for.
    # A lot is usually shared, but its VALUE is never: each company values the units it
    # holds in its own currency, so one figure across companies would add up currencies.
    # Read off the cost layers, which already keep each lot's receipts apart — under FIFO a
    # lot is issued at its own receipts' cost (`CostLayer._deplete_pool`), so this is the
    # cost a delivery of it will take.
    currency = ManyToOne(
        "Currency",
        related_name="lots",
        description="Currency",
        calculate="compute_stock_value",
        store=False,
        on_delete="SET NULL",
    )
    stock_value = Monetary(
        description="Stock Value",
        currency_field="currency",
        calculate="compute_stock_value",
        store=False,
        hint="What this lot's stock on hand is carried at, landed costs included.",
    )
    unit_cost = Monetary(
        description="Unit Cost",
        currency_field="currency",
        calculate="compute_stock_value",
        store=False,
        hint="Stock value divided by the quantity on hand.",
    )
    is_expired = Boolean(
        default=False,
        description="Is Expired",
        calculate="compute_expiration_state",
        store=False,
    )
    expires_soon = Boolean(
        default=False,
        description="Expires Soon",
        calculate="compute_expiration_state",
        store=False,
    )

    @Model.calculate("stock_levels__quantity")
    async def compute_qty_on_hand(self):
        """What of this lot is physically held — in storage, a group or in transit.

        Not a plain sum of its stock levels: the booking counterparts carry rows too.
        Manufacturing books a run's output OUT of the Production location (leaving it
        negative) and consumption INTO it, so a lot made in-house summed to zero and a
        consumed component lot still counted what production had used. One grouped
        query for the whole page, over the same location types the stock checks use.
        """
        ids = [record.id for record in self if record.id]
        on_hand = {}
        if ids:
            rows = await (
                get_model("StockLevel")
                .filter(lot__in=ids, location__location_type__in=list(_PHYSICAL_LOCATION_TYPES))
                .order_by()
                .annotate(on_hand=Sum("quantity"))
                .group_by("lot__id")
                .all()
            )
            on_hand = {row["lot__id"]: row.get("on_hand") or 0 for row in rows}
        for record in self:
            record.qty_on_hand = on_hand.get(record.id, 0)

    # =========================================================================
    # DELIVERY & WARRANTY
    # =========================================================================

    async def _customer_holdings(cls, lot_ids):
        """{lot_id: {contact_id: delivered_on}} — who holds each lot now, and since when.

        Replays each lot's moves across the customer boundary in order: a move into a
        Customer location gives the transfer's contact the goods (the latest delivery
        sets the date — a resold unit's warranty starts again), a move back out of one
        takes them away from that contact. A serial ends with at most one holder; a lot
        shipped to several customers keeps each of them. The ONE answer to "who received
        this", read by the stored fields below and by `warranty_end_for`.
        """
        holdings = {lot_id: {} for lot_id in lot_ids}
        if not lot_ids:
            return holdings
        entries = await (
            get_model("LotTraceability")
            .filter(
                Q(location_to__location_type="Customer") | Q(location_from__location_type="Customer"),
                lot__in=list(lot_ids),
            )
            .prefetch_related("transfer", "location_to")
            .order_by("move_date ASC", "id ASC")
            .all()
        )
        for entry in entries:
            contact_id = entry.transfer.contact_id if entry.transfer else None
            held = holdings[entry.lot_id]
            if entry.location_to and entry.location_to.location_type == "Customer":
                if contact_id:
                    held[contact_id] = entry.move_date.date()
            elif contact_id:
                held.pop(contact_id, None)
            elif len(held) == 1:
                # A return with no contact on it can only be from the one customer holding it.
                held.clear()
        return holdings

    @Model.calculate("traceability_entries", "traceability_entries__move_date")
    async def compute_delivery(self):
        """The customer who received the lot most recently, and when."""
        holdings = await get_model("Lot")._customer_holdings([record.id for record in self if record.id])
        contact_ids = {cid for held in holdings.values() for cid in held}
        contacts = {}
        if contact_ids:
            contacts = {c.id: c for c in await get_model("Contact").filter(id__in=list(contact_ids)).all()}
        for record in self:
            held = holdings.get(record.id) or {}
            if held:
                contact_id, delivered_on = max(held.items(), key=lambda item: item[1])
                record.delivered_to = contacts.get(contact_id)
                record.delivered_on = delivered_on
            else:
                record.delivered_to = None
                record.delivered_on = None

    @Model.calculate("delivered_on", "product", "product__warranty_months")
    async def compute_warranty_end(self):
        await self.fetch_related("product")
        for record in self:
            months = record.product.warranty_months if record.product else 0
            record.warranty_end = _add_months(record.delivered_on, months)

    @Model.calculate("warranty_end", "company")
    async def compute_warranty_status(self):
        """Blank when there is no warranty to speak of (never delivered, or the product
        carries none)."""
        for record in self:
            if not record.warranty_end:
                record.warranty_status = None
                continue
            current = record.warranty_end >= await company_today(record.company_id)
            record.warranty_status = "Under Warranty" if current else "Warranty Expired"

    async def warranty_end_for(self, contact):
        """When this lot's warranty ends for `contact`, or None if it is not covered for them.

        A repair or a visit names a customer, and for a lot shipped to several customers each
        is covered from their own delivery. A person counts as their company: a unit
        delivered to Acme is covered when Acme's buyer brings it in, and the other way round.
        """
        if not contact:
            return None
        await self.fetch_related("product")
        months = self.product.warranty_months if self.product else 0
        if not months:
            return None
        contact_id = contact if isinstance(contact, int) else contact.id
        record = await get_model("Contact").filter(id=contact_id).first()
        family = {contact_id} | ({record.parent_id} if record and record.parent_id else set())
        held = (await get_model("Lot")._customer_holdings([self.id]))[self.id]
        dates = []
        if held:
            holders = await get_model("Contact").filter(id__in=list(held)).all()
            for holder in holders:
                if holder.id in family or (holder.parent_id and holder.parent_id in family):
                    dates.append(held[holder.id])
        if not dates:
            return None
        return _add_months(max(dates), months)

    async def covers(self, contact, on_date):
        """Whether this lot is under warranty for `contact` on `on_date`."""
        end = await self.warranty_end_for(contact)
        return bool(end and on_date <= end)

    @Model.calculate("stock_levels__quantity")
    async def compute_stock_value(self):
        """Stock value and unit cost of each lot on the page — one grouped query over the
        cost layers still holding stock, in the company being acted for."""
        env = env_ctx.get()
        company = await get_model("Company").filter(id=env.company_id).prefetch_related("currency").first()
        ids = [record.id for record in self if record.id]
        totals = {}
        if ids and company:
            rows = await (
                get_model("CostLayer")
                .filter(
                    # A layer at a location no company owns is valued in the books of
                    # whoever holds the stock there — the company being acted for.
                    Q(company=company.id) | Q(company__isnull=True),
                    lot__in=ids,
                    remaining_qty__gt=0,
                    location__location_type__in=list(_PHYSICAL_LOCATION_TYPES),
                )
                .order_by()
                .annotate(value=Sum("remaining_value"), qty=Sum("remaining_qty"))
                .group_by("lot__id")
                .all()
            )
            totals = {row["lot__id"]: (row.get("value") or 0, row.get("qty") or 0) for row in rows}
        for record in self:
            value, qty = totals.get(record.id, (0, 0))
            record.currency = company.currency if company else None
            record.stock_value = value
            record.unit_cost = value / qty if qty else 0

    @Model.calculate("expiration_date", "alert_date", "company")
    async def compute_expiration_state(self):
        for record in self:
            # Read on the lot's own company's day; a shared lot (the usual case) on the day
            # of the company being acted for — the one whose stock the reader is looking at.
            today = await company_today(record.company_id)
            record.is_expired = bool(record.expiration_date and record.expiration_date < today)

            if record.alert_date:
                record.expires_soon = record.alert_date <= today
            elif record.expiration_date:
                record.expires_soon = record.expiration_date <= (today + timedelta(days=30))
            else:
                record.expires_soon = False

    @Model.validate("lot_type", "product")
    async def validate_lot_type_matches_tracking(self):
        """Ensure lot type matches product tracking setting."""
        if self.product:
            await self.fetch_related("product")
            if self.product.tracking == "Serial" and self.lot_type != "Serial":
                raise UserError("This product uses serial number tracking. Lot type must be 'Serial'.")
            elif self.product.tracking == "Lot" and self.lot_type != "Lot":
                raise UserError("This product uses lot tracking. Lot type must be 'Lot'.")

    # =========================================================================
    # DERIVED FROM THE PRODUCT
    # =========================================================================
    # A lot's type and its expiry dates are the product's to decide, so they hold however
    # the lot is born — receipt validation, the produce wizard, a barcode scan, an import,
    # the API, the form. They used to be stamped in `create()` with a copy in the form's
    # product effect that previewed them. Each is the caller's once given (editable
    # computes).

    @Model.calculate("product")
    async def compute_lot_type(self):
        """Lot or Serial, as the product tracks. A product that tracks neither leaves what
        the lot was given (a lot, unless somebody said otherwise)."""
        await self.fetch_related("product")
        for lot in self:
            tracking = lot.product.tracking if lot.product else None
            lot.lot_type = tracking if tracking in ("Lot", "Serial") else (lot.lot_type or "Lot")

    @Model.calculate("product", "manufacturing_date", "company")
    async def compute_expiry_dates(self):
        """The shelf-life dates, filling BLANKS only (`derive_expiry_dates`).

        A date typed off the carton is never replaced — not by picking the product, and not
        by a manufacturing date learned later: the operator reading the printed label knows
        more than a shelf-life default does.
        """
        await self.fetch_related("product")
        for lot in self:
            derived = derive_expiry_dates(
                lot.product,
                today=await company_today(lot.company_id),
                expiration_date=lot.expiration_date,
                manufacturing_date=lot.manufacturing_date,
                alert_date=lot.alert_date,
                removal_date=lot.removal_date,
            )
            lot.expiration_date = derived.get("expiration_date", lot.expiration_date)
            lot.removal_date = derived.get("removal_date", lot.removal_date)
            lot.alert_date = derived.get("alert_date", lot.alert_date)

    async def report_label_data(self):
        """Extra context for the lot/serial label report.

        Builds a GS1 element string (AI 01 GTIN + 17 expiry + 10 lot/serial) when the
        product carries a numeric barcode, so the label can print a single GS1 Data
        Matrix that resolves to product+lot+expiry in one scan. The renderer adds the
        leading FNC1; only the last AI (10) is variable so no internal separators are
        needed. Falls back to a plain Code-128 of the lot name when there is no GTIN.
        """
        await self.fetch_related("product")
        product = self.product
        gs1 = None
        if product and product.barcode and product.barcode.isdigit():
            parts = ["01" + product.barcode.zfill(14)]
            if self.expiration_date:
                parts.append("17" + self.expiration_date.strftime("%y%m%d"))
            parts.append("10" + (self.name or ""))
            gs1 = "".join(parts)
        return {
            "gs1_barcode": gs1,
            "product_label_name": product.name if product else "",
        }

    async def create(cls, records):
        # A blank type or date handed in is "no value", not an answer: the receipt and
        # produce paths pass whatever the operator entered, usually nothing. Left out, it is
        # derived from the product (`compute_lot_type`, `compute_expiry_dates`).
        for record in records:
            for name in ("lot_type", "expiration_date", "alert_date", "removal_date"):
                if name in record and not record[name]:
                    record.pop(name)
        return await super().create(records)

    async def _pickable_scope(cls, line_id):
        """Which lots the pick on transfer line ``line_id`` may take, and how much each has.

        Returns ``(filter_q, available_by_lot_id)``, or ``(None, {})`` for no narrowing at all.

        Keyed on `_draws_from_stock`, NOT on whether the line reserves. A "To Order" plan and
        a `None`-policy transfer type hold no reservation and still pick off our shelves, so
        their lot cell is as much a choice of which stock leaves as any other pick's. The
        cases that genuinely have nothing to scope by are a receipt (the lot does not exist
        yet and is named rather than chosen) and a return (the goods are coming back from the
        counterparty's location).
        """
        TransferLine = get_model("TransferLine")
        StockReservation = get_model("StockReservation")

        try:
            line_id = int(line_id)
        except (TypeError, ValueError):
            return None, {}

        line = await TransferLine.filter(id=line_id).first()
        if not line:
            return None, {}
        await line.fetch_related(
            "transfer", "product_variant", "owner", "source_location", "lot", "reservation"
        )
        transfer = line.transfer
        if not transfer or not line.product_variant:
            return None, {}
        await transfer.fetch_related("transfer_type", "source_location")
        if not line._draws_from_stock(transfer):
            return None, {}

        location = line.source_location or transfer.source_location
        if not location:
            # Nowhere to pick from — the save says so in words. A picker that silently
            # emptied itself instead would leave the user with no way to reach that message.
            return None, {}

        # Reading stock to SCOPE the picker is the same bookkeeping the reservation itself
        # does under `elevate()`: a salesperson editing a delivery line holds no
        # inventory-ledger ACLs, and the pick they are about to make is allowed regardless.
        with elevate():
            levels, _company = await StockReservation.pickable_stock_levels(
                line.product_variant, location, owner=line.owner
            )

        # `available > 0` is reserve_stock's own test for a level worth taking from, so the
        # options offered and the levels allocated cannot disagree.
        available = {}
        for level in levels:
            if not level.lot:
                continue
            spare = level.quantity - level.reserved_quantity
            if spare > 0:
                available[level.lot.id] = available.get(level.lot.id, 0.0) + spare
        # The lot the line already holds has no spare stock left — its own reservation is
        # what consumed it — so availability alone would drop the current value out of its
        # own picker, which reads as the field having been cleared. What that reservation
        # holds counts as available TO THIS LINE, because it already belongs to it.
        if line.lot:
            held = line.reservation
            if held:
                await held.fetch_related("lot")
            own = held.quantity if held and held.lot and held.lot.id == line.lot.id else 0.0
            available[line.lot.id] = available.get(line.lot.id, 0.0) + own
        return Q(id__in=sorted(available)), available

    async def name_search(cls, term=None, limit=None, filters=None, operator="icontains"):
        # A lot picker that names the transfer line it sits on (`ctx: {pick_line: "[id]"}`)
        # is narrowed to the lots that pick can actually take — which lots have unreserved
        # stock in the bin the line draws from, minus those on hold or recalled. Scoping it
        # by product alone offered every lot ever created for that product, most of which
        # the save then refused. Every other Lot picker sends no such ctx and is unaffected.
        line_id = name_search_ctx.get().get("pick_line")
        available = {}
        if line_id:
            filter_q, available = await cls._pickable_scope(line_id)
            if filter_q is not None:
                filters = (filters & filter_q) if filters is not None else filter_q
        instances = await super().name_search(term=term, limit=limit, filters=filters, operator=operator)

        # How much each lot has, ON the option. Which lot to take from is a decision about
        # quantity, and a bare list of numbers cannot inform it — a picker that offers a lot
        # holding 3 for a line of 60 is technically right (part of a split may take 3) and
        # tells the user nothing about why the save is about to refuse the other 57.
        for instance in instances:
            spare = available.get(instance.id)
            if spare is not None:
                instance.display_name = t(
                    "{lot} · {qty} available", lot=instance.display_name, qty=f"{spare:g}"
                )
        return instances

    # =========================================================================
    # EXPIRY ALERTS
    # =========================================================================

    async def run_expiry_alerts(cls):
        """Daily job: a to-do for each lot with stock left that has reached its alert date.

        Run per company, because a lot is usually shared but the stock — and so who must
        act on it — belongs to the company holding it. The to-do goes to the company's
        Expiry Alerts To user, or to every Inventory Manager allowed in that company when
        the setting is blank. Its due date is the expiry date (the alert date when there is
        none), which is also what makes the job idempotent: a lot already has a to-do for
        that person and that date, done or not, so it is raised once — and re-dating the lot
        raises a new one.
        """
        Company = get_model("Company")
        # The to-dos are system-raised: nobody is acting, so no ACL of theirs applies.
        with elevate():
            for company in await Company.filter().all():
                with as_company(company.id):
                    await cls._raise_expiry_alerts(company.id)

    async def _raise_expiry_alerts(cls, company_id):
        today = await company_today(company_id)
        levels = await (
            get_model("StockLevel")
            .filter(
                company=company_id,
                quantity__gt=0,
                lot__isnull=False,
                lot__alert_date__lte=today,
                location__location_type__in=list(_PHYSICAL_LOCATION_TYPES),
            )
            .all()
        )
        lot_ids = sorted({level.lot_id for level in levels})
        if not lot_ids:
            return
        lots = await cls.filter(id__in=lot_ids).prefetch_related("product").all()

        User = get_model("User")
        configured = await get_model("Configuration").get_config("inventory_expiry_alert_user", company_id)
        if configured:
            assignees = await User.filter(id=configured, active=True).all()
        else:
            assignees = await User.filter(
                groups__identifier="inventory_manager_group",
                allowed_companies__id=company_id,
                active=True,
            ).all()
        if not assignees:
            return

        Activity = get_model("Activity")
        to_do = await get_model("ActivityType").resolve_shipped("activity_to_do")
        from fullfinity.engine.jinja_filters import get_language_locale

        for assignee in assignees:
            # Read by one person, so written in their language.
            code, _direction = await get_language_locale(env_ctx.get(), language_id=assignee.language_id)
            token = language_ctx.set(code)
            try:
                for lot in lots:
                    deadline = lot.expiration_date or lot.alert_date
                    raised = await Activity.filter(
                        model="Lot", record=lot.id, assigned_to=assignee.id, deadline=deadline
                    ).first()
                    if raised:
                        continue
                    await Activity.create(
                        name=t(
                            "Expiring: {lot} ({product})",
                            lot=lot.name,
                            product=lot.product.name if lot.product else "",
                        ),
                        description=t(
                            "This lot reaches its expiry on this to-do's due date and still has "
                            "stock. Sell, use or move what is left before then."
                        ),
                        activity_type=to_do,
                        model="Lot",
                        record=lot.id,
                        deadline=deadline,
                        assigned_to=assignee,
                    )
            finally:
                language_ctx.reset(token)

    async def action_open_traceability(self):
        """Every move of this lot/serial, internal ones included, as a flat list.

        Read as written: `TransferMove.record` writes the history row in the same
        operation as the move, and it is the only writer of moves. (This used to rebuild
        the lot's history on every open, which made the list a copy repaired on read.)
        """
        return await get_action(
            identifier="lot_traceability_action",
            global_filter=f"Q(lot__id__eq={self.id})",
        )

    # =========================================================================
    # TRACE — backward to where a lot came from, forward to where it went
    # =========================================================================

    async def _trace_links(self, direction):
        """The other lots this lot is linked to in `direction` ("Backward"/"Forward").

        A list of ``{"name", "kind", "date", "reference", "lots": [(lot, qty, uom)]}``
        groups — one per document that joined them. Base inventory joins no lots to
        each other (a lot keeps its identity through every move), so this is empty here;
        manufacturing answers it with the lots an order consumed and produced. Every
        override extends ``super()``'s list.
        """
        return []

    async def traced_lots(self, direction="Forward"):
        """This lot and every lot reachable from it through `_trace_links` — forward, every
        lot made (at any depth) from it. The set a recall must reach."""
        found = {self.id: self}
        frontier = [self]
        while frontier:
            current = frontier.pop()
            for link in await current._trace_links(direction):
                for other, _qty, _uom in link["lots"]:
                    if other and other.id not in found:
                        found[other.id] = other
                        frontier.append(other)
        return list(found.values())

    async def _open_trace(self, direction):
        return await get_action(
            identifier="lot_trace_action",
            ctx={"lot_id": self.id, "active_id": self.id, "direction": direction},
        )

    async def action_trace_backward(self):
        """Where this lot came from — its receipts, and what it was made from."""
        return await self._open_trace("Backward")

    async def action_trace_forward(self):
        """Where this lot went — its deliveries, and everything made from it."""
        return await self._open_trace("Forward")

    async def action_view_stock_levels(self):
        """Where this lot physically is — its on-hand broken down by location."""
        return await get_action(
            identifier="stock_level_action",
            global_filter=f"Q(lot__id__eq={self.id})",
        )

    async def action_hold(self):
        """Put lot on hold — blocks it from being reserved or picked."""
        if self.lot_state not in ["Active", "Released"]:
            raise UserError(
                t(
                    "Cannot put lot '{lot}' on hold: current status is '{status}'.",
                    lot=self.name,
                    status=self.lot_state,
                )
            )
        await self.update(lot_state="On Hold")

    async def action_release(self):
        """Release a held lot back to Active — resumes normal availability."""
        if self.lot_state != "On Hold":
            raise UserError(
                t(
                    "Cannot release lot '{lot}': current status is '{status}' (must be 'On Hold').",
                    lot=self.name,
                    status=self.lot_state,
                )
            )
        await self.update(lot_state="Active")

    async def action_recall(self):
        """Recall this lot AND every lot made from it — blocked from being reserved or picked.

        A recalled component does not stop being a problem when it is built into
        something: a finished serial containing it is just as affected, so the recall
        reaches every lot `traced_lots("Forward")` finds, at any depth. A lot already
        recalled is left as it is.

        Returns the forward trace, which lists every delivery of the lot and of
        everything made from it, with the customer who received it — the people to
        contact. (It used to list only this lot's own deliveries, so customers who
        received a finished product built from it were missing.)

        A recall freezes `lot_state` (see `_controlled_edits`): from here the only
        transition is `action_reinstate`, and only an Inventory Manager may take it —
        lot by lot, because clearing a component does not by itself clear what was
        made from it.
        """
        affected = [lot for lot in await self.traced_lots("Forward") if lot.lot_state != "Recalled"]
        if affected:
            await get_model("Lot").update(affected, lot_state="Recalled")
        return await self._open_trace("Forward")

    async def action_reinstate(self):
        """Lift a recall — the one route out of Recalled.

        Recalls do get lifted (the batch is investigated and cleared), so the state is
        not a dead end. It is guarded in three ways instead:

        * only an Inventory Manager may take it — `groups:` on the button hides it for
          everyone else, but that is client-side, so the authority is checked HERE, where
          a direct API call also has to pass;
        * it lands on **On Hold**, not Active — lifting a recall can never by itself put
          the goods back into a picking, because On Hold stock is still excluded from
          reservation. Someone must separately Release it, which is a second decision;
        * `lot_state` is frozen on a Recalled lot, so this method is the only writer —
          hence the scoped `elevate()`, which is where that freeze is deliberately lifted
          after the authority check above has passed.

        `_track` records the transition (who, when, from what) on the lot's messages, so
        the recall and its lifting read as one history.
        """
        env = env_ctx.get()

        if self.lot_state != "Recalled":
            raise UserError(
                t(
                    "Cannot reinstate lot '{lot}': current status is '{status}' (must be 'Recalled').",
                    lot=self.name,
                    status=self.lot_state,
                )
            )

        # `group_names` is the implied closure, so an administrator (who implies Inventory
        # Manager) passes without a separate core_admin test.
        if "inventory_manager_group" not in env.user_data.get("group_names", []):
            raise AccessError(
                t(
                    "Only an Inventory Manager can lift the recall on lot '{lot}'.",
                    lot=self.name,
                )
            )

        with elevate():
            await self.update(lot_state="On Hold")
