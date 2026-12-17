# SPDX-License-Identifier: Apache-2.0
"""The Replenishment screen: what needs ordering, by when, and why.

A row is a product at a location that the projection (`_replenishment.project`) says is
short within its lead time — one with a replenishment rule below its minimum, or a "To Stock"
product with no rule going below zero. Rows are STORED so the list can be searched, filtered,
grouped and selected like any other, but they are written only by `refresh`, from the same
projection the scheduled reorder job orders against: nobody edits the numbers, so the screen
and the job cannot disagree. The person ordering may change two things on a row — how much
to order and how — and the refresh leaves those alone.

What keeps the rows current:
- `queue_refresh`, called by whatever changes stock, demand or supply (stock levels,
  transfers, and the purchase and manufacturing orders their modules add), queues a refresh
  of the products touched; it runs right after that transaction commits.
- Opening the screen refreshes every row (`refresh_on_open`), as does the scheduled job.
- Ordering re-projects the row first, so a row can never order from a stale number.

Products whose order raises its own supply ("On Demand", "To Order") are not listed unless
they have a rule: their demand is covered as it arrives, and a supply that cannot be raised
stops the order being confirmed, so there is no stranded shortage to show.
"""

import hashlib
import json
from datetime import datetime

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.fields import model_label
from fullfinity.engine.utils import round_float
from fullfinity.engine.jobs import QUEUED as JOB_QUEUED

from ._replenishment import Event, project


# The transfer states whose quantities are still to move.
_OPEN_TRANSFER_STATES = ("Draft", "Waiting", "Ready", "In Progress")


class ReplenishmentNeed(Model):
    _verbose_name = "Replenishment"
    _name_field = "product_variant"
    _order_by = ["order_by_date ASC", "product_variant ASC"]
    # A row's numbers are the projection's, written by `refresh` alone; its workflow is
    # ordering, which leaves the row to the next refresh. Nothing about it is ever frozen.
    _controlled_edits = []

    product_variant = ManyToOne(
        "ProductVariant",
        related_name="replenishment_needs",
        required=True,
        description="Product",
        on_delete="CASCADE",
        readonly=True,
    )
    product = ManyToOne(
        "Product",
        related_name="replenishment_needs",
        description="Product Template",
        on_delete="CASCADE",
        related_field="product_variant__product",
        store=False,
    )
    uom = ManyToOne(
        "UoM",
        related_name="replenishment_needs",
        description="Unit of Measure",
        on_delete="RESTRICT",
        related_field="product_variant__product__uom",
        store=False,
    )
    location = ManyToOne(
        "Location",
        related_name="replenishment_needs",
        required=True,
        description="Location",
        on_delete="CASCADE",
        readonly=True,
    )
    warehouse = ManyToOne(
        "Warehouse",
        related_name="replenishment_needs",
        description="Warehouse",
        on_delete="CASCADE",
        readonly=True,
    )
    company = ManyToOne(
        "Company",
        related_name="replenishment_needs",
        description="Company",
        related_field="warehouse__company",
        on_delete="CASCADE",
    )
    rule = ManyToOne(
        "ReplenishmentRule",
        related_name="needs",
        description="Replenishment Rule",
        on_delete="CASCADE",
        readonly=True,
    )
    order_automatically = Boolean(
        default=False,
        description="Order Automatically",
        related_field="rule__order_automatically",
        store=False,
    )
    last_run_problem = Text(
        description="Last Run Problem",
        related_field="rule__replenishment_issue",
        store=False,
    )

    # How it is ordered — the person ordering may change these; `refresh` keeps their choice.
    replenish_method = Selection(
        choices=["Transfer", "Buy", "Manufacture"],
        max_length=20,
        description="Method",
        hint="Buy raises a purchase order, Manufacture a manufacturing order, and Transfer "
        "moves the stock from the Source Location.",
    )
    source_location = ManyToOne(
        "Location",
        related_name="replenishment_needs_source",
        description="Source Location",
        on_delete="SET NULL",
        filter="Q(location_type='Storage')",
        hint="Where a Transfer takes the stock from.",
    )
    order_qty = Float(
        nullable=True,
        precision="uom__rounding",
        suffix_field="uom",
        description="Order Quantity",
        hint="How much Order raises. Leave blank to order the suggested quantity.",
    )

    # The projection, as `refresh` last wrote it.
    minimum_qty = Float(
        nullable=True,
        precision="uom__rounding",
        suffix_field="uom",
        description="Minimum",
        readonly=True,
        hint="The rule's minimum. Blank without a rule: the line is zero.",
    )
    maximum_qty = Float(
        nullable=True,
        precision="uom__rounding",
        suffix_field="uom",
        description="Maximum",
        readonly=True,
    )
    on_hand_qty = Float(
        precision="uom__rounding",
        suffix_field="uom",
        description="On Hand",
        readonly=True,
    )
    incoming_qty = Float(
        precision="uom__rounding",
        suffix_field="uom",
        description="Incoming",
        readonly=True,
        hint="Everything already on order for this location, whenever it is due.",
    )
    outgoing_qty = Float(
        precision="uom__rounding",
        suffix_field="uom",
        description="Outgoing",
        readonly=True,
        hint="Demand due by the end of the lead time. Later demand is not counted yet.",
    )
    projected_qty = Float(
        precision="uom__rounding",
        suffix_field="uom",
        description="Projected",
        readonly=True,
        hint="On hand, plus incoming, less outgoing.",
    )
    suggested_qty = Float(
        precision="uom__rounding",
        suffix_field="uom",
        description="Suggested",
        readonly=True,
        hint="Brings the projected stock back up to the maximum (zero without a rule), in "
        "multiples of the rule's order multiple.",
    )
    short_on = Date(
        description="Short On",
        readonly=True,
        hint="The first date the stock, taken in date order, falls below the minimum (below "
        "zero without a rule).",
    )
    order_by_date = Date(
        description="Order By",
        readonly=True,
        hint="Short On less the lead time: the last day an order placed now arrives in time.",
    )
    lead_days = Integer(description="Lead Time (days)", readonly=True)
    lead_time_basis = Selection(
        choices=["Replenishment Rule", "Not Set"],
        max_length=30,
        description="Lead Time From",
        readonly=True,
        hint="Where the lead time comes from: the rule, the product's vendor, or its "
        "manufacturing lead time.",
    )
    first_short_document = Char(
        max_length=255,
        description="First Short At",
        readonly=True,
        hint="The document at which the stock first falls short.",
    )
    demand_documents = Integer(
        description="Orders Waiting",
        readonly=True,
        hint="How many documents the counted demand comes from.",
    )
    # What `refresh` last wrote, as one fingerprint: an unchanged projection writes nothing,
    # so a refresh that finds nothing new does not wake every open screen.
    signature = Char(max_length=64, description="Projection Signature", readonly=True)
    reason = Char(
        description="Reason",
        calculate="compute_reason",
        store=False,
    )
    lines = OneToMany(
        "ReplenishmentNeedLine",
        related_name="need",
        description="Why",
    )

    @Model.calculate(
        "rule", "minimum_qty", "projected_qty", "on_hand_qty", "incoming_qty", "outgoing_qty",
        "first_short_document", "demand_documents",
    )
    async def compute_reason(self):
        """Why the row is here, in one sentence of fixed length however many orders feed it:
        it names at most the first document to fall short and counts the rest."""
        for need in self:
            available = (need.on_hand_qty) + (need.incoming_qty)
            if need.first_short_document:
                need.reason = t_plural(
                    "Short at {document}: {demand} needed by {count} order, {available} available.",
                    "Short at {document}: {demand} needed by {count} orders, {available} available.",
                    count=need.demand_documents,
                    document=need.first_short_document,
                    demand=f"{need.outgoing_qty:g}",
                    available=f"{available:g}",
                )
            elif need.rule_id:
                need.reason = t(
                    "Below the minimum of {minimum}: {projected} expected.",
                    minimum=f"{need.minimum_qty or 0:g}",
                    projected=f"{need.projected_qty:g}",
                )
            else:
                need.reason = t("Below zero: {projected} expected.", projected=f"{need.projected_qty:g}")

    # ------------------------------------------------------------------ refreshing

    async def queue_refresh(cls, product_variant_ids):
        """Re-project these products in the background, right after the caller commits.

        Called by whatever changes stock, demand or supply. Cheap to call: it only queues."""
        ids = sorted({vid for vid in product_variant_ids or () if vid})
        if not ids:
            return
        # One job per product, and none while one is still WAITING for it: one sale order's
        # confirmation writes its plans, confirms its delivery and reserves stock, and each
        # of those asks. A refresh already RUNNING may have read the data before this change,
        # so it does not count — a new one is queued behind it (one key runs at a time).
        keys = {vid: f"replenishment-refresh:{vid}" for vid in ids}
        with elevate():
            waiting = {
                job.key
                for job in await get_model("BackgroundJob")
                .filter(key__in=list(keys.values()), state=JOB_QUEUED)
                .with_fields("key")
                .all()
            }
        for vid, key in keys.items():
            if key not in waiting:
                await enqueue(cls.refresh_products, [vid], key=key, as_system=True)

    async def refresh_products(cls, product_variant_ids):
        """The queued job: refresh the given products' rows."""
        return await cls.refresh(product_variant_ids=product_variant_ids)

    async def refresh_on_open(cls):
        """Opening the screen brings every row up to date first."""
        await cls.refresh()

    async def refresh(cls, product_variant_ids=None):
        """Write the rows the projection calls for, for these products (all when omitted).

        Rows that no longer need ordering are removed; rows that do are created or brought
        up to date; the person's own Order Quantity and Method are kept. Returns the number
        of rows that need ordering.

        Elevated whoever asks: it is bookkeeping for every company's rows, not a write the
        person makes — exactly as the scheduled job does it."""
        with elevate():
            return await cls._refresh(product_variant_ids)

    async def _refresh(cls, product_variant_ids=None):
        # One refresh at a time: someone opening the screen while a queued refresh runs
        # would otherwise both find a row missing and each create it. Held to the end of the
        # transaction.
        await env_ctx.get().conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext($1))", "inventory_replenishment_refresh"
        )
        variant_filter = {"product_variant__in": list(product_variant_ids)} if product_variant_ids else {}
        Rule = get_model("ReplenishmentRule")

        # Every active rule claims its product and location, including rules the screen does
        # not list (one the supply plan manages): such a product must not also show up as a
        # product with no rule.
        all_rules = await Rule.filter(active=True, **variant_filter).all()
        claimed = {(r.product_variant_id, r.location_id) for r in all_rules}
        listed_rules = {
            (r.product_variant_id, r.location_id): r
            for r in await Rule._replenishment_candidates(product_variant_ids=product_variant_ids)
        }

        specs = {key: {"rule": rule} for key, rule in listed_rules.items()}
        for key in await cls._unruled_keys(product_variant_ids):
            if key not in claimed:
                specs.setdefault(key, {"rule": None})

        projections = await cls._project(specs)

        existing = {
            (n.product_variant_id, n.location_id): n
            for n in await cls.filter(**variant_filter).all()
        }
        listed = {key: p for key, p in projections.items() if p["projection"].needs_order}

        stale = [need for key, need in existing.items() if key not in listed]
        if stale:
            await cls.delete(stale)

        rows = []
        for key, entry in listed.items():
            vals = await cls._row_vals(key, entry)
            need = existing.get(key)
            if need is None:
                created = await cls.create([vals])
                need = created[0]
            elif need.signature == vals["signature"]:
                continue  # unchanged: nothing written, its Why lines included
            else:
                # The method is the rule's to say; without a rule it is the person's, once set.
                if not entry["rule"]:
                    vals.pop("replenish_method", None)
                    vals.pop("source_location", None)
                await need.update(**vals)
            rows.append((need, entry))
        await cls._write_lines(rows)
        return len(listed)

    async def _unruled_keys(cls, product_variant_ids=None):
        """(variant, stock location) pairs of "To Stock" products that could be short without
        a rule: demand open against a warehouse's stock location, or stock below zero there."""
        stock_locations = [
            wid for wid in await get_model("Warehouse").filter().values_list("location_stock", flat=True).all() if wid
        ]
        if not stock_locations:
            return set()
        scope = {
            "product_variant__product__procurement_trigger": "To Stock",
            "product_variant__product__is_kit": False,
            "product_variant__product__track_inventory": True,
        }
        if product_variant_ids:
            scope["product_variant__in"] = list(product_variant_ids)
        demand = await (
            get_model("TransferPlan")
            .filter(
                transfer__state__in=list(_OPEN_TRANSFER_STATES),
                transfer__source_location__in=stock_locations,
                **scope,
            )
            .order_by()
            .values("product_variant__id", "transfer__source_location__id")
            .all()
        )
        keys = {(row["product_variant__id"], row["transfer__source_location__id"]) for row in demand}
        negative = await (
            get_model("StockLevel")
            .filter(quantity__lt=0, location__in=stock_locations, **scope)
            .order_by()
            .values("product_variant__id", "location__id")
            .all()
        )
        keys.update((row["product_variant__id"], row["location__id"]) for row in negative)
        return keys

    async def _project(cls, specs, details=True):
        """Project every (variant, location) in `specs` — one set of grouped reads for all.

        `specs` maps a key to `{"rule": rule or None}`; each entry comes back with the
        method, lead time and supply details filled in and its `projection`. `details=False`
        skips the supply details (vendor, bill of materials) — a rule's own figures do not
        need them, and its lead time is its own.

        Elevated whoever asks: the forecast counts every open purchase and manufacturing
        order, and must be the same number for everyone. Read as the person, a stock manager
        without Manufacturing was refused Run Replenishment, and one who could read only some
        of the supply would order what was already on its way."""
        if not specs:
            return {}
        with elevate():
            return await cls._project_all(specs, details)

    async def _project_all(cls, specs, details):
        variant_ids = sorted({vid for vid, _ in specs})
        location_ids = sorted({lid for _, lid in specs})
        variants = {
            v.id: v
            for v in await get_model("ProductVariant")
            .filter(id__in=variant_ids)
            .prefetch_related("product", "product__uom")
            .all()
        }
        locations = {
            loc.id: loc
            for loc in await get_model("Location").filter(id__in=location_ids).prefetch_related("warehouse").all()
        }

        events = await cls._gather_events(set(specs))
        on_hand = {}
        for row in await (
            get_model("StockLevel")
            .filter(product_variant__in=variant_ids, location__in=location_ids)
            .order_by()
            .annotate(qty=Sum("quantity"))
            .group_by("product_variant__id", "location__id")
            .all()
        ):
            on_hand[(row["product_variant__id"], row["location__id"])] = row.get("qty") or 0.0

        Rule = get_model("ReplenishmentRule")
        default_methods = await Rule.default_methods(
            [variants[vid].product_id for (vid, _), e in specs.items() if not e["rule"] and vid in variants]
        )

        entries = {}
        for key, spec in specs.items():
            variant = variants.get(key[0])
            location = locations.get(key[1])
            if not variant or not location:
                continue
            rule = spec["rule"]
            product = variant.product
            entry = {
                "rule": rule,
                "variant": variant,
                "product": product,
                "location": location,
                "warehouse": location.warehouse,
                "method": rule.replenish_method if rule else default_methods.get(product.id if product else None),
                "source_location": rule.source_location_id if rule else None,
                "lead_days": rule.lead_days if rule else 0,
                "lead_time_basis": "Replenishment Rule" if rule else "Not Set",
                "extra": {},
            }
            entries[key] = entry

        # Modules fill in what they know: the vendor and its lead time for Buy, the bill of
        # materials and the manufacturing lead time for Manufacture.
        if details:
            await cls._supply_details(list(entries.values()))

        today_of = {}
        for key, entry in entries.items():
            rule = entry["rule"]
            warehouse = entry["warehouse"]
            company_id = warehouse.company_id if warehouse else None
            if company_id not in today_of:
                today_of[company_id] = await company_today(company_id)
            product = entry["product"]
            entry["projection"] = project(
                on_hand.get(key, 0.0),
                events.get(key, []),
                today=today_of[company_id],
                lead_days=entry["lead_days"],
                threshold=rule.minimum_qty if rule else 0.0,
                target=rule.maximum_qty if rule else 0.0,
                multiple=rule.quantity_multiple if rule else 0.0,
                rounding=product.uom.rounding if product and product.uom else 0.0,
            )
        return entries

    async def _supply_details(cls, entries):
        """Extension seam: modules that can supply a method add what they know about it.

        Each entry is a dict with `variant`, `product`, `rule`, `method`, `warehouse`; a module
        may set `extra` row values (the vendor, the bill of materials) and, for an entry with
        no rule, `lead_days` and `lead_time_basis`. Base inventory knows nothing more."""
        return None

    async def _row_vals(cls, key, entry):
        projection = entry["projection"]
        rule = entry["rule"]
        vals = {
            "product_variant": key[0],
            "location": key[1],
            "warehouse": entry["warehouse"].id if entry["warehouse"] else None,
            "rule": rule.id if rule else None,
            "replenish_method": entry["method"],
            "source_location": entry["source_location"],
            "minimum_qty": rule.minimum_qty if rule else None,
            "maximum_qty": rule.maximum_qty if rule else None,
            "on_hand_qty": projection.on_hand,
            "incoming_qty": projection.incoming,
            "outgoing_qty": projection.outgoing,
            "projected_qty": projection.position,
            "suggested_qty": projection.suggested,
            "short_on": projection.short_on,
            "order_by_date": projection.order_by,
            "lead_days": entry["lead_days"],
            "lead_time_basis": entry["lead_time_basis"],
            "first_short_document": projection.first_short.document if projection.first_short else None,
            "demand_documents": projection.demand_documents,
        }
        vals.update(entry["extra"])
        vals["signature"] = _signature(vals, projection)
        return vals

    async def _write_lines(cls, rows):
        """Rewrite the Why lines of the rows refreshed: the projection's timeline, in date
        order, with what stock looks like after each document."""
        if not rows:
            return
        Line = get_model("ReplenishmentNeedLine")
        await Line.filter(need__in=[need.id for need, _ in rows]).delete()
        vals = []
        for need, entry in rows:
            for sequence, step in enumerate(entry["projection"].steps):
                event = step.event
                line = {
                    "need": need.id,
                    "sequence": sequence,
                    "date": step.day,
                    "document": event.document or None,
                    "partner": event.partner_id,
                    "incoming_qty": event.quantity if event.quantity > 0 else 0.0,
                    "outgoing_qty": -event.quantity if event.quantity < 0 else 0.0,
                    "projected_qty": step.projected,
                    "counted": step.counted,
                    "first_short": step.crosses,
                }
                line.update(event.links)
                vals.append(line)
        if vals:
            await Line.create(vals)

    # ------------------------------------------------------------------ events

    async def _gather_events(cls, keys):
        """Every open document's effect on each (variant, location) in `keys`, dated, in the
        product's own unit. Base inventory reads transfers; purchase and manufacturing add
        the orders that are not transfers yet (`_more_events`)."""
        if not keys:
            return {}
        variant_ids = sorted({vid for vid, _ in keys})
        location_ids = sorted({lid for _, lid in keys})
        states = list(_OPEN_TRANSFER_STATES)
        raw = []  # (key, uom_id, day, qty, document, partner_id, links)

        # What is left of each transfer: its demand rows less what is already done.
        done = {}
        for row in await (
            get_model("TransferLine")
            .filter(product_variant__in=variant_ids, transfer__state__in=states)
            .order_by()
            .annotate(qty=Sum("done_qty"))
            .group_by("product_variant__id", "transfer__id", "uom__id")
            .all()
        ):
            done_key = (row["product_variant__id"], row["transfer__id"], row.get("uom__id"))
            done[done_key] = done.get(done_key, 0.0) + (row.get("qty") or 0.0)

        plans = await (
            get_model("TransferPlan")
            .filter(product_variant__in=variant_ids, transfer__state__in=states)
            .filter(Q(transfer__source_location__in=location_ids) | Q(transfer__dest_location__in=location_ids))
            .order_by()
            .annotate(qty=Sum("quantity"))
            .group_by(
                "product_variant__id", "transfer__id", "uom__id", "transfer__name",
                "transfer__scheduled_date", "transfer__contact__id",
                "transfer__source_location__id", "transfer__dest_location__id",
            )
            .all()
        )
        for row in plans:
            vid = row["product_variant__id"]
            transfer_id = row["transfer__id"]
            uom_id = row.get("uom__id")
            remaining = (row.get("qty") or 0.0) - done.pop((vid, transfer_id, uom_id), 0.0)
            if remaining <= 0:
                continue
            source = row["transfer__source_location__id"]
            dest = row["transfer__dest_location__id"]
            if source == dest:
                continue  # moves nothing
            scheduled = row.get("transfer__scheduled_date")
            day = scheduled.date() if isinstance(scheduled, datetime) else scheduled
            links = {"transfer": transfer_id}
            for location_id, sign in ((dest, 1.0), (source, -1.0)):
                if (vid, location_id) in keys:
                    raw.append(((vid, location_id), uom_id, day, sign * remaining, row.get("transfer__name") or "",
                                row.get("transfer__contact__id"), links))

        for item in await cls._more_events(keys):
            raw.append(item)

        convert = await cls._unit_converter(variant_ids, {item[1] for item in raw if item[1]})
        events = {}
        for key, uom_id, day, qty, document, partner_id, links in raw:
            qty = await convert(key[0], uom_id, qty)
            events.setdefault(key, []).append(
                Event(day=day, quantity=qty, document=document, partner_id=partner_id, links=dict(links))
            )
        return events

    async def _more_events(cls, keys):
        """Extension seam: supply that is not a transfer yet, as
        `(key, uom_id, day, quantity, document, partner_id, links)` tuples. purchase_inventory
        adds purchase orders still waiting for confirmation (a confirmed one has a receipt,
        already counted); mrp adds open manufacturing orders that deliver to stock directly."""
        return []

    async def _unit_converter(cls, variant_ids, uom_ids):
        """A function converting a quantity in some unit into the variant's product unit."""
        variants = await get_model("ProductVariant").filter(id__in=list(variant_ids)).prefetch_related("product", "product__uom").all()
        product_uom = {v.id: v.product.uom for v in variants if v.product}
        uoms = {u.id: u for u in await get_model("UoM").filter(id__in=list(uom_ids)).all()} if uom_ids else {}

        async def convert(variant_id, uom_id, qty):
            target = product_uom.get(variant_id)
            source = uoms.get(uom_id)
            if target and source and source.id != target.id:
                return await source.convert(qty, target)
            return qty

        return convert

    # ------------------------------------------------------------------ ordering

    async def action_order(cls, records):
        """Order what the ticked rows call for, each re-projected first.

        A row that no longer needs anything is passed over and counted; one that cannot be
        ordered as set up is reported with the reason, and the rest are still ordered."""
        records = list(records)
        if not records:
            return {"type": "notify", "color": "orange", "message": t("Select the products to order.")}
        await cls.refresh(product_variant_ids={n.product_variant_id for n in records})
        current = {
            (n.product_variant_id, n.location_id): n
            for n in await cls.filter(id__in=[n.id for n in records]).all()
        }
        # Ticked rows that the refresh removed no longer need anything — but the person's
        # quantity and method on the ones that remain still stand.
        ordered, nothing, problems = 0, 0, []
        for need in records:
            fresh = current.get((need.product_variant_id, need.location_id))
            if fresh is None:
                nothing += 1
                continue
            try:
                async with savepoint():
                    document = await fresh._order()
            except UserError as error:
                problems.append(str(error))
                continue
            if document is None:
                nothing += 1
            else:
                ordered += 1

        await cls.refresh(product_variant_ids={n.product_variant_id for n in records})
        message = t_plural("Ordered {count} product.", "Ordered {count} products.", count=ordered)
        if nothing:
            message += " " + t_plural(
                "{count} no longer needed anything.",
                "{count} no longer needed anything.",
                count=nothing,
            )
        if problems:
            message += " " + t_plural(
                "{count} could not be ordered: {reasons}",
                "{count} could not be ordered: {reasons}",
                count=len(problems),
                reasons=summarize_list(problems, limit=2, separator=" "),
            )
        color = "red" if problems and not ordered else "orange" if problems or nothing else "green"
        return {"type": "notify", "color": color, "message": message}

    async def _order(self):
        """Raise this row's order through the replenishment rule's own path — the same one
        the scheduled job and the rule's Run Replenishment use — via an unsaved rule built
        from the row, as the supply plan does."""
        quantity = self.order_qty if self.order_qty is not None else self.suggested_qty
        if quantity <= 0:
            return None
        method = self.replenish_method
        if not method:
            await self.fetch_related("product_variant")
            await self.product_variant.get_display_name()
            raise UserError(
                t(
                    "'{product}' has no Supply route to buy or make it. Choose a Method, or "
                    "assign a Supply route in the product's Inventory tab.",
                    product=self.product_variant.display_name,
                )
            )
        await self._check_may_order(method)
        # Always an UNSAVED rule built from the row, even for a row that has a rule: the
        # person may have chosen another method or source here, and setting those on the
        # saved rule would be written back to it — changing its configuration for good.
        rule = await get_model("ReplenishmentRule").new(
            {
                "product_variant": self.product_variant_id,
                "location": self.location_id,
                "warehouse": self.warehouse_id,
                "source_location": self.source_location_id,
                "replenish_method": method,
                "lead_days": self.lead_days,
                **(await self._rule_spec_extra()),
            },
            init_mode=False,
        )
        # The person may create what this raises (checked above); the raising itself is the
        # same trusted cascade the scheduled job runs — a stub transfer, a purchase order, a
        # manufacturing order — so it runs elevated, as the job does.
        with elevate():
            return await rule._raise(quantity)

    async def _rule_spec_extra(self):
        """Extension seam: what a module's own row fields add to the unsaved rule a row with
        no rule orders through (mrp passes the bill of materials)."""
        return {}

    async def _check_may_order(self, method):
        """Ordering raises a purchase order, a manufacturing order or a transfer, so it needs
        the app that carries the method out, and the right to create what it raises — the
        raising itself then runs elevated, as the job does.

        A row can name a method no installed app carries out (a rule saved while Purchasing
        was installed, a Method picked by hand): its document's model does not exist here,
        so that is refused in words before anything looks it up."""
        if method not in get_model("ReplenishmentRule").available_replenish_methods():
            await self.fetch_related("product_variant")
            await self.product_variant.get_display_name()
            raise UserError(
                t(
                    "'{product}' can't be ordered by {method}: the app that does it isn't "
                    "installed. Choose another Method.",
                    product=self.product_variant.display_name,
                    method=method,
                )
            )
        model = {"Buy": "PurchaseOrder", "Manufacture": "ManufacturingOrder"}.get(method, "Transfer")
        if not get_model(model).probe_access("create"):
            raise AccessError(
                t(
                    "You can't order this: creating a {document} needs access you don't have.",
                    document=model_label(get_model(model)),
                )
            )

    async def action_create_rule(self):
        """Open a new replenishment rule for this product and location, filled in."""
        ctx = {
            "default_product_variant": self.product_variant_id,
            "default_location": self.location_id,
        }
        if self.replenish_method:
            ctx["default_replenish_method"] = self.replenish_method
        if self.source_location_id:
            ctx["default_source_location"] = self.source_location_id
        return await get_action(
            identifier="replenishment_rule_action",
            model="ReplenishmentRule",
            record_id="new",
            ctx=ctx,
        )

    async def action_open_rule(self):
        return await get_action(
            identifier="replenishment_rule_action", model="ReplenishmentRule", record_id=self.rule_id
        )


def _signature(vals, projection):
    """A fingerprint of everything a refresh writes for a row, its Why timeline included."""
    timeline = [
        (str(step.day), step.event.document, round_float(step.event.quantity, digits=9), step.counted, step.crosses)
        for step in projection.steps
    ]
    payload = json.dumps([sorted((k, str(v)) for k, v in vals.items()), timeline], default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


class ReplenishmentNeedLine(Model):
    """One open document behind a Replenishment row — the Why list."""

    _verbose_name = "Replenishment Document"
    _name_field = "document"
    _order_by = ["sequence ASC"]
    _controlled_edits = []  # written by the refresh alone; nothing to lock

    need = ManyToOne(
        "ReplenishmentNeed",
        related_name="lines",
        required=True,
        description="Replenishment",
        on_delete="CASCADE",
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="replenishment_need_lines",
        description="Product",
        on_delete="CASCADE",
        related_field="need__product_variant",
        store=False,
    )
    uom = ManyToOne(
        "UoM",
        related_name="replenishment_need_lines",
        description="Unit of Measure",
        on_delete="RESTRICT",
        related_field="need__product_variant__product__uom",
        store=False,
    )
    sequence = Integer(description="Sequence")
    date = Date(description="Date", hint="When the document is due. Overdue ones count as today.")
    document = Char(max_length=255, description="Document")
    partner = ManyToOne(
        "Contact",
        related_name="replenishment_need_lines",
        description="Contact",
        on_delete="SET NULL",
    )
    incoming_qty = Float(precision="uom__rounding", suffix_field="uom", description="In")
    outgoing_qty = Float(precision="uom__rounding", suffix_field="uom", description="Out")
    projected_qty = Float(
        precision="uom__rounding",
        suffix_field="uom",
        description="Projected",
        hint="The stock after this document, taking every document before it in date order.",
    )
    counted = Boolean(
        default=True,
        description="Counted",
        hint="Off for demand due after the lead time: it is shown, but not ordered for yet.",
    )
    first_short = Boolean(description="First Short", hint="Where the stock first falls short.")
    transfer = ManyToOne(
        "Transfer",
        related_name="replenishment_need_lines",
        description="Transfer",
        on_delete="CASCADE",
    )

    async def action_open_document(self):
        """Open the document behind this line. Modules answer for their own documents and
        pass the rest on."""
        if self.transfer_id:
            return await get_action(model="Transfer", record_id=self.transfer_id)
        raise UserError(t("This line has no document to open."))
