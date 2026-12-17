# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from datetime import datetime, timedelta, timezone

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.fielddeck import apply_list_captures, serialize_list_captures
from fullfinity.engine.utils import get_current_user_group_identifiers, round_float

from ._geocoding import geocode_address, contact_address_string

# A forgotten on-site timer must not accrue an absurd span.
MAX_WORK_HOURS = 16.0


def _now():
    """Naive UTC now, matching how the platform stores Datetime values."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _utc_iso(value):
    """A stored (naive UTC) datetime as ISO text that SAYS it is UTC. Without the marker a
    browser reads it as its own local time — the On-Site app showed every job at the wrong
    hour and a just-started timer hours long, everywhere but UTC."""
    if not value:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def _as_datetime(value):
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            return None
    return None



# Who sees technicians' live positions: dispatchers (the app's User group; managers imply it).
DISPATCH_GROUP = "field_service_user_group"
DISPATCHER_TOKENS_TTL_SECONDS = 30

class FieldServiceOrder(Model):
    """A field service job — dispatch a technician to a customer *site*.

    Lifecycle: **Draft → Scheduled → En Route → On Site → Done** (or **Cancelled**).
    The technician runs an offline-capable on-site worksheet: a Start/Stop timer that
    books labor hours, spare **Part** lines consumed from stock, a customer signature,
    and one-shot GPS geo-stamps captured on the En Route / On Site transitions. Billable
    part and labor lines invoice to the customer exactly as a repair order does.
    """

    _verbose_name = "Field Service Order"
    # Unique within the COMPANY, matching how it is numbered: each company
    # counts its own, so two may hold the same reference.
    _unique_together = [("company", "name")]
    # Numbered from the documents that exist, not a stored counter — see
    # `_numbering`. Scope and period are stated rather than assumed.
    _numbering = {
        "name": {
            "when": "create",
            "sequence": "field_service_order_sequence",
            "date": "scheduled_date",
        },
    }
    _collaborate = True
    _track = True
    _order_by = ["scheduled_date DESC", "name DESC"]
    _controlled_edits = [{
        # Not the lines: a Done order is invoiced afterwards (each line gets its invoice line),
        # and cancelling one reverses its part moves onto the lines — both after the state moved.
        "rows": False,
        # `applied_visit_uuids` is the offline sync's own ledger: it is written as the LAST
        # step of applying a visit, after Complete Job made the order Done — locked, every
        # On-Site completion by a real user was refused ("Applied Visits is locked").
        "exclusions": ["state", "applied_visit_uuids"],
        "condition": "Q(state__in=['Done', 'Cancelled'])",
    }]

    # Unique: this is the document's identity. Nothing refused a second row carrying
    # the same number, so a concurrency bug in the generator went unnoticed until two
    # orders turned up as SO-2026-00022. The engine fills it from `_numbering` before the
    # row is written, and the column carries NO `default=`: `_fill_numbered_fields` skips
    # a column that already holds a value, so a "Draft" placeholder is what every row
    # would land with — and the second one dies on this constraint.
    name = Char(max_length=100, description="Reference", readonly=True, index=True)
    state = Selection(
        choices=["Draft", "Scheduled", "En Route", "On Site", "Done", "Cancelled"],
        default="Draft",
        description="Status",
        clone=False,
    )
    priority = Selection(
        choices=["Low", "Normal", "High", "Urgent"],
        default="Normal",
        description="Priority",
    )

    # === Customer & site ===
    contact = ManyToOne(
        "Contact",
        related_name="field_service_orders",
        required=True,
        description="Customer",
        on_delete="RESTRICT",
        # An order is raised for a customer, and for the company or person who
        # HOLDS the account — a child address is a delivery point, not a payer.
        filter="Q(is_customer=True) & Q(parent__isnull=True) & Q(entity_type__neq='Address')",
    )
    service_address = ManyToOne(
        "Contact",
        related_name="field_service_orders_site",
        description="Service Address",
        on_delete="SET NULL",
        hint="Where the work happens — the site the technician is dispatched to.",
        # An address ON this customer (or the customer themselves) — never another
        # customer's address.
        filter="(Q(parent=contact) & (Q(is_shipping=True) | Q(entity_type='Person'))) | Q(id=contact)",
        calculate="compute_addresses",
        store=True,
        readonly=False,
    )
    service_latitude = Float(nullable=True, description="Site Latitude", clone=False)
    service_longitude = Float(nullable=True, description="Site Longitude", clone=False)
    invoice_address = ManyToOne(
        "Contact",
        related_name="field_service_orders_invoice",
        description="Invoice Address",
        on_delete="SET NULL",
        filter="(Q(parent=contact) & (Q(is_billing=True) | Q(entity_type='Person'))) | Q(id=contact)",
        calculate="compute_addresses",
        store=True,
        readonly=False,
    )
    payment_terms = ManyToOne(
        "PaymentTerm",
        related_name="field_service_orders",
        description="Payment Terms",
        on_delete="SET NULL",
        calculate="compute_payment_terms",
        store=True,
        readonly=False,
    )
    tax_rule = ManyToOne(
        "TaxRule",
        related_name="field_service_orders",
        description="Tax Rule",
        on_delete="SET NULL",
        calculate="compute_tax_rule",
        store=True,
        readonly=False,
    )

    # === Serviced item (optional) ===
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="field_service_orders",
        description="Serviced Product",
        on_delete="RESTRICT",
        hint="The installed item being serviced, if it was sold through the system.",
        filter="Q(active=True)",
    )
    product = ManyToOne(
        "Product",
        related_name="field_service_orders",
        description="Product",
        related_field="product_variant__product",
        store=False,
        on_delete="SET NULL",
    )
    lot = ManyToOne(
        "Lot",
        related_name="field_service_orders",
        description="Lot/Serial",
        on_delete="SET NULL",
        filter="Q(product=product)",
    )
    sale_order = ManyToOne(
        "SaleOrder",
        related_name="field_service_orders",
        description="Sale Order",
        on_delete="SET NULL",
        hint="The order this item was originally sold on, for traceability.",
        filter="Q(contact=contact)",
    )
    under_warranty = Boolean(
        default=False,
        description="Under Warranty",
        hint="Covered by warranty — its part and labor lines are not billed unless you mark one billable.",
    )
    service_description = Text(
        description="Work Requested",
        hint="What the customer asked for / what needs doing on site.",
    )
    complaint = Text(
        description="Reported Problem",
        hint="What the customer reports is wrong.",
    )
    resolution = Text(
        description="Work Performed",
        hint="What the technician did on site (goes on the worksheet).",
    )

    # === Dispatch ===
    team = ManyToOne(
        "FieldServiceTeam",
        related_name="orders",
        description="Team",
        on_delete="SET NULL",
        default=lambda self: self._default_team(),
    )
    technician = ManyToOne(
        "User",
        related_name="field_service_orders",
        description="Technician",
        on_delete="SET NULL",
        filter="Q(groups__identifier='core_internal')",
    )
    tags = ManyToMany(
        "FieldServiceTag",
        related_name="orders",
        through="FkFieldServiceOrderTag",
        description="Tags",
    )

    # === Schedule ===
    scheduled_date = Datetime(
        description="Scheduled",
        default=lambda self: _now(),
    )
    duration = Float(
        default=1.0,
        description="Duration (hours)",
        hint="Estimated hours on site — sets the length of the calendar slot.",
    )
    scheduled_end = Datetime(
        description="Scheduled End",
        calculate="compute_scheduled_end",
        store=True,
        hint="Planned finish — the scheduled start plus the estimated duration.",
    )

    # === On-site timer ===
    work_started = Datetime(description="Work Started", readonly=True, clone=False)
    work_ended = Datetime(description="Work Ended", readonly=True, clone=False)
    worked_hours = Float(
        default=0.0,
        description="Worked Hours",
        calculate="compute_worked_hours",
        track=True,
        store=True,
        clone=False,
    )

    # === Geo-stamps (one-shot GPS captured on status change) ===
    en_route_lat = Float(nullable=True, description="En Route Latitude", clone=False)
    en_route_lng = Float(nullable=True, description="En Route Longitude", clone=False)
    en_route_at = Datetime(description="En Route At", clone=False)
    on_site_lat = Float(nullable=True, description="On Site Latitude", clone=False)
    on_site_lng = Float(nullable=True, description="On Site Longitude", clone=False)
    on_site_at = Datetime(description="On Site At", clone=False)

    # === Worksheet sign-off ===
    signature = Text(description="Customer Signature", clone=False)
    signed_by = Char(max_length=120, description="Signed By", clone=False)
    photos = JSON(
        default=[],
        description="Proof Photos",
        clone=False,
        hint="Photos captured on site as proof of completion (downscaled data-URLs).",
    )

    # === Stock ===
    warehouse = ManyToOne(
        "Warehouse",
        related_name="field_service_orders",
        required=True,
        description="Warehouse",
        on_delete="RESTRICT",
        default=lambda self: self._default_warehouse(),
    )
    source_location = ManyToOne(
        "Location",
        related_name="field_service_orders_source",
        description="Parts Source Location",
        on_delete="RESTRICT",
        hint="Stock location spare parts are consumed from.",
        filter="Q(warehouse=warehouse) & Q(location_type='Storage')",
        calculate="compute_source_location",
        store=True,
        readonly=False,
    )

    internal_notes = Text(description="Internal Notes")

    company = ManyToOne(
        "Company",
        related_name="field_service_orders",
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="CASCADE",
        required=True,
    )
    currency = ManyToOne(
        "Currency",
        related_name="field_service_orders",
        description="Currency",
        default=lambda self: self._default_currency(),
        on_delete="RESTRICT",
    )

    lines = OneToMany("FieldServiceOrderLine", related_name="order", description="Lines", clone=True)

    # === Totals ===
    untaxed_amount = Monetary(
        description="Untaxed Amount",
        calculate="compute_totals",
        store=True,
        currency_field="currency",
    )
    tax_amount = Monetary(
        description="Taxes",
        calculate="compute_totals",
        store=True,
        currency_field="currency",
    )
    total = Monetary(
        description="Total",
        calculate="compute_totals",
        store=True,
        currency_field="currency",
    )
    invoice_status = Selection(
        choices=["Nothing to Invoice", "To Invoice", "Fully Invoiced", "No Charge"],
        default="Nothing to Invoice",
        description="Invoice Status",
        calculate="compute_invoice_status",
        track=True,
        store=True,
        clone=False,
    )
    invoices_count = Integer(
        description="Invoices",
        calculate="compute_invoices_count",
        store=False,
    )

    # Idempotency ledger for offline visit sync (see submit_visit).
    applied_visit_uuids = JSON(default=[], description="Applied Visits", clone=False)

    # =========================================================================
    # Defaults
    # =========================================================================
    async def _default_currency(self):
        company = await get_user_company(self)
        if company:
            await company.fetch_related("currency")
            return company.currency
        return None

    async def _default_team(self):
        """The company's Default Team setting — configured, or what it resolves to."""
        company = await get_user_company(self)
        if not company:
            return None
        team_id = await get_model("Configuration").get_config("field_service_default_team", company.id)
        return await get_model("FieldServiceTeam").filter(id=team_id).first() if team_id else None

    async def _default_warehouse(self):
        company = await get_user_company(self)
        if not company:
            return None
        return await get_model("Warehouse").default_for(company.id, "field_service_default_warehouse")

    # =========================================================================
    # Lifecycle
    # =========================================================================
    async def create(cls, records):
        # `field_service_order.py`: numbering comes from `_numbering`.
        # Under Warranty is the caller's when given; otherwise the serial and the customer
        # decide it (`_derive_under_warranty`), so an order raised through the API or an
        # import is covered exactly as one typed into the form.
        warranty_given = [("under_warranty" in record) for record in records]
        result = await super().create(records)
        for order, given in zip(result, warranty_given):
            if not given:
                await order._derive_under_warranty(save=True)
        for order in result:
            if not order.currency_id:
                currency = await order._resolve_currency()
                if currency:
                    await order.update(currency=currency)
            # Cheap coordinate seed: if the site contact is already geocoded, copy its
            # coordinates so the job shows on the map immediately. Address geocoding
            # (a network call) is left to the button / backfill cron.
            await order._seed_coords_from_address()
        return result

    async def _resolve_currency(self):
        if self.currency:
            return self.currency
        await self.fetch_related("company", "company__currency")
        if self.company and self.company.currency:
            return self.company.currency
        return await get_model("Currency").filter().order_by("id ASC").first()

    async def _seed_coords_from_address(self):
        if self.service_latitude and self.service_longitude:
            return
        await self.fetch_related("service_address", "contact")
        site = self.service_address or self.contact
        if site and site.latitude and site.longitude:
            await self.update(
                service_latitude=site.latitude,
                service_longitude=site.longitude,
            )

    # =========================================================================
    # Computed fields
    # =========================================================================
    @Model.calculate("scheduled_date", "duration")
    async def compute_scheduled_end(self):
        for record in self:
            start = _as_datetime(record.scheduled_date)
            hours = record.duration
            record.scheduled_end = start + timedelta(hours=hours) if start and hours else start

    @Model.calculate("work_started", "work_ended")
    async def compute_worked_hours(self):
        for record in self:
            started = _as_datetime(record.work_started)
            ended = _as_datetime(record.work_ended)
            if started and ended and ended > started:
                hours = (ended - started).total_seconds() / 3600.0
                record.worked_hours = round(min(hours, MAX_WORK_HOURS), 2)
            else:
                record.worked_hours = 0.0

    @Model.calculate("lines", "lines__subtotal", "lines__price_total", "lines__display_type", "currency")
    async def compute_totals(self):
        for record in self:
            rounding = record.currency.rounding or 0.01 if record.currency else 0.01
            untaxed = 0.0
            total = 0.0
            for line in (record.lines or []):
                if line.display_type not in ("Part", "Labor"):
                    continue
                untaxed += line.subtotal
                total += line.price_total
            record.untaxed_amount = round_float(untaxed, rounding=rounding)
            record.total = round_float(total, rounding=rounding)
            record.tax_amount = round_float(total - untaxed, rounding=rounding)

    @Model.calculate(
        "state", "lines", "lines__billable", "lines__quantity",
        "lines__qty_invoiced", "lines__display_type",
    )
    async def compute_invoice_status(self):
        for record in self:
            billable = [
                l for l in (record.lines or [])
                if l.display_type in ("Part", "Labor") and l.billable
            ]
            if not billable:
                record.invoice_status = "No Charge"
                continue
            to_invoice = any(
                l.quantity - l.qty_invoiced > 0 for l in billable
            )
            if not to_invoice:
                record.invoice_status = "Fully Invoiced"
            elif record.state in ("On Site", "Done"):
                record.invoice_status = "To Invoice"
            else:
                record.invoice_status = "Nothing to Invoice"

    @Model.calculate("lines", "lines__invoice_lines")
    async def compute_invoices_count(self):
        for record in self:
            if not record.id:
                record.invoices_count = 0
                continue
            doc_ids = await record._invoice_ids()
            record.invoices_count = len(doc_ids)

    # =========================================================================
    # Onchange
    # =========================================================================
    # The customer's terms. Editable computes (readonly=False): derived when an order is
    # made without them, kept when somebody sets them, derived again when the customer
    # (or, for the tax rule, the company) changes — on the form and every other path.

    @Model.calculate("contact")
    async def compute_addresses(self):
        """Where the customer is billed and where the technician goes — resolved by Contact
        itself (own address book first, the related company's second, the customer as the
        last resort), so a job bills and dispatches where every other document for this
        customer does. A new customer moves both: a stale service address sends the
        technician to the last customer's site."""
        await self.fetch_related("contact")
        for record in self:
            if not record.contact:
                record.invoice_address = None
                record.service_address = None
                continue
            invoice_addr, site = await record.contact.resolve_purpose_addresses()
            record.invoice_address = invoice_addr
            record.service_address = site

    @Model.calculate("warehouse")
    async def compute_source_location(self):
        """Parts come from the warehouse's own stock location unless somebody says
        otherwise."""
        await self.fetch_related("warehouse", "warehouse__location_stock")
        for record in self:
            record.source_location = record.warehouse.location_stock if record.warehouse else None

    @Model.calculate("contact", "company")
    async def compute_payment_terms(self):
        """The contact's terms, else the company default (PaymentTerm.for_contact)."""
        PaymentTerm = get_model("PaymentTerm")
        for record in self:
            record.payment_terms = await PaymentTerm.for_contact(
                record.contact, "Sale", record.company_id
            )

    @Model.calculate("contact", "company")
    async def compute_tax_rule(self):
        TaxRule = get_model("TaxRule")
        for record in self:
            record.tax_rule = (
                await TaxRule.get_tax_rule(record.contact, record.company) if record.contact else None
            )

    async def update(cls, records, **vals):
        """Every line follows the order's tax rule when it moves. The rule follows the
        customer as an editable compute, so it moves inside this update without being one
        of its vals: compare before and after, never test `in vals`."""
        if "under_warranty" in vals:
            await cls._refuse_warranty_change_once_billed(records, vals["under_warranty"])
        rule_before = {r.id: r.tax_rule_id for r in records}
        result = await super().update(records, **vals)
        TaxRule = get_model("TaxRule")
        for record in records:
            if record.tax_rule_id == rule_before.get(record.id):
                continue
            await record.fetch_related("lines", "tax_rule")
            await TaxRule.rederive_line_taxes(
                record.lines or [], "Sale", record.tax_rule,
                variant_of=lambda line: line.product_variant_id,
            )
        return result

    async def _refuse_warranty_change_once_billed(cls, records, under_warranty):
        """Changing the warranty re-derives every line's Billable flag, which would rewrite
        lines the customer has already been invoiced for. Credit the invoice first."""
        for record in records:
            if bool(record.under_warranty) == bool(under_warranty) or not record.id:
                continue
            if await record._open_invoice_ids():
                raise UserError(
                    "This job has already been invoiced — cancel or credit the invoice "
                    "before changing its warranty."
                )

    async def _derive_under_warranty(self, save=False):
        """Whether the customer's serial is still under its warranty, today — asked of the
        lot (`Lot.covers`), which counts from the day this customer received it."""
        covered = False
        if self.lot_id and self.contact_id:
            lot = await get_model("Lot").filter(id=self.lot_id).first()
            if lot:
                covered = await lot.covers(self.contact_id, await company_today(self.company_id))
        if save:
            if covered and not self.under_warranty:
                await self.update(under_warranty=True)
        else:
            self.under_warranty = covered

    @Model.ui_effect("lot", "contact")
    async def on_lot_or_contact_change(self):
        """Picking the serial (or the customer) says whether it is still covered."""
        await self._derive_under_warranty()

    @Model.ui_effect("tax_rule")
    async def on_tax_rule_change(self):
        """Show every line under the new rule before it is saved (update() does the same
        for every other path — see TaxRule.line_taxes)."""
        await self.fetch_related("lines", "tax_rule")
        TaxRule = get_model("TaxRule")
        for line in self.lines or []:
            if not line.product_variant_id:
                continue
            line.taxes = await TaxRule.line_taxes(line.product_variant_id, "Sale", self.tax_rule)
        # The line amounts and the totals follow the new taxes on their own.

    # =========================================================================
    # Validation
    # =========================================================================
    @Model.validate("product_variant", "lot")
    async def validate_lot_matches_product(self):
        if not self.lot or not self.product_variant:
            return
        await self.fetch_related("lot", "product_variant", "product_variant__product")
        await self.lot.fetch_related("product")
        product = self.product_variant.product
        if self.lot.product and product and self.lot.product.id != product.id:
            raise UserError("The selected serial/lot does not belong to the serviced product.")

    # =========================================================================
    # State transitions
    # =========================================================================
    async def action_schedule(self):
        if self.state != "Draft":
            raise UserError("Only a draft order can be scheduled.")
        if not self.technician:
            raise UserError("Assign a technician before scheduling.")
        if not self.scheduled_date:
            raise UserError("Set a scheduled date before scheduling.")
        await self.update(state="Scheduled")

    async def action_en_route(self, lat=None, lng=None):
        if self.state not in ("Scheduled", "Draft"):
            raise UserError("Only a scheduled order can be marked En Route.")
        vals = {"state": "En Route", "en_route_at": _now()}
        if lat is not None and lng is not None:
            vals["en_route_lat"] = lat
            vals["en_route_lng"] = lng
        await self.update(**vals)

    async def action_arrive(self, lat=None, lng=None):
        if self.state not in ("En Route", "Scheduled"):
            raise UserError("Only an en-route order can be marked On Site.")
        vals = {"state": "On Site", "on_site_at": _now()}
        if lat is not None and lng is not None:
            vals["on_site_lat"] = lat
            vals["on_site_lng"] = lng
        await self.update(**vals)

    async def action_start_work(self):
        if self.state not in ("On Site", "En Route"):
            raise UserError("Start the timer once you're on site.")
        if self.work_started and not self.work_ended:
            raise UserError("The on-site timer is already running.")
        vals = {"work_started": _now(), "work_ended": None}
        if self.state == "En Route":
            vals["state"] = "On Site"
            vals["on_site_at"] = _now()
        await self.update(**vals)

    async def action_stop_work(self):
        if not self.work_started or self.work_ended:
            raise UserError("The on-site timer is not running.")
        await self.update(work_ended=_now())
        await self._sync_timer_labor_line()

    async def action_done(self):
        if self.state not in ("On Site", "En Route"):
            raise UserError("Only an on-site order can be completed.")
        await self._do_done()

    async def _do_done(self):
        """Complete the job: enforce the signature gate, stop a running timer, consume
        parts through stock, and close the order. Shared by the button and offline sync."""
        if await self._signature_required() and not (self.signature or "").strip():
            raise UserError("A customer signature is required before this job can be completed.")
        if await self._photos_required() and not (self.photos or []):
            raise UserError("At least one proof-of-completion photo is required before this job can be completed.")
        if self.work_started and not self.work_ended:
            await self.update(work_ended=_now())
            await self._sync_timer_labor_line()
        # Consuming the parts is stock movement — warehouses, locations, transfers — which a
        # field technician holds no rights to. It is the consequence of completing a job they
        # may complete, so it runs on the system's authority (unelevated, a technician's
        # Complete Job failed on "Field 'warehouse' not fetched" whenever a part was used).
        with elevate():
            await self._execute_part_moves()
        await self.update(state="Done")

    async def action_cancel(self):
        if self.state == "Cancelled":
            raise UserError("This order is already cancelled.")
        # A Done job can still be cancelled (reversing consumed parts) as long as it
        # hasn't been billed — cancel or credit the invoice first if it has. A cancelled
        # invoice bills nobody, so it does not hold the job.
        if await self._open_invoice_ids():
            raise UserError("Cancel the invoice first — this job has already been billed.")
        # Stock movement, on the system's authority for the reason `_do_done` gives.
        with elevate():
            await self._reverse_part_moves()
        await self.update(state="Cancelled")

    async def action_reset_draft(self):
        if self.state != "Cancelled":
            raise UserError("Only a cancelled order can be reset to draft.")
        await self.update(state="Draft")

    async def _signature_required(self):
        Configuration = get_model("Configuration")
        return bool(await Configuration.get_config("field_service_require_signature", self.company_id))

    async def _photos_required(self):
        Configuration = get_model("Configuration")
        return bool(await Configuration.get_config("field_service_require_photos", self.company_id))

    async def _sync_timer_labor_line(self):
        """Maintain the single ``from_timer`` Labor line so booked hours appear as a
        billable labor line without the technician keying it in."""
        await self.fetch_related("lines")
        hours = self.worked_hours
        Line = get_model("FieldServiceOrderLine")
        existing = next((l for l in (self.lines or []) if l.from_timer), None)
        if hours <= 0:
            if existing:
                await existing.delete()
            return
        # Whether it is billed is the line's own answer (warranty → not billed), so a
        # dispatcher who unticks it is not overruled on the next stop of the timer.
        if existing:
            await existing.update(quantity=hours)
        else:
            await Line.create(
                order=self.id,
                display_type="Labor",
                description="On-site labor",
                quantity=hours,
                from_timer=True,
                sequence=900,
            )

    async def action_geocode(self):
        """Resolve the site's coordinates from its address via the configured provider."""
        await self.fetch_related("service_address", "contact")
        site = self.service_address or self.contact
        if not site:
            raise UserError("Set a customer or service address first.")
        address = await contact_address_string(site)
        coords = await geocode_address(address, self.company_id)
        if not coords:
            raise UserError(
                "Could not find coordinates for this address. Check the address or the "
                "geocoding provider in Field Service settings."
            )
        lat, lng = coords
        await self.update(service_latitude=lat, service_longitude=lng)
        # Backfill the contact too, so future jobs at this site are instant.
        if not (site.latitude and site.longitude):
            await site.update(latitude=lat, longitude=lng)

    async def action_create_invoice(self):
        if self.state not in ("On Site", "Done"):
            raise UserError("Complete the on-site work before invoicing it.")
        if self.invoice_status == "No Charge":
            raise UserError("This order has no billable lines.")
        if self.invoice_status == "Fully Invoiced":
            raise UserError("This order is already fully invoiced.")
        with elevate():
            invoice = await self._create_invoice()
        if not invoice:
            if await self._open_invoice_ids():
                raise UserError(
                    "Everything billable is already on a draft invoice — open it from the "
                    "Invoices button and post it."
                )
            raise UserError("Nothing left to invoice on this order.")
        await self.fetch_related("lines")
        return await open_created("FinancialDocument", invoice.id,
                                  t("Draft invoice created for {order}.", order=self.name))

    async def action_view_invoices(self):
        invoice_ids = await self._invoice_ids()
        if not invoice_ids:
            raise UserError("No invoices for this order yet.")
        if len(invoice_ids) == 1:
            return await get_action(model="FinancialDocument", record_id=list(invoice_ids)[0])
        # These ids ARE the answer — see SaleOrder.action_view_invoices.
        return await get_action(
            model="FinancialDocument", global_filter=Q(id__in=list(invoice_ids)), replace_filter=True
        )

    async def action_view_sale_order(self):
        if not self.sale_order:
            raise UserError("This order is not linked to a sale order.")
        await self.fetch_related("sale_order")
        return await get_action(model="SaleOrder", record_id=self.sale_order.id)

    # =========================================================================
    # Stock movement
    # =========================================================================
    async def _resolve_locations(self):
        await self.fetch_related("warehouse", "source_location")
        warehouse = self.warehouse
        if not warehouse:
            raise UserError("Set a warehouse before moving parts.")
        source = self.source_location
        if not source:
            await warehouse.fetch_related("location_stock")
            source = warehouse.location_stock
        if not source:
            raise UserError("This warehouse has no stock location to consume parts from.")
        fs_loc = await warehouse.ensure_field_service_location()
        if not fs_loc:
            raise UserError("Could not resolve the warehouse's Field Service location.")
        return source, fs_loc

    async def _execute_part_moves(self):
        await self.fetch_related("lines")
        part_lines = [
            l for l in (self.lines or []) if l.display_type == "Part" and not l.move_done
        ]
        if not part_lines:
            return
        source, fs_loc = await self._resolve_locations()
        TransferMove = get_model("TransferMove")
        for line in part_lines:
            await line.fetch_related("product_variant", "uom", "lot")
            if not line.product_variant:
                continue
            qty = await line.get_qty_in_product_uom()
            if qty <= 0:
                continue
            if line.operation == "Remove":
                move_source, move_dest = fs_loc, source
            else:
                # Do NOT block completion on stock availability: the technician has
                # physically installed the part on site, so the consumption already
                # happened. Record it even if it drives source stock negative — that
                # negative is the correct signal to replenish the van/warehouse.
                move_source, move_dest = source, fs_loc
            move = await TransferMove.record(
                product_variant=line.product_variant,
                quantity=qty,
                source_location=move_source,
                dest_location=move_dest,
                move_type="Internal",
                lot=line.lot,
                origin=self.name,
                # allow_negative=True ON PURPOSE — and only here, in field consumption.
                # A field close records a part the technician has ALREADY physically
                # installed on site; the goods are gone. Vetoing that on a warehouse
                # on-hand count (the product's normal no-negative policy, correct for
                # sales/picking) would strand the tech mid-job with no way to close.
                # We record the physical truth instead; the resulting negative on-hand is
                # the correct, visible signal to replenish the van/warehouse.
                allow_negative=True,
            )
            await line.update(move_done=True, transfer_move=move)


    async def _reverse_part_moves(self):
        await self.fetch_related("lines")
        moved = [l for l in (self.lines or []) if l.display_type == "Part" and l.move_done]
        if not moved:
            return
        source, fs_loc = await self._resolve_locations()
        TransferMove = get_model("TransferMove")
        for line in moved:
            await line.fetch_related("product_variant", "uom", "lot")
            qty = await line.get_qty_in_product_uom()
            if qty <= 0 or not line.product_variant:
                await line.update(move_done=False, transfer_move=None)
                continue
            if line.operation == "Remove":
                move_source, move_dest = source, fs_loc
            else:
                move_source, move_dest = fs_loc, source
            move = await TransferMove.record(
                product_variant=line.product_variant,
                quantity=qty,
                source_location=move_source,
                dest_location=move_dest,
                move_type="Internal",
                lot=line.lot,
                origin=f"{self.name} (reversal)",
            )
            await line.update(move_done=False, transfer_move=move)

    # =========================================================================
    # Invoicing internals
    # =========================================================================
    async def _open_invoice_ids(self):
        """Invoices for this job that still count — drafts and posted ones, not those that
        were cancelled."""
        ids = await self._invoice_ids()
        if not ids:
            return set()
        docs = await get_model("FinancialDocument").filter(
            Q(id__in=list(ids)) & Q(state__neq="Cancelled")
        ).all()
        return {doc.id for doc in docs}

    async def _invoice_ids(self):
        doc_ids = set()
        await self.fetch_related("lines")
        for line in (self.lines or []):
            await line.fetch_related("invoice_lines")
            for inv_line in (line.invoice_lines or []):
                doc_ids.add(inv_line.financial_document_id)
        return doc_ids

    async def _create_invoice(self):
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        Journal = get_model("Journal")

        await self.fetch_related(
            "lines", "contact", "invoice_address", "company", "currency",
            "payment_terms", "tax_rule", "technician",
        )
        journal = await Journal.resolve_default(self.company_id, "Sale")
        if not journal:
            raise UserError("No sales journal configured for this company.")
        currency = await self._resolve_currency()

        invoice_date = await company_today(self.company_id)
        due_date = invoice_date
        if self.payment_terms:
            await self.payment_terms.fetch_related("lines")
            if self.payment_terms.lines:
                max_days = max(pl.days for pl in self.payment_terms.lines)
                due_date = invoice_date + timedelta(days=max_days)

        invoice = await FinancialDocument.create(
            type="Customer Invoice",
            contact=self.contact,
            invoice_address=self.invoice_address or self.contact,
            company=self.company,
            currency=currency,
            journal=journal,
            date=invoice_date,
            due_date=due_date,
            payment_terms=self.payment_terms,
            tax_rule=self.tax_rule,
            reference=self.name,
            user=self.technician,
        )

        seq = 10
        lines_created = 0
        for line in (self.lines or []):
            if line.display_type in ("Section", "Note"):
                continue
            if not line.billable:
                continue
            # Invoiced quantity counts POSTED invoices only, so subtract what already waits
            # on a draft — or a second click bills the same parts and labor twice.
            qty_to_invoice = line.quantity - line.qty_invoiced - await line.qty_on_draft_invoices()
            if qty_to_invoice <= 0:
                continue
            account = await self._get_income_account(line)
            await line.fetch_related("taxes")
            tax_ids = [["link", tx.id] for tx in (line.taxes or [])]
            inv_line = await FinancialDocumentLine.create(
                financial_document=invoice,
                product=line.product_variant,
                description=line.description or await self._line_label(line),
                quantity=qty_to_invoice,
                uom=line.uom_id,
                unit_price=line.unit_price,
                # Part of the line's price: without it the invoice billed the full amount
                # while the job showed the discounted total.
                discount=line.discount,
                account=account,
                taxes=tax_ids,
                sequence=seq,
            )
            await line.update(invoice_lines=[["link", inv_line.id]])
            lines_created += 1
            seq += 10

        if lines_created == 0:
            await invoice.delete()
            return None
        return invoice

    async def _line_label(self, line):
        if line.product_variant:
            await line.product_variant.get_display_name()
            return line.product_variant.display_name or line.product_variant.name
        return "Labor" if line.display_type == "Labor" else "Part"

    async def _get_income_account(self, line):
        if line.product_variant:
            await line.fetch_related(
                "product_variant",
                "product_variant__product",
                "product_variant__product__category",
            )
            product = line.product_variant.product
            if product and product.category and product.category.income_account:
                return product.category.income_account
        return await get_model("Account").resolve_role(
            "default_income", company_id=self.company_id
        )

    # =========================================================================
    # Cron
    # =========================================================================
    async def cron_geocode_backfill(cls):
        """Daily: geocode orders (and their site contacts) that have an address but no
        coordinates yet. Idempotent and best-effort — a row that fails is retried next
        run. Bounded so one run never hammers the provider."""
        pending = (
            await cls.filter(
                Q(service_latitude__isnull=True) | Q(service_longitude__isnull=True)
            )
            .filter(Q(state__nin=["Done", "Cancelled"]))
            .order_by("id ASC")
            .limit(50)
            .all()
        )
        done = 0
        for order in pending:
            try:
                async with savepoint():
                    await order.fetch_related("service_address", "contact")
                    site = order.service_address or order.contact
                    if not site:
                        continue
                    if site.latitude and site.longitude:
                        await order.update(
                            service_latitude=site.latitude,
                            service_longitude=site.longitude,
                        )
                        done += 1
                        continue
                    address = await contact_address_string(site)
                    coords = await geocode_address(address, order.company_id)
                    if not coords:
                        continue
                    lat, lng = coords
                    await order.update(service_latitude=lat, service_longitude=lng)
                    await site.update(latitude=lat, longitude=lng)
                    done += 1
            except Exception:
                continue
        return done

    # =========================================================================
    # BFF — on-site offline client
    #
    # (The dispatch map is the generic `Map` view type reading standard records, so it
    # needs no bespoke endpoint here — only the offline on-site client does.)
    # =========================================================================
    # Repeated-capture (`type: list`) collections: the on-site "parts" node creates Part order
    # lines. `_fielddeck_derive` fills the server-trusted fields. See engine/fielddeck.py.
    _fielddeck_lists = {
        "parts": {
            "model": "FieldServiceOrderLine",
            "parent_field": "order",
            "source_field": "lines",
            "source_filter": {"display_type": "Part"},
            "defaults": {"display_type": "Part"},
            "payload_fields": ["description", "quantity", "move_done"],
        },
    }

    @Model.client_callable
    async def kiosk_bootstrap(cls):
        """The FieldDeck contract for On-Site: the caller's open jobs (any non-terminal state),
        each as a field-keyed payload, plus the parts catalog + completion gates. Runs AS the
        user (not elevated): a field technician sees the jobs assigned to them, a back-office
        user every open job they are permitted to read."""
        env = env_ctx.get()
        user = env.user
        open_jobs = Q(state__in=["Scheduled", "En Route", "On Site"])
        # A field technician works THEIR jobs. Nothing narrowed this — no record rule does
        # (the company rule is the technician's only one) — so every technician's queue was the
        # whole company's open work, other people's sites included. A back-office user keeps
        # the full list (dispatchers open it to follow up on anyone's job).
        if DISPATCH_GROUP not in get_current_user_group_identifiers():
            open_jobs &= Q(technician__id=user.id)
        orders = (
            await cls.filter(open_jobs)
            .prefetch_related("contact", "service_address", "lines", "warehouse")
            .order_by("scheduled_date ASC")
            .limit(200)
            .all()
        )
        jobs = [await o._kiosk_payload() for o in orders]
        Configuration = get_model("Configuration")
        cid = env.company_id
        return {
            "user": {"id": user.id, "name": user.name},
            "jobs": jobs,
            # Fixed Selection lifecycle: the status lives in `state`; Done/Cancelled drop it
            # off the open list. (No @done/@scrap stage tokens — the arch sets literal states.)
            "status_field": "state",
            "closed_values": ["Done", "Cancelled"],
            # Offline catalogs for the `type: list` parts capture: pickable products and their
            # lots/serials, cached client-side so the picker works with no connection.
            "catalogs": await cls._parts_catalogs(),
            "config": {
                "require_signature": bool(await Configuration.get_config("field_service_require_signature", cid)),
                "require_photos": bool(await Configuration.get_config("field_service_require_photos", cid)),
            },
        }

    async def map_chrome(cls):
        """Map view chrome — the tile server + Leaflet library URLs, resolved from this
        company's Field Service settings so a deployment can point at a self-hosted tile
        server or an air-gapped Leaflet copy. The generic Map view fetches this via its
        arch ``config_method``. Unset keys come back as ``None`` and the client falls back
        to its built-in CDN defaults, so no server-side defaulting is needed here.

        Model-level, so it takes `cls`: the Map fetches chrome for the whole view before any
        record is picked, and a `self` declaration makes that call demand a selection."""
        Configuration = get_model("Configuration")
        cid = env_ctx.get().company_id
        return {
            "tile_url": await Configuration.get_config("field_service_map_tile_url", cid),
            "leaflet_js": await Configuration.get_config("field_service_leaflet_js_url", cid),
            "leaflet_css": await Configuration.get_config("field_service_leaflet_css_url", cid),
            "cluster_js": await Configuration.get_config("field_service_leaflet_cluster_js_url", cid),
            "cluster_css": await Configuration.get_config("field_service_leaflet_cluster_css_url", cid),
        }

    async def _kiosk_payload(self):
        """Field-keyed job payload. Relations use the framework {id, display_name} shape (for
        the card); site coordinates + address are flat siblings for the Directions link; part
        lines are surfaced under `parts` for the parts capture node."""
        await self.fetch_related("contact", "service_address")
        site = self.service_address or self.contact
        payload = {
            "id": self.id,
            "name": self.name,
            "state": self.state,
            "priority": self.priority,
            "scheduled_date": _utc_iso(self.scheduled_date),
            "service_description": self.service_description or "",
            "complaint": self.complaint or "",
            "resolution": self.resolution or "",
            "work_started": _utc_iso(self.work_started),
            "work_ended": _utc_iso(self.work_ended),
            "worked_hours": self.worked_hours,
            "signature": self.signature or "",
            "signed_by": self.signed_by or "",
            "photos": self.photos or [],
            "contact": {"id": self.contact_id, "display_name": self.contact.name} if self.contact else None,
            "service_address": (
                {"id": self.service_address_id, "display_name": self.service_address.name}
                if self.service_address else None
            ),
            # Directions context: prefer precise coords, fall back to the address string.
            # The Directions `link` interpolates {map_dest}.
            "map_dest": (
                f"{self.service_latitude},{self.service_longitude}"
                if self.service_latitude and self.service_longitude
                else (await contact_address_string(site) if site else "")
            ),
        }
        # Recorded rows for each `type: list` capture (e.g. `parts`) — generic.
        payload.update(await serialize_list_captures(self))
        return payload

    async def _parts_catalogs(cls):
        """Offline catalogs for the parts ``type: list`` node: ``products`` (pickable variants)
        and ``lots`` (their lots/serials). Each entry carries a ``group`` (the product id) so
        the lot combo filters to the chosen product; a serial variant pins ``fixed_qty: 1``."""
        ProductVariant = get_model("ProductVariant")
        variants = (
            await ProductVariant.filter(Q(active=True) & Q(product__sale_allowed=True))
            .prefetch_related("product", "attribute_values")
            .order_by("id ASC")
            .limit(2000)
            .all()
        )
        products = []
        tracked_product_ids = []
        for v in variants:
            prod = v.product
            if not prod:
                continue
            # Build the label from the product name + any variant attribute values
            # (e.g. "Ergonomic Chair (Colour : Black)"). NOTE: ProductVariant.get_display_name()
            # POPULATES the display_name field and returns None — it's not a getter — so build
            # the label inline, exactly as the POS catalog does.
            name = prod.name or f"#{v.id}"
            if v.attribute_values:
                values = ", ".join(av.name for av in v.attribute_values if av.name)
                if values:
                    name = f"{prod.name} ({values})"
            entry = {"id": v.id, "name": name, "group": prod.id}
            if prod.tracking == "Serial":
                entry["fixed_qty"] = 1
            products.append(entry)
            if prod.tracking in ("Lot", "Serial"):
                tracked_product_ids.append(prod.id)
        return {"products": products, "lots": await cls._lots_catalog(tracked_product_ids)}

    async def _lots_catalog(cls, product_ids):
        """Flat lots/serials list for the parts picker, each keyed by ``group`` (its product id)
        so the lot combo filters to the chosen product. A tracked stock move refuses to post
        without a lot, so the technician must be able to name the specific lot/serial. Company
        isolation is applied automatically to the Lot read."""
        ids = list({pid for pid in product_ids if pid})
        if not ids:
            return []
        Lot = get_model("Lot")
        # Read on the system's authority: a field technician holds no Inventory rights, and the
        # lot names of the parts they may record are what the picker needs (without this the
        # On-Site app failed to open at all once any lot-tracked product existed). Elevation
        # lifts permissions only — company isolation still applies.
        with elevate():
            lots = await Lot.filter(Q(product__in=ids)).order_by("name ASC").all()
        return [{"id": lot.id, "name": lot.name, "group": lot.product_id} for lot in lots]

    async def _assert_lot_for_tracked(cls, variant_id, lot_id):
        """A lot/serial-tracked spare part must name a lot before it's recorded. The client
        blocks this too, but a bypassed/offline-synced patch reaches here — fail with a clear
        message rather than a cryptic stock-move error at close."""
        if lot_id or not variant_id:
            return
        variant = await get_model("ProductVariant").filter(id=variant_id).prefetch_related("product").first()
        product = variant.product if variant else None
        if product and product.tracking in ("Lot", "Serial"):
            raise UserError(t(
                "'{name}' is lot/serial tracked — a lot or serial must be selected before recording it.",
                name=product.name,
            ))

    async def _fielddeck_derive(self, key, vals):
        """Fill server-TRUSTED values for a captured parts row (a composed description, the
        billable flag) and enforce the tracked-lot rule. Never trust a client price/label."""
        if key != "parts":
            return vals
        variant_id = vals.get("product_variant")
        lot_id = vals.get("lot")
        await self._assert_lot_for_tracked(variant_id, lot_id)
        variant = (
            await get_model("ProductVariant").filter(id=variant_id).prefetch_related("product").first()
            if variant_id else None
        )
        product = variant.product if variant else None
        desc = (product.name if product else "") or f"#{variant_id}"
        if lot_id:
            lot = await get_model("Lot").filter(id=lot_id).first()
            if lot:
                desc = f"{desc} — {lot.name}"
        vals["description"] = desc
        return vals

    @Model.client_callable
    async def kiosk_sync(cls, record_id, visit_uuid, patch=None):
        """Apply one FieldDeck visit patch to an order, idempotently. A retried/twice-synced
        patch (same uuid) is a no-op returning current state, so it never double-books."""
        # A cancelled order still EXISTS (removal here is a state move, not an archive — this
        # model isn't archivable), so a technician's offline work still lands on it. Only a genuine
        # HARD delete leaves nothing → MissingError, which the client treats as a terminal "job
        # removed" (discards the queued patch, tells the technician) rather than a stuck sync.
        order = await cls.filter(id=record_id).first()
        if not order:
            raise MissingError(t("Field service order {id} not found.", id=record_id))
        applied = list(order.applied_visit_uuids or [])
        if visit_uuid and visit_uuid in applied:
            return await order._kiosk_payload()

        patch = patch or {}
        target = patch.get("state")

        # 1. Scalar captures. "in patch" not truthy: starting the timer sends work_ended=null
        #    to CLEAR a prior stop, which a truthy check would drop.
        vals = {}
        if "work_started" in patch:
            vals["work_started"] = _as_datetime(patch["work_started"])
        if "work_ended" in patch:
            vals["work_ended"] = _as_datetime(patch["work_ended"])
        if "signature" in patch:
            vals["signature"] = patch.get("signature") or ""
        if "signed_by" in patch:
            vals["signed_by"] = patch.get("signed_by") or ""
        if "resolution" in patch:
            vals["resolution"] = patch.get("resolution") or ""
        if "photos" in patch:
            vals["photos"] = patch.get("photos") or []
        # One-shot GPS folded into an En Route / On Site transition → stamp the matching fields.
        geo = patch.get("geo")
        if geo:
            if target == "En Route":
                vals.update(en_route_lat=geo.get("lat"), en_route_lng=geo.get("lng"),
                            en_route_at=_as_datetime(geo.get("at")) or _now())
            elif target == "On Site":
                vals.update(on_site_lat=geo.get("lat"), on_site_lng=geo.get("lng"),
                            on_site_at=_as_datetime(geo.get("at")) or _now())
        if vals:
            await order.update(**vals)
        if patch.get("work_ended"):
            await order._sync_timer_labor_line()

        # 2. Repeated-capture rows (parts) — generic over the model's `_fielddeck_lists`.
        await apply_list_captures(order, patch)

        # 3. Status transition. Generic on purpose: any target state — including one an add-on
        #    contributes via `_selection_add` + a view-inherited transition button — is applied
        #    directly. Only the two states with real side effects are special-cased: `Done`
        #    runs the signature/photo gates + stock moves via `_do_done`; `Cancelled` reverses
        #    parts via `action_cancel`. The client already gates which button is offered by
        #    `visible:`, so the server doesn't re-police the transition graph.
        if target and target != order.state:
            order = await cls.filter(id=record_id).first()
            if target == "Done":
                if order.state not in ("On Site", "Done"):
                    await order.update(state="On Site")
                order = await cls.filter(id=record_id).first()
                await order._do_done()
            elif target == "Cancelled":
                await order.action_cancel()
            else:
                await order.update(state=target)

        order = await cls.filter(id=record_id).first()
        applied.append(visit_uuid)
        await order.update(applied_visit_uuids=applied)
        return await order._kiosk_payload()

    # =========================================================================
    # BFF — live location share
    # =========================================================================
    @Model.client_callable
    async def action_start_live_share(self):
        """Begin an opt-in, time-boxed live-location share for this job. Returns the
        window length; the client streams positions (ping_location) until it expires."""
        env = env_ctx.get()
        minutes = await get_model("Configuration").get_config("field_service_live_share_minutes", self.company_id)
        minutes = int(minutes or 30)
        store = env.valstore("field_service")
        await store.set(
            f"share:{self.id}",
            {"technician_id": env.user.id, "order": self.name},
            ttl=minutes * 60,
        )
        return {"order_id": self.id, "minutes": minutes}

    @Model.client_callable
    async def action_stop_live_share(self):
        env = env_ctx.get()
        await env.valstore("field_service").delete(f"share:{self.id}")
        return {"order_id": self.id}

    @Model.client_callable
    async def ping_location(cls, record_id, lat, lng):
        """Relay a live-share position to dispatchers watching the map. Only fans out
        while an active share exists for the order (persist-first HTTP write → WS push;
        no position is stored server-side).

        Addressed to this database and no other. The worker's socket registry is one flat
        dict shared by every tenant on the server, so an unscoped broadcast would deliver a
        named technician's live coordinates into unrelated customers' browsers.

        And within this database, only to DISPATCHERS — users holding Field Service access
        who are online. A database-wide broadcast also reached every portal customer's open
        tab and every colleague without the app. Only the technician who started the share
        may report positions for it: any user could otherwise move someone else's pin."""
        from fullfinity.engine.websocket import publish_to_tokens

        env = env_ctx.get()
        store = env.valstore("field_service")
        share = await store.get(f"share:{record_id}")
        if not share:
            return {"active": False}
        if share.get("technician_id") != env.user_id:
            raise AccessError(t("Only the technician sharing their location can update it."))
        tokens = await cls._dispatcher_tokens()
        if tokens:
            await publish_to_tokens(
                tokens,
                {
                    "type": "fs_location",
                    "order_id": record_id,
                    "technician_id": share.get("technician_id"),
                    "lat": lat,
                    "lng": lng,
                    "at": _utc_iso(_now()),
                },
            )
        return {"active": True}

    async def _dispatcher_tokens(cls) -> list:
        """The open sockets of online users holding Field Service access. Cached briefly: a
        technician pings every few seconds, and presence is a keyspace scan."""
        from fullfinity.engine.websocket import get_user_tokens, online_user_ids

        env = env_ctx.get()
        store = env.valstore("field_service")
        cached = await store.get("dispatcher_tokens")
        if cached is not None:
            return cached
        tokens = []
        for user_id in await online_user_ids(env.db_name):
            entry = env.user_registry.get(user_id) or {}
            if DISPATCH_GROUP not in (entry.get("group_names") or []):
                continue
            tokens.extend(await get_user_tokens(user_id))
        await store.set("dispatcher_tokens", tokens, ttl=DISPATCHER_TOKENS_TTL_SECONDS)
        return tokens
