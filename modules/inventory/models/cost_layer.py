# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.jinja_filters import ambient_number_locale
from fullfinity.engine.template_compiler import format_monetary
from fullfinity.engine.utils import rounding_to_digits
from datetime import datetime
from contextvars import ContextVar

from . import _costing_context as costing_ctx

# Internal flag: the one sanctioned writer of `remaining_qty` on an otherwise immutable
# layer. The pool is depleted for every costing method, not just FIFO (see `_deplete_pool`),
# and re-based when a category's costing method changes (see `rebase_pool`).
_pool_update_ctx: ContextVar[bool] = ContextVar("_pool_update_ctx", default=False)

# Money on a layer is in the company's currency and rounded to THAT currency's precision —
# three decimals for a dinar, none for a yen. Every entry point that values stock sets it for
# the company it acts for (`CostLayer._use_money_of`) before anything is rounded; `_money` is
# the one rounding every value below goes through. Rounded to cents, a Bahraini company's
# layers dropped the mils its ledger kept, and stock never agreed with the books.
_money_digits: ContextVar[int] = ContextVar("_cost_money_digits", default=2)


def _money(amount):
    """An amount rounded to the precision of the company whose stock is being valued."""
    return round((amount or 0.0) + 0.0, _money_digits.get())

# Where the company's own stock is NOT: the outside parties goods come from and go to. A
# layer is the value of stock the company holds, so none is ever written at one of these —
# a move crossing into one is an issue, a move crossing out of one is a receipt.
_EXTERNAL_LOCATION_TYPES = ("Supplier", "Customer")


class CostLayer(Model):
    """
    Immutable cost layer for inventory costing.

    Positive quantity layers represent incoming stock.
    Negative quantity layers represent outgoing stock.
    """

    _verbose_name = "Cost Layer"
    _name_field = "product_variant"
    _order_by = ["valuation_date DESC", "id DESC"]

    # A back-dated movement re-costs the moves recorded after it: each one's layers are
    # replaced by layers valued as of the order the goods really moved in, and the layers
    # they replace are archived — kept, readable under the Archived filter, and counted by
    # nothing (`CostLayer._recost_from`).
    active = Boolean(
        default=True,
        description="Active",
        hint="Cleared when a back-dated movement re-costed this layer's move: a replacement "
        "layer holds its value now.",
    )
    valuation_date = Datetime(
        description="Valuation Date",
        required=True,
        default=lambda self: utc_now(),
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="valuation_layers",
        required=True,
        description="Product",
        on_delete="RESTRICT",
    )
    product = ManyToOne(
        "Product",
        related_name="valuation_layers",
        description="Product",
        on_delete="RESTRICT",
        related_field="product_variant__product",
        store=False,
    )
    uom = ManyToOne(
        "UoM",
        related_name="valuation_layers",
        description="Unit of Measure",
        on_delete="RESTRICT",
    )
    location = ManyToOne(
        "Location",
        related_name="valuation_layers",
        description="Location",
        on_delete="RESTRICT",
    )
    lot = ManyToOne(
        "Lot",
        related_name="valuation_layers",
        description="Lot/Serial",
        on_delete="SET NULL",
    )
    quantity = Float(
        default=0.0,
        precision="uom__rounding",
        description="Quantity",
        suffix_field="uom",
    )
    remaining_qty = Float(
        default=0.0,
        precision="uom__rounding",
        description="Remaining Quantity",
        hint="Quantity of this receipt still on hand. Depleted by every issue, whatever "
        "the costing method — it is what the costing method draws on, not a product of it.",
        suffix_field="uom",
    )
    unit_cost = Monetary(
        default=0.0,
        description="Unit Cost",
        currency_field="currency",
    )
    # The value of `remaining_qty`, drawn down with it. Usually `remaining_qty × unit_cost`,
    # but not always — which is why it is stored rather than derived:
    #   - a value adjustment (landed cost, vendor-bill price variance) is folded into the
    #     receipt it belongs to, so the units carry it out when they leave instead of the
    #     value staying behind after the last unit has gone;
    #   - a layer consumed piecemeal releases its value in rounded cents, and the last unit
    #     out takes whatever is left, so a fully consumed layer leaves exactly nothing.
    remaining_value = Monetary(
        default=0.0,
        description="Remaining Value",
        currency_field="currency",
        hint="Value of the quantity of this receipt still on hand, including any landed "
        "cost or price variance added to it since.",
    )
    total_cost = Monetary(
        default=0.0,
        description="Total Cost",
        currency_field="currency",
        calculate="compute_total_cost",
        store=True,
    )
    pooled_split = JSON(
        description="Pooled Split",
        hint="How a value adjustment (a landed cost, a bill's price difference) was split "
        "between stock and cost of sales: the amount, the receipts it belongs to and the last "
        "movement it had seen — what a movement dated back before it re-splits.",
    )
    move_type = Selection(
        choices=["Receipt", "Delivery", "Internal", "Adjustment", "Scrap"],
        required=True,
        max_length=20,
        description="Move Type",
    )
    # A layer normally points at the move that caused it. The ones a revaluation writes
    # (a costing-method change) have no move behind them, so they say in words where they
    # came from — otherwise they read as unattributed value in the layer list.
    origin = Char(
        max_length=255,
        description="Origin",
        hint="What produced this layer, when it was not a stock move.",
    )
    transfer_move = ManyToOne(
        "TransferMove",
        related_name="valuation_layers",
        description="Transfer Move",
        on_delete="SET NULL",
    )
    transfer = ManyToOne(
        "Transfer",
        related_name="valuation_layers",
        description="Transfer",
        on_delete="SET NULL",
    )
    # Set explicitly by the valuation engine from the move's (required) company when the
    # layer is created — a plain field, not derived, so downstream accounting can read it
    # immediately. Optional at the schema level since the engine is the only writer.
    company = ManyToOne(
        "Company",
        related_name="valuation_layers",
        description="Company",
        on_delete="SET NULL",
        related_field="location__warehouse__company",
    )
    # Derived from the location holding the stock this layer values. It previously had no
    # source at all — neither a default nor a derivation — so valuation layers could end up
    # attributed to no company, or to whichever one the caller happened to pass, while the
    # stock they value derived its company from the location.
    currency = ManyToOne(
        "Currency",
        related_name="valuation_layers",
        description="Currency",
        default=lambda self: self.get_default_currency(),
        on_delete="RESTRICT",
    )

    async def get_default_currency(self):
        """Get currency from company."""
        company = await get_user_company(self)
        if company:
            await company.fetch_related("currency")
            return company.currency
        return None

    @Model.calculate("quantity", "unit_cost", "move_type", "currency")
    async def compute_total_cost(self):
        await self.fetch_related("currency")
        for record in self:
            # In the layer's own currency's precision (the company's), whatever the caller
            # had in force.
            digits = rounding_to_digits(record.currency.rounding if record.currency else None, default=2)
            # Value-only adjustment layers (e.g. landed costs) carry their lump
            # value in unit_cost with no quantity — total_cost is that value, not
            # quantity × unit_cost.
            # Any move can carry one: the cent a piecemeal consumption leaves over, the
            # true-up of stock issued before it was received.
            if record.quantity == 0:
                record.total_cost = round(record.unit_cost + 0.0, digits)
                continue
            record.total_cost = round(record.quantity * record.unit_cost + 0.0, digits)

    async def create(cls, records):
        move = costing_ctx.current_move.get()
        for record in records:
            # DEFAULT: a layer written while a move is being valued is that move's — a
            # back-dated movement undoes and re-costs a move by its layers.
            if move is not None and not record.get("transfer_move"):
                record["transfer_move"] = move
            # DEFAULT: an incoming layer opens holding its own value. Only filled when the
            # caller did not say — the engine passes it explicitly whenever it differs.
            if "remaining_value" not in record and (record.get("remaining_qty") or 0) > 0:
                record["remaining_value"] = _money(
                    record["remaining_qty"] * (record.get("unit_cost") or 0.0))
        return await super().create(records)

    async def money_digits(cls, company):
        """Decimals stock value is kept to in ``company`` (a record or id): its currency's —
        2 for dollars, 3 for dinars, 0 for yen. The one answer for the cost ledger and every
        entry posted from it."""
        if company is None:
            return 2
        if isinstance(company, int):
            company = await get_model("Company").filter(id=company).first()
            if company is None:
                return 2
        await company.fetch_related("currency")
        if not company.currency:
            return 2
        return rounding_to_digits(company.currency.rounding, default=2)

    async def _use_money_of(cls, company):
        """Round every amount from here on to ``company``'s currency precision (`_money`).
        Called by each entry point that values stock, for the company it acts for."""
        digits = await cls.money_digits(company)
        _money_digits.set(digits)
        return digits

    async def update(cls, records, **vals):
        """Prevent modifications after creation — except internal remaining_qty updates."""
        if _pool_update_ctx.get():
            return await super().update(records, **vals)
        raise UserError("Valuation layers cannot be modified. Create a new adjustment layer to correct errors.")

    async def delete(cls, records):
        """Prevent deletion."""
        raise UserError("Valuation layers cannot be deleted. They form an immutable cost history.")

    async def _get_costing_method(cls, product):
        """Get costing method from product's category."""
        if not product:
            return "Standard"
        return await product.get_costing_method()

    async def _get_unit_cost(cls, product_variant, fallback_cost=0.0):
        """The cost to value a move at when the layers themselves don't supply one.

        Resolved on the VARIANT, not the product. `Product.get_cost` answers for the
        product's first active variant, so on a multi-variant product every Average /
        Standard layer was valued at whichever variant sorted first, whatever actually
        moved. `ProductVariant.get_cost_price` resolves the same costing method against
        the variant's own layers and seed cost.
        """
        if not product_variant:
            return fallback_cost
        return await product_variant.get_cost_price() or fallback_cost

    async def _order_layers(cls, layers, location):
        """Order layers based on removal strategy.

        For FEFO, uses prefetched lot data instead of N+1 fetches.
        """
        if not layers:
            return []

        strategy = location.removal_strategy if location else "FIFO"
        if strategy == "LIFO":
            return list(reversed(layers))
        if strategy == "FEFO":
            # Lots should already be prefetched by the caller
            def key(layer):
                lot = layer.lot
                if lot:
                    return lot.removal_date or lot.expiration_date or layer.valuation_date
                return layer.valuation_date

            return sorted(layers, key=key)
        return layers

    def _holds_value(cls, location):
        """Whether stock sitting at ``location`` is the company's — and so carries a layer."""
        return bool(location) and location.location_type not in _EXTERNAL_LOCATION_TYPES

    def valuation_kind(cls, transfer_move):
        """What a move IS to the books, whatever type it was recorded under.

        A return is recorded as an Internal move (so either direction satisfies the
        location rules), but stock leaving for a vendor is a reversed receipt and stock
        coming back from a customer is a reversed delivery. Returns ``"Receipt"`` /
        ``"Delivery"`` for those, ``None`` for a relocation between two of the company's
        own locations (value-neutral), and the recorded type for everything else.
        Expects ``location_from`` / ``location_to`` fetched.
        """
        if transfer_move.move_type != "Internal":
            return transfer_move.move_type
        source, dest = transfer_move.location_from, transfer_move.location_to
        source_held, dest_held = cls._holds_value(source), cls._holds_value(dest)
        if source_held == dest_held:
            return None
        outside = source if dest_held else dest
        return "Receipt" if outside.location_type == "Supplier" else "Delivery"

    async def carries_value(cls, product_variant, company=None):
        """Whether stock of ``product_variant`` carries value in ``company``'s books.

        Yes for a category valued Automated. A Quantity Only category tracks quantities
        alone — its cost is carried elsewhere (a fixed asset) — so its moves write no layers.
        Until stock received while it was still valued has been converted (its open layers
        brought to zero value), those units keep being valued, so a switch to Quantity Only
        can never strand value in the pool.
        """
        await product_variant.fetch_related("product", "product__category")
        product = product_variant.product
        category = product.category if product else None
        if not category or category.inventory_valuation != "Quantity Only":
            return True
        valued = Q(product_variant=product_variant.id) & Q(remaining_value__gt=0)
        if company:
            valued = valued & Q(company=company.id)
        return await cls.filter(valued).exists()

    async def resolve_move_company(cls, transfer=None, source_location=None, dest_location=None):
        """The company whose books a move belongs to: the WAREHOUSE's, not the user's.

        The transfer's warehouse when there is one, else the warehouse of the location the
        goods go to (or leave from). None when neither sits in a warehouse — the caller then
        falls back to the move's own company.
        """
        with elevate():
            if transfer:
                await transfer.fetch_related("warehouse", "warehouse__company")
                if transfer.warehouse and transfer.warehouse.company:
                    return transfer.warehouse.company
            for location in (dest_location, source_location):
                if location:
                    await location.fetch_related("warehouse", "warehouse__company")
                    if location.warehouse and location.warehouse.company:
                        return location.warehouse.company
        return None

    async def create_layers_for_move(cls, transfer_move):
        """
        Create cost layers for a transfer move.

        Returns:
            List of created layers.
        """
        with elevate():
            await transfer_move.fetch_related(
                "product_variant", "location_from", "location_to", "transfer", "lot", "uom"
            )
            if not transfer_move.product_variant:
                return []

            await transfer_move.product_variant.fetch_related("product")
            if not transfer_move.product_variant.product:
                return []  # No product linked to variant

            # Company comes from the WAREHOUSE the move is in — not transfer_move.company,
            # which reflects whoever created the move (their default company), and can
            # differ from the move's warehouse in a multi-company setup. Last resort
            # (adjustments/scrap with no warehouse in the chain): the move's own company,
            # so the layer is never left unscoped.
            company = await cls.resolve_move_company(
                transfer_move.transfer, transfer_move.location_from, transfer_move.location_to
            )
            if not company:
                await transfer_move.fetch_related("company")
                company = transfer_move.company

            # Quantity-only stock: the move is a fact about where units are, not about value.
            if not await cls.carries_value(transfer_move.product_variant, company):
                return []

            # Everything below — the average cost, the pool drawn on — is THAT company's.
            # Costs are per company: a second company's purchases must not move this one's
            # average, and the answer must not depend on which companies the acting user has
            # selected.
            await cls._use_money_of(company)
            with as_company(company.id if company else None):
                return await cls._layers_for_move(transfer_move, company)

    async def _layers_for_move(cls, transfer_move, company):
        created_layers = []
        restate_after = False
        variant = transfer_move.product_variant
        product = variant.product
        costing_method = await cls._get_costing_method(product)

        currency = None
        if company:
            await company.fetch_related("currency")
            currency = company.currency

        move_type = transfer_move.move_type
        qty = transfer_move.quantity
        source_location = transfer_move.location_from
        dest_location = transfer_move.location_to
        source_held = cls._holds_value(source_location)
        dest_held = cls._holds_value(dest_location)

        # Everything every layer of this move shares. The three that vary per layer —
        # location, lot, quantity/cost — are passed at each create.
        common = {
            "valuation_date": transfer_move.move_date or utc_now(),
            "product_variant": variant,
            "uom": transfer_move.uom,
            "move_type": move_type,
            "transfer_move": transfer_move,
            "transfer": transfer_move.transfer,
            "company": company,
            "currency": currency,
        }

        # Outgoing layers.
        #
        # The pool is depleted on EVERY outgoing move, whatever the costing method.
        # `remaining_qty` records which receipts are still physically on hand, which is
        # a fact about the STOCK, not about the policy used to value it. Only the value
        # STAMPED on the issue depends on the method.
        #
        # `outgoing` records what left as (lot, quantity, unit_cost, value) — `value` being
        # the exact amount the issue took off the books, which the per-unit cost only
        # approximates once it has been rounded.
        outgoing = []
        if source_held and move_type in ["Delivery", "Internal", "Adjustment", "Scrap"]:
            # Goods bought or made FOR this demand are costed at what they cost — the peg,
            # when there is one. A return is pegged to the receipt it sends back.
            pegged = await cls._pegged_layer_ids(transfer_move, variant, source_location)
            consumptions, shortfall = await cls._deplete_pool(
                variant, source_location, transfer_move.lot, qty, pegged_layer_ids=pegged
            )
            # Stock going back to the party it came from (a vendor return) leaves at what
            # those units cost on the way in, whatever the costing method — it unwinds that
            # receipt, and the GR/IR it is matched against was credited at that cost.
            leaves_company = move_type == "Internal" and not dest_held
            # A relocation between our own locations (a put-away, a pick to packing, stock
            # into production) depletes the units it moves and the destination mirrors the
            # rows it issues, so the same value goes in as came out. Under FIFO the rows are
            # the units' own receipts; under Average they are the company average, the
            # source keeping the difference (below).
            relocation = move_type == "Internal" and dest_held

            if costing_method == "FIFO" or leaves_company or relocation:
                # One row per consumed receipt, each at that receipt's own value — this is
                # what makes the issue value first-in-first-out.
                for source_layer, taken, value_taken in consumptions:
                    lot = transfer_move.lot or source_layer.lot
                    unit_cost = round(value_taken / taken, 4) if taken else 0.0
                    outgoing.append((lot, taken, unit_cost, value_taken))
                if costing_method == "Average" and consumptions and not shortfall:
                    # Under Average a unit has no value of its own: an open layer's remaining
                    # value is the pool's book spread over the units by `_restate_average_pool`,
                    # not what those units cost. No move may read it as if it were:
                    #
                    # - a relocation between the company's own locations (a put-away, a pick
                    #   to packing, packing to output) carries the company's average in force.
                    #   Carried at the consumed layers' spread value instead, each leg moved a
                    #   slightly different figure, the location the goods reached held a value
                    #   the company's average did not, and the delivery that finally left from
                    #   there was costed off that drift rather than off the average;
                    # - stock going INTO production is consumed, and consumption is an issue:
                    #   it takes the average, like a delivery. Carried at the layers' spread
                    #   value instead, the run was costed at whatever the oldest open layers
                    #   happened to hold (a kit made of 5 tops averaging 43.02 was costed at
                    #   the 45.00 the opening layer still carried);
                    # - a vendor return, and every leg of the warehouse route it ships on,
                    #   leaves at what the units were received at (each layer's own unit cost)
                    #   — the cost the GR/IR it unwinds was credited with.
                    #
                    # Either way the difference between what the consumed layers released and
                    # the value that left belongs to the units still on hand at the source.
                    # (A move that takes every unit the company holds takes the whole book —
                    # `_average_issue_value` — so no cent is left where nothing is.)
                    returning = leaves_company or (
                        relocation and transfer_move.transfer and transfer_move.transfer.is_return
                    )
                    consumed_by_production = (
                        relocation and dest_location.location_type == "Production" and not returning
                    )
                    at_average = consumed_by_production or (relocation and not returning)
                    if returning or at_average:
                        released = _money(sum(value_taken for _l, _t, value_taken in consumptions))
                        if at_average:
                            average = round(await cls._get_unit_cost(variant), 4)
                            total = await cls._average_issue_value(
                                variant, company, qty, _money(qty * average)
                            )
                            if not consumed_by_production and not await cls.filter(
                                product_variant=variant, company=company, location=source_location,
                                remaining_qty__gt=0,
                            ).exists():
                                # The relocation empties the location it leaves: nothing stays
                                # behind to absorb a difference from the average, so the goods
                                # take exactly what that location carried for them. (Carried at
                                # the average instead, a put-away out of an input zone left
                                # the difference at an empty location while the stock it
                                # reached was below zero — nowhere to restate it — and that
                                # stranded book fed every later average: the issue value
                                # grew about fourfold a month.)
                                total = released
                                average = round(total / qty, 4) if qty else average
                            rows = [(source_layer, taken, average) for source_layer, taken, _v in consumptions]
                        else:
                            # What the units were received at: the receipt the return
                            # unwinds, when the module that knows it says (a vendor return
                            # ships from wherever the warehouse's route put the goods — on a
                            # pick-pack-ship warehouse the leg leaving for the vendor holds
                            # them at what the pick relocated, not at their receipt cost);
                            # else each layer's own unit cost.
                            received_at = (
                                await cls._vendor_return_unit_cost(transfer_move, variant)
                                if leaves_company else None
                            )
                            rows = [
                                (source_layer, taken,
                                 round(received_at if received_at is not None else source_layer.unit_cost, 4))
                                for source_layer, taken, _v in consumptions
                            ]
                            total = _money(sum(_money(taken * unit) for _l, taken, unit in rows))
                        outgoing = []
                        assigned = 0.0
                        for index, (source_layer, taken, unit) in enumerate(rows):
                            value = (
                                _money(total - assigned) if index == len(rows) - 1
                                else _money(taken * unit)
                            )
                            assigned = _money(assigned + value)
                            outgoing.append((transfer_move.lot or source_layer.lot, taken, unit, value))
                        await cls._restate_average_pool(
                            variant, company, source_location, _money(released - total)
                        )
                if shortfall > 0:
                    # Nothing left in the pool to draw on (stock that predates the layers,
                    # or a negative-stock issue) — value it at the product's own cost rather
                    # than at nothing. A later receipt trues it up (`_net_deficit`).
                    #
                    # Goods coming off a production line are the exception: the production
                    # location never holds layers of what it makes, and the move carries
                    # what went into them (the produce step's consumed value), so that is
                    # their cost — the product's master cost would leave the components'
                    # value behind in production and ship the goods at the wrong cost.
                    if source_location.location_type == "Production" and transfer_move.unit_cost:
                        unit_cost = round(transfer_move.unit_cost, 4)
                    else:
                        unit_cost = round(await cls._get_unit_cost(variant), 4)
                    outgoing.append(
                        (transfer_move.lot, shortfall, unit_cost, _money(shortfall * unit_cost))
                    )
            elif qty:
                # Average and Standard value an issue by policy, not by which receipt
                # physically left, so the whole quantity is one row at the resolved cost.
                # The cost the move was recorded at is the policy cost of its own moment —
                # except when re-costing in date order, where Average is the running average
                # of what was on hand at the move's date, read off the layers as they now
                # stand (everything before it, nothing after).
                recorded = transfer_move.unit_cost
                if costing_method == "Average" and costing_ctx.replaying.get():
                    recorded = None
                unit_cost = round(recorded or await cls._get_unit_cost(variant), 4)
                value = _money(qty * unit_cost)
                if costing_method == "Average":
                    value = await cls._average_issue_value(variant, company, qty, value)
                    if not shortfall:
                        # The receipts consumed released their OWN value; the issue took the
                        # average. The difference belongs to the units still on hand.
                        released = _money(sum(value_taken for _l, _t, value_taken in consumptions))
                        await cls._restate_average_pool(
                            variant, company, source_location, _money(released - value)
                        )
                else:
                    # Standard: what the consumed receipts carry beyond the standard cost
                    # leaves with them — a rounding cent; stock taken in while no standard
                    # was set, at what it cost; a landed cost folded in before goods held at
                    # standard stopped absorbing one. Kept in the pool it would be stranded
                    # once the last unit had gone. Measured against the STANDARD, not each
                    # layer's own unit cost: a layer that came in above standard would
                    # otherwise leave its excess behind.
                    value = round(
                        value
                        + sum(
                            value_taken - taken * unit_cost
                            for _source_layer, taken, value_taken in consumptions
                        ),
                        2,
                    )
                outgoing.append((transfer_move.lot, qty, unit_cost, value))

            created_layers += await cls._write_rows(common, source_location, outgoing, sign=-1)

        # Incoming layers.
        if dest_held and qty and move_type in ["Receipt", "Internal", "Adjustment"]:
            if move_type == "Internal" and source_held:
                # An internal move RELOCATES stock; it must not revalue it. Mirror each
                # outgoing row onto the destination so the same value goes in as came out —
                # the GL posts nothing at all for a relocation, so any difference here would
                # be a subledger movement with no entry behind it.
                #
                # Stock relocated INTO a location that is below zero (a pick taken from
                # stock before any was there, the goods then put away from the input zone)
                # fills that hole first, exactly as a receipt straight into it does
                # (`_net_deficit`): those units were already issued, so they are not
                # available, and what they really cost beyond what the issue was valued at is
                # booked now. Mirrored as-is, the put-away reopened every unit — open layers
                # held 8 units while 3 were on hand, the next issues would draw on units sold
                # weeks ago, and the issue's cost was never trued up.
                fill_qty, minus_issued = await cls._net_deficit(
                    variant, dest_location, transfer_move.lot, qty, 0.0
                )
                filled_value = 0.0
                if fill_qty > 0:
                    # The first units in fill the hole: they arrive already spent.
                    left = fill_qty
                    rows = []
                    for lot, quantity, unit_cost, value in outgoing:
                        take = min(left, quantity) if quantity > 0 else 0.0
                        taken_value = _money(value * take / quantity) if take else 0.0
                        rows.append((lot, quantity, unit_cost, value, take, taken_value))
                        filled_value += taken_value
                        left = round(left - take, 4)
                    created_layers += await cls._write_rows(
                        common, dest_location, [r[:4] for r in rows], sign=1,
                        spent=[(r[4], r[5]) for r in rows],
                    )
                else:
                    created_layers += await cls._write_rows(common, dest_location, outgoing, sign=1)
                if fill_qty > 0:
                    true_up = _money(filled_value + minus_issued)
                    if true_up:
                        created_layers.append(
                            await cls.create(
                                **{**common, "move_type": "Delivery"},
                                location=dest_location,
                                lot=transfer_move.lot,
                                quantity=0.0,
                                remaining_qty=0.0,
                                unit_cost=-true_up,
                            )
                        )
            else:
                unit_cost = None
                absorbs = await cls.carries_actual_cost(variant)
                if move_type != "Adjustment":
                    # A return comes back at what it went out at — the delivery it reverses —
                    # so the cost of sales it unwinds is exactly what was booked. Goods held
                    # at a standard are then restated at the standard in force (below): what
                    # the sale was costed at differs from it only when the standard has moved
                    # since, and that difference is a revaluation, not cost of sales.
                    unit_cost = await cls._returned_unit_cost(transfer_move, variant)
                    restate_after = unit_cost is not None and not absorbs
                    if unit_cost is not None:
                        # The move says what it came back at — the cost it left at — not the
                        # product's cost of the day it was recorded with.
                        await get_model("TransferMove").restate_unit_cost(transfer_move, unit_cost)
                if unit_cost is None:
                    if not absorbs:
                        # Standard costing values incoming stock at the product's standard
                        # cost, regardless of what was actually paid — the purchase price
                        # variance is not capitalized into inventory here.
                        unit_cost = await cls._get_unit_cost(variant)
                    else:
                        # FIFO/Average capitalize the actual acquisition cost carried on
                        # the move (e.g. the PO's net price), so each layer reflects what
                        # was paid — and so does a Standard product with no standard set
                        # yet: valued at a standard of nothing, it would come in free.
                        # Fall back to the product cost only when the move carries no
                        # price (a manual receipt).
                        unit_cost = transfer_move.unit_cost or await cls._get_unit_cost(variant)
                unit_cost = round(unit_cost, 4)
                value = _money(qty * unit_cost)

                # Stock issued before it existed (negative stock) was valued at a guess. The
                # first units in fill that hole: they never become available, and the
                # difference between what they cost and what the issue was valued at is
                # booked now, as cost of sales.
                fill_qty, true_up = await cls._net_deficit(
                    variant, dest_location, transfer_move.lot, qty, unit_cost
                )
                fill_value = _money(fill_qty * unit_cost) if fill_qty < qty else value
                created_layers.append(
                    await cls.create(
                        **common,
                        location=dest_location,
                        lot=transfer_move.lot,
                        quantity=qty,
                        remaining_qty=round(qty - fill_qty, 4),
                        remaining_value=_money(value - fill_value),
                        unit_cost=unit_cost,
                    )
                )
                if true_up:
                    # A correction of the earlier issue's cost, so it is booked as one.
                    created_layers.append(
                        await cls.create(
                            **{**common, "move_type": "Delivery"},
                            location=dest_location,
                            lot=transfer_move.lot,
                            quantity=0.0,
                            remaining_qty=0.0,
                            unit_cost=-true_up,
                        )
                    )

        if restate_after:
            # Returned goods held at a standard: back to quantity × the standard in force,
            # the difference booked as a revaluation (`restate_standard`).
            await cls.restate_standard([variant])
        return created_layers

    async def _write_rows(cls, common, location, rows, sign, spent=None):
        """Write one layer per ``(lot, quantity, unit_cost, value)`` row at ``location``.

        ``sign`` -1 issues the rows, +1 receives them (a relocation's destination, which
        re-opens each row holding exactly the value that left). A layer's total is its
        quantity × unit cost rounded to cents, which can miss the row's exact value by a
        cent; that cent goes on a value-only layer of the same move, so the books move by
        exactly the value and nothing is left behind.
        """
        created = []
        drift = 0.0
        for index, (lot, quantity, unit_cost, value) in enumerate(rows):
            if quantity <= 0:
                continue
            # `spent`: per row, (quantity, value) that arrives already issued — it fills a
            # location below zero (see the relocation branch), so it is not left open.
            spent_qty, spent_value = spent[index] if spent else (0.0, 0.0)
            vals = {
                "location": location,
                "lot": lot,
                "quantity": sign * quantity,
                "unit_cost": unit_cost,
                "remaining_qty": round(quantity - spent_qty, 4) if sign > 0 else 0,
                "remaining_value": _money(value - spent_value) if sign > 0 else 0.0,
            }
            created.append(await cls.create(**common, **vals))
            drift += value - _money(quantity * unit_cost)
        drift = _money(drift)
        if drift:
            created.append(
                await cls.create(
                    **common,
                    location=location,
                    lot=None,
                    quantity=0.0,
                    remaining_qty=0.0,
                    unit_cost=sign * drift,
                )
            )
        return created

    async def _average_issue_value(cls, product_variant, company, qty, value):
        """An Average-cost issue's value — the whole book value when it empties the pool.

        Issuing at a rounded average leaves cents behind; once the company has none of the
        variant left, nothing remains to carry them, so the last issue takes the book value
        as it stands.
        """
        rows = await cls.filter(product_variant=product_variant, company=company).values_list(
            "quantity", "total_cost"
        ).all()
        net_qty = sum(float(r[0] or 0) for r in rows)
        if net_qty > 0 and abs(net_qty - qty) < 1e-6:
            return _money(sum(float(r[1] or 0) for r in rows))
        return value

    async def _net_deficit(cls, product_variant, location, lot, qty, unit_cost):
        """Settle stock that was issued before it was received.

        A negative-stock issue had no layer to draw on, so it was valued at the product's
        cost at the time and left the location's quantity below zero. Returns
        ``(fill_qty, true_up)``: how many of the ``qty`` arriving fill that hole (they are
        not available — they were already sold), and how much more (positive) or less those
        units cost than the issue was valued at.
        """
        layer_filter = {"product_variant": product_variant, "location": location}
        if lot:
            layer_filter["lot"] = lot
        rows = await cls.filter(**layer_filter).values_list(
            "quantity", "total_cost", "remaining_value"
        ).all()
        net_qty = sum(float(r[0] or 0) for r in rows)
        if net_qty >= -1e-6:
            return 0.0, 0.0
        # The layers alone can't say it: stock that predates them (an opening balance with no
        # cost history) also leaves their net below zero once it is issued, with nothing
        # owed. Only stock that is physically below zero right now — read before this move
        # updates it — was issued before it existed.
        move = costing_ctx.current_move.get()
        if costing_ctx.replaying.get() and move is not None:
            # Re-costing in date order: what was on hand is what the moves before this one
            # had left there — the stock level already holds everything up to today.
            pending = costing_ctx.pending_move.get()
            physical = await get_model("TransferMove").balance_before(
                product_variant, location, lot, move.move_date, move_id=move.id,
                unapplied_move_id=pending.id if pending is not None else None,
            )
        else:
            level_filter = {"product_variant": product_variant, "location": location}
            if lot:
                level_filter["lot"] = lot
            physical = (await get_model("StockLevel").filter(**level_filter).sum("quantity")) or 0.0
        if physical >= -1e-6:
            return 0.0, 0.0
        deficit_qty = min(-net_qty, -physical)
        # What the missing units were issued at: what the open layers still hold, less the
        # location's book value.
        deficit_value = sum(float(r[2] or 0) for r in rows) - sum(float(r[1] or 0) for r in rows)
        fill_qty = round(min(qty, deficit_qty), 4)
        issued_at = deficit_value * fill_qty / -net_qty
        return fill_qty, _money(fill_qty * unit_cost - issued_at)

    async def _returned_unit_cost(cls, transfer_move, product_variant):
        """The cost stock coming BACK in is valued at — the seam, answered here for a return
        raised from the transfer it reverses.

        A return re-enters at what it left at, so the cost of sales it unwinds is the one
        that was booked; valuing it at today's cost would leave the difference in the
        accounts with nothing behind it. Returns None when the move is not a return this
        module can trace — the caller values it the ordinary way, and a module that knows
        the demand behind it (a sale) answers by overriding this.
        """
        transfer = transfer_move.transfer
        if not transfer or not transfer.return_transfer_id:
            return None
        rows = await cls.filter(
            transfer=transfer.return_transfer_id, product_variant=product_variant
        ).values_list("quantity", "total_cost").all()
        return cls.issued_unit_cost(rows)

    def issued_unit_cost(cls, rows):
        """Unit cost of the ISSUE side of ``(quantity, total_cost)`` rows: Σ value out /
        Σ quantity out, value-only rows' value included. None when nothing was issued."""
        out_qty = sum(-float(q or 0) for q, _ in rows if (q or 0) < 0)
        if out_qty <= 0:
            return None
        out_value = sum(-float(v or 0) for q, v in rows if (q or 0) <= 0 and (v or 0) < 0)
        return round(out_value / out_qty, 4)

    async def apply_value_adjustment(cls, product_variant, company, amount, target_layers,
                                     location=None, valuation_date=None, extra_vals=None,
                                     through=None):
        """Add ``amount`` (company currency) to the cost of the goods ``target_layers``
        received — a landed cost, a vendor-bill price variance — or take it off (negative).

        Only the share for units still on hand is capitalized; the share for units already
        gone is returned to the caller to expense. The capitalized share is FOLDED INTO the
        open layers holding the goods (their ``remaining_value``), so it leaves with them —
        a value-only layer on its own is never consumed and would be stranded in inventory
        after the last unit had gone. One value-only layer still records it, so the
        subledger total (Σ ``total_cost``) moves by exactly what is capitalized.

        Under Average the split is a POOL share and depends on the history between the
        receipt and now, so it is recorded on the value-only layer (``pooled_split``: the
        amount, the receipt layers, and ``through`` — the last movement it had seen, as
        ``[effective date, move id]``). A movement dated back into that history later
        re-splits it (`CostLayerRecost._resplit_adjustments`); ``through`` is passed then,
        to keep the moment the adjustment was applied.

        Returns ``(capitalized, expensed)``, which sum to ``amount``.
        """
        await cls._use_money_of(company)
        amount = _money(amount or 0.0)
        if not amount:
            return 0.0, 0.0
        with elevate(), as_company(company.id if company else None):
            received = sum(layer.quantity for layer in target_layers if layer.quantity > 0)
            open_layers = (
                await cls.filter(product_variant=product_variant, company=company, remaining_qty__gt=0)
                .order_by("valuation_date DESC", "id DESC")
                .all()
            )
            target_ids = {layer.id for layer in target_layers}
            # The goods themselves first; where they have since been relocated within the
            # company (a put-away leg re-opens them under a new layer), the newest stock —
            # what first-in-first-out consumption leaves behind.
            open_layers = [l for l in open_layers if l.id in target_ids] + [
                l for l in open_layers if l.id not in target_ids
            ]
            pool_qty = sum(layer.remaining_qty for layer in open_layers)
            await product_variant.fetch_related("product")
            pooled = await cls._get_costing_method(product_variant.product) == "Average"
            if received <= 0:
                held_qty = pool_qty
                capitalized = amount if pool_qty > 0 else 0.0
            elif pooled:
                # Under Average the units are one pool: none of them is "the receipt's".
                # Every issue since the receipt took its share of the pool, and so of what
                # those goods cost — the share still on hand is what the pool has kept of
                # the receipt (`_pooled_survival`), not whether the layers the receipt
                # wrote happen to be open. The rest belonged to goods already gone.
                held_qty = pool_qty
                survival = await cls._pooled_survival(product_variant, company, target_layers)
                capitalized = _money(amount * survival) if pool_qty > 0 else 0.0
            else:
                lots = {layer.lot_id for layer in target_layers if layer.quantity > 0 and layer.lot_id}
                if lots and all(layer.lot_id for layer in target_layers if layer.quantity > 0):
                    # Lot/serial-tracked goods ARE identifiable wherever they have been moved:
                    # the receipt's units are the open layers of its own lots, nobody else's.
                    # "The newest stock" stood in for them — on a serial product that put
                    # a share of one receipt's cost onto a unit another receipt brought in
                    # (and a sub-cent spread's whole remainder onto the wrong serial).
                    open_layers = sorted(
                        (layer for layer in open_layers if layer.lot_id in lots),
                        key=lambda layer: (layer.valuation_date, layer.id), reverse=True,
                    )
                    pool_qty = sum(layer.remaining_qty for layer in open_layers)
                held_qty = min(pool_qty, received)
                capitalized = _money(amount * held_qty / received)
            expensed = _money(amount - capitalized)
            if not capitalized and not (pooled and received > 0):
                return 0.0, expensed

            # Where the value goes. Each location's open layers must keep holding exactly
            # what its layers have booked there (Σ remaining value = Σ total cost, per
            # location), so a value-only layer goes where its folds go — one per location.
            # Under Average the pool is the company's and none of its units is the receipt's,
            # so the whole share goes to ONE location: the one the caller names if it holds
            # stock, else the one holding the most. Spread over the pool's locations, a
            # single value-only layer at one of them left the others carrying folds with no
            # booked value behind them.
            spread = open_layers
            if pooled and open_layers:
                held_at = {}
                for layer in open_layers:
                    held_at[layer.location_id] = held_at.get(layer.location_id, 0.0) + layer.remaining_qty
                wanted = location.id if location is not None else None
                at = wanted if held_at.get(wanted, 0.0) > 0 else max(held_at, key=lambda k: held_at[k])
                spread = [layer for layer in open_layers if layer.location_id == at]
                held_qty = sum(layer.remaining_qty for layer in spread)

            # Spread over the units on hand, the last absorbing the rounding.
            shares = []
            left_qty = held_qty
            for layer in spread:
                if left_qty <= 0:
                    break
                take = min(layer.remaining_qty, left_qty)
                left_qty -= take
                shares.append((layer, take))
            groups = {}  # location id -> [(layer, take)], in spreading order
            for layer, take in shares:
                groups.setdefault(layer.location_id, []).append((layer, take))
            if not groups:
                if location is None and target_layers:
                    await target_layers[0].fetch_related("location")
                    location = target_layers[0].location
                groups = {location.id if location is not None else None: []}

            await company.fetch_related("currency")
            vals = {
                "product_variant": product_variant,
                "quantity": 0.0,
                "remaining_qty": 0.0,
                "move_type": "Adjustment",
                "company": company,
                "currency": company.currency,
            }
            if valuation_date:
                vals["valuation_date"] = valuation_date
            split = None
            if received > 0:
                # Recorded under FIFO too: which of the receipt's units are still on hand
                # depends on the history as well, so a movement dated back before this one
                # re-splits it (`_lift_pooled_adjustments`) — as if recorded in date order.
                if through is None:
                    through = await cls._latest_move_key(product_variant, company)
                import uuid
                split = {
                    "amount": amount,
                    "targets": sorted(layer.id for layer in target_layers if layer.quantity > 0),
                    "through": through,
                    # One adjustment may write a value-only layer per location: they share the
                    # key, and only the primary is re-applied.
                    "key": uuid.uuid4().hex,
                }
            allocated = 0.0
            for g_index, (location_id, group) in enumerate(groups.items()):
                group_qty = sum(take for _layer, take in group)
                if g_index == len(groups) - 1:
                    group_value = _money(capitalized - allocated)
                else:
                    group_value = _money(capitalized * group_qty / held_qty)
                    allocated = _money(allocated + group_value)
                layer_vals = {**vals, "location": location_id, "unit_cost": group_value}
                if split is not None:
                    layer_vals["pooled_split"] = {**split, "primary": g_index == 0}
                # The value-only layer first, so every fold below is recorded as ITS change
                # (`CostPoolChange.adjustment`) — what a re-split takes back out.
                adjustment = await cls.create(**layer_vals, **(extra_vals or {}))
                token = costing_ctx.current_adjustment.set(adjustment)
                try:
                    folded = 0.0
                    for index, (layer, take) in enumerate(group):
                        if index == len(group) - 1:
                            share = _money(group_value - folded)
                        else:
                            share = _money(group_value * take / group_qty)
                            folded = _money(folded + share)
                        await cls.write_remaining(
                            layer, layer.remaining_qty, value=_money(layer.remaining_value + share)
                        )
                finally:
                    costing_ctx.current_adjustment.reset(token)
        return capitalized, expensed

    async def _latest_move_key(cls, product_variant, company):
        """``[effective date (ISO), move id]`` of the latest movement of the variant in the
        company, in the order the goods moved — what a pooled split has seen."""
        rows = await cls.filter(
            product_variant=product_variant, company=company, transfer_move__isnull=False
        ).values_list("valuation_date", "transfer_move").all()
        if not rows:
            return None
        when, move_id = max((r[0], r[1]) for r in rows)
        return [when.isoformat(), move_id]

    async def _pooled_survival(cls, product_variant, company, target_layers):
        """The share of what ``target_layers`` received that an Average pool still holds.

        Each issue since a receipt took the same share of every unit in the pool: issuing
        q of Q leaves (1 − q / Q) of the receipt behind. Over the movements after it, in the
        order they happened (effective date, then as recorded), the receipt's surviving
        share is the product of those factors — weighted by quantity when the targets are
        several receipts. A relocation moves no units out of the company and changes
        nothing; a receipt adds units of its own.
        """
        targets = [layer for layer in target_layers if layer.quantity > 0]
        if not targets:
            return 1.0
        rows = await cls.filter(product_variant=product_variant, company=company).order_by(
            "valuation_date ASC", "id ASC"
        ).values_list("id", "transfer_move", "quantity").all()
        groups = []  # [key, net quantity, layer ids]
        index = {}
        for layer_id, move_id, quantity in rows:
            key = ("move", move_id) if move_id else ("layer", layer_id)
            slot = index.get(key)
            if slot is None:
                slot = index[key] = len(groups)
                groups.append([key, 0.0, set()])
            groups[slot][1] += float(quantity or 0.0)
            groups[slot][2].add(layer_id)
        position = {}
        for i, (_key, _qty, ids) in enumerate(groups):
            for layer_id in ids:
                position[layer_id] = i
        weighted = 0.0
        received = 0.0
        for target in targets:
            start = position.get(target.id)
            if start is None:
                continue
            pool = sum(qty for _k, qty, _ids in groups[: start + 1])
            share = 1.0
            for _key, delta, _ids in groups[start + 1:]:
                if delta < 0 and pool > 1e-9:
                    share *= max(0.0, 1.0 + delta / pool)
                pool += delta
            weighted += target.quantity * share
            received += target.quantity
        return weighted / received if received else 1.0

    async def _vendor_return_unit_cost(cls, transfer_move, product_variant):
        """The unit cost stock going back to its vendor was RECEIVED at — the seam, None
        here (base inventory cannot see the purchase behind a return; `purchase_inventory`
        answers it from the order line). Average costing sends a vendor return back at it,
        whatever the layers it ships from happen to carry."""
        return None

    async def _pegged_layer_ids(cls, transfer_move, product_variant, location):
        """Layers created by the supply raised for THIS move's demand — the seam, empty here.

        Base inventory has no notion of supply raised for a particular demand: it can move
        stock and value it, but nothing tells it that these units were bought or made for
        that order. The modules that DO raise supply know — `purchase_inventory` holds the
        demand's purchase line, and manufacturing its order — so each resolves its own peg
        by overriding this, the same way `Transfer._plan_procurement_trigger` lets a module
        answer "when to supply".

        Returns a set of CostLayer ids to draw on first. Empty means "no peg", which is the
        ordinary case and the ordinary pool.

        The one peg base inventory CAN see is a return raised from the transfer it reverses:
        sending goods back draws on the layers that transfer received, so they go back at
        what they came in at.
        """
        transfer = transfer_move.transfer
        if not transfer or not location:
            return set()
        if transfer.is_return and transfer.return_transfer_id:
            return set(
                await cls.filter(
                    transfer=transfer.return_transfer_id,
                    product_variant=product_variant,
                    location=location,
                    remaining_qty__gt=0,
                ).values_list("id", flat=True).all()
            )
        # Goods leaving for a demand that supply was ASSIGNED to (To Order, or by hand on
        # the Allocation screen) are costed at what that supply brought in — the same
        # record reservation reads to pick its batches (`Transfer._pegged_supply_lots`).
        if not product_variant:
            return set()
        variant_id = product_variant.id if isinstance(product_variant, Model) else product_variant
        plan_ids = await get_model("TransferPlan").filter(
            transfer=transfer.id, product_variant=variant_id).values_list("id", flat=True).all()
        if not plan_ids:
            return set()
        received = set()
        # Which supply this demand was raised against decides the cost it ships at — a
        # valuation step of the move, never shown, read whichever app owns that supply.
        with elevate():
            for assignment in await get_model("SupplyAssignment").filter(
                    demand__in=list(plan_ids), state__in=["Assigned", "Reserved"]).all():
                received.update(await assignment._received_transfer_ids())
        if not received:
            return set()
        return set(
            await cls.filter(
                transfer__in=list(received),
                product_variant=variant_id,
                location=location,
                remaining_qty__gt=0,
            ).values_list("id", flat=True).all()
        )

    async def _deplete_pool(cls, product_variant, location, lot, qty, pegged_layer_ids=None):
        """Draw ``qty`` off the open cost layers at ``location``, in the location's removal
        order, and record what came off each.

        Returns ``(consumptions, shortfall)`` — a list of ``(layer, quantity_taken,
        value_taken)``, and the quantity the pool could not cover (stock that predates the layers, or an issue
        taking stock negative).

        Runs for every costing method. Which receipts are still on hand is a property of the
        stock; the costing method only decides what value the caller stamps on the issue.

        ``pegged_layer_ids`` are the layers this issue's own supply created (see
        `_pegged_layer_ids`). They are taken FIRST, in their own removal order, and the rest
        of the pool covers any remainder — so an order that was bought for is costed at what
        it cost, and one whose goods were taken by someone else still ships, valued the
        ordinary way. Nothing records the difference: which layers were consumed is already
        on the layers themselves, and a flag nothing reads is worse than none.
        """
        if qty <= 0:
            return [], 0.0

        layer_filter = {
            "product_variant": product_variant,
            "location": location,
            "remaining_qty__gt": 0,
        }
        # A named lot draws on that lot's receipts and no others — for tracked goods the
        # pool is per-lot, and the removal order applies within it. For untracked goods
        # `lot` is None and every layer at the location is eligible.
        if lot:
            layer_filter["lot"] = lot

        layers = (
            await cls.filter(**layer_filter)
            .prefetch_related("lot")
            .order_by("valuation_date ASC", "id ASC")
            .all()
        )
        layers = await cls._order_layers(layers, location)
        if pegged_layer_ids:
            # Stable partition: the peg's own layers first, each group keeping the removal
            # order just computed.
            layers = [l for l in layers if l.id in pegged_layer_ids] + [
                l for l in layers if l.id not in pegged_layer_ids
            ]

        consumptions = []
        remaining = qty
        for layer in layers:
            if remaining <= 0:
                break
            available = layer.remaining_qty
            taken = min(available, remaining)
            if taken <= 0:
                continue
            # Never let floating-point drift push a remainder below zero.
            new_remaining = max(0, round(available - taken, 3))
            held = layer.remaining_value
            if new_remaining <= 0:
                # The last unit out takes whatever value is left — the cents a piecemeal
                # consumption rounded away, and any adjustment folded in since receipt.
                value_taken = _money(held)
            else:
                value_taken = _money(held * taken / available)
            await cls.write_remaining(layer, new_remaining, value=_money(held - value_taken))
            consumptions.append((layer, taken, value_taken))
            remaining -= taken

        return consumptions, max(0.0, round(remaining, 3))

    async def carries_actual_cost(cls, product_variant):
        """Whether stock of ``product_variant`` is carried at what it actually cost, rather
        than at a fixed standard.

        The one answer to "may this product absorb an actual cost?", asked by every path
        that could put value on the goods beyond what they came in at:

        - production: the produce and unbuild steps value their output by it, and
          `settle_production_run` decides by it whether the run's difference is folded into
          the goods or booked as a production variance;
        - arrivals: a receipt and a count gain come in at the standard when it says no; a
          return comes back at what its sale was costed at and is then restated at the
          standard (`restate_standard`), the difference a revaluation;
        - a new standard: `restate_standard` revalues only stock it says no for;
        - after the fact: a landed cost and a vendor bill's price difference are folded into
          the goods when it says yes, and booked as a purchase price variance when it says
          no (a landed cost on a manufacturing order, as a production variance).

        FIFO and Average: yes. Standard: no — the goods are held at their standard — unless
        the product has no standard cost set at all. Holding those at a standard of nothing
        would write the whole run off as a variance, silently; they are carried at what they
        cost until a standard is set (the costing-method change refuses the same write-off).
        """
        await product_variant.fetch_related("product")
        if await cls._get_costing_method(product_variant.product) != "Standard":
            return True
        return not await cls._get_unit_cost(product_variant)

    async def settle_production_run(cls, location, consumed_layers, output_after_id, absorber, reference=None):
        """Turn what one production run consumed into what it made, at the production
        location ``location`` — so nothing is left behind there once the run is over.

        A run moves its inputs INTO production (``consumed_layers``: the layers that arrived
        there) and its output OUT of production into stock. Production never holds layers of
        what it makes, so each output move leaves a negative layer behind (an issue of goods
        that were never received there), and the inputs' layers stay open for good. Both
        sides of the location then grew without end — open input stock and negative output
        stock.

        Settling the run closes both: the consumed inputs are drawn off their layers and the
        output's negative layers are filled with a matching receipt at production. That
        leaves production empty and takes out of stock exactly the difference between what
        went in and what came out — this method is the one place that difference is
        decided:

        - ``absorber`` carried at ACTUAL cost (FIFO/Average): the goods are worth what went
          into them, so the difference (a rounding cent, or what an expected-cost split
          between co-products missed) is folded into them and stock value is unchanged.
        - ``absorber`` carried at STANDARD cost, or None: the goods keep their standard, and
          the difference is the run's PRODUCTION VARIANCE — positive when the run cost more
          than standard. It leaves stock here (production is settled to nothing while the
          output stays at standard) and reaches the ledger through
          `_post_production_run`.

        The cost ledger itself never posts; `_post_production_run` is the seam through which
        a module that keeps the general ledger books the run: each input's value out of the
        account it sat in, each output's value into its own, and the variance.

        A run whose output is carried at actual cost and that consumed nothing valued is left
        alone — its output was valued at its own cost with nothing to settle against.

        ``output_after_id`` is the highest layer id before the output moves were recorded;
        ``reference`` names the run (the order) on the ledger entry.
        """
        if location is None:
            return
        with elevate():
            # What the output moves left at production — read before anything below
            # writes there.
            out_rows = await cls.filter(
                location=location, id__gt=output_after_id or 0, quantity__lte=0
            ).all()
            first = consumed_layers[0] if consumed_layers else (out_rows[0] if out_rows else None)
            if first is None:
                return
            await first.fetch_related("company", "currency")
            company, currency = first.company, first.currency
            await cls._use_money_of(company)
            with as_company(company.id if company else None):
                absorbs = absorber is not None and await cls.carries_actual_cost(absorber)
                if not consumed_layers and absorbs:
                    return
                now = utc_now()

                def common(variant, move_type):
                    return {
                        "valuation_date": now,
                        "product_variant": variant,
                        "move_type": move_type,
                        "company": company,
                        "currency": currency,
                    }

                # 1. The inputs are used up.
                consumed = {}  # variant id -> (variant, value)
                by_key = {}
                for layer in consumed_layers:
                    if layer.quantity <= 0:
                        continue
                    key = (layer.product_variant_id, layer.lot_id)
                    by_key[key] = by_key.get(key, 0.0) + layer.quantity
                variants = {
                    v.id: v for v in await get_model("ProductVariant").filter(
                        id__in=list({k[0] for k in by_key}) or [0]).all()
                }
                lots = {
                    lot.id: lot for lot in await get_model("Lot").filter(
                        id__in=[k[1] for k in by_key if k[1]] or [0]).all()
                }
                for (variant_id, lot_id), qty in by_key.items():
                    lot = lots.get(lot_id)
                    consumptions, _shortfall = await cls._deplete_pool(variants[variant_id], location, lot, qty)
                    rows = [
                        (lot or taken_layer.lot, taken, round(value / taken, 4) if taken else 0.0, value)
                        for taken_layer, taken, value in consumptions
                    ]
                    await cls._write_rows(common(variants[variant_id], "Internal"), location, rows, sign=-1)
                    value = _money(sum(value for _l, _t, value in consumptions))
                    previous = consumed.get(variant_id, (None, 0.0))[1]
                    consumed[variant_id] = (variants[variant_id], _money(previous + value))
                consumed_value = _money(sum(value for _v, value in consumed.values()))

                # 2. What came off the line is received where it was made, filling the
                #    negative layers its output moves left.
                filled = {}
                for row in out_rows:
                    entry = filled.setdefault(row.product_variant_id, [0.0, 0.0])
                    entry[0] += -row.quantity
                    entry[1] += -row.total_cost
                made = {}  # variant id -> (variant, value)
                out_variants = {
                    v.id: v for v in await get_model("ProductVariant").filter(id__in=list(filled) or [0]).all()
                }
                for variant_id, (qty, value) in filled.items():
                    value = _money(value)
                    if qty <= 0 and not value:
                        continue
                    unit_cost = round(value / qty, 4) if qty else value
                    layer = await cls.create(
                        **common(out_variants[variant_id], "Internal"), location=location,
                        quantity=qty, remaining_qty=0.0, remaining_value=0.0, unit_cost=unit_cost,
                    )
                    drift = _money(value - (layer.total_cost if qty else 0.0)) if qty else 0.0
                    if drift:
                        await cls.create(
                            **common(out_variants[variant_id], "Internal"), location=location,
                            quantity=0.0, remaining_qty=0.0, unit_cost=drift,
                        )
                    made[variant_id] = (out_variants[variant_id], value)
                made_value = _money(sum(value for _v, value in made.values()))

                # 3. The difference between what went in and what came out.
                variance = _money(consumed_value - made_value)
                if variance and absorbs:
                    # Actual cost: the goods that came out carry exactly what went in.
                    received = await cls.filter(
                        Q(product_variant=absorber.id) & Q(id__gt=output_after_id or 0)
                        & Q(quantity__gt=0) & ~Q(location=location.id)
                    ).all()
                    capitalized, _expensed = await cls.apply_value_adjustment(
                        absorber, company, variance, received
                    )
                    if capitalized:
                        previous = made.get(absorber.id, (absorber, 0.0))[1]
                        made[absorber.id] = (absorber, _money(previous + capitalized))
                    # Whatever could not be folded in (none of the goods are still on hand)
                    # has nothing left to carry it: it is a variance like any other.
                    variance = _money(variance - capitalized)

                await cls._post_production_run(
                    company, list(consumed.values()), list(made.values()), variance,
                    reference=reference, when=now,
                )

    async def _post_production_run(cls, company, consumed, made, variance, reference=None, when=None):
        """Book a settled production run — the seam, a no-op in the cost ledger.

        ``consumed`` and ``made`` are ``(variant, value)`` pairs in company currency: the
        value each input took out of stock and each output brought in. ``variance`` is what
        went in beyond what came out (negative when the run cost less than standard); the
        three always balance: Σ consumed = Σ made + variance. Inventory keeps no general
        ledger; `inventory_accounting` overrides this to post the run.
        """
        return None

    async def _restate_average_pool(cls, product_variant, company, location, amount):
        """Add ``amount`` to the remaining value of the variant's open layers in ``company``
        at ``location`` — where the issue drew from, so each location's open layers keep its
        own book value — spread by remaining quantity (the last layer takes the rounding).

        Under Average costing an issue takes the AVERAGE off the books while the receipts it
        drew on release their own cost, so without this the open layers' remaining value
        drifts away from the book value one issue at a time — and everything that reads the
        remaining value as "what the stock on hand is worth" (a negative-stock true-up, a
        relabel, a rental conversion) reads the drift as value. With it, Σ remaining value
        of the open layers stays equal to Σ total cost, whatever the costing method.
        """
        amount = _money(amount or 0.0)
        if not amount:
            return
        open_layers = (
            await cls.filter(
                product_variant=product_variant, company=company, location=location, remaining_qty__gt=0
            )
            .order_by("valuation_date ASC", "id ASC")
            .all()
        )
        total_qty = sum(layer.remaining_qty for layer in open_layers)
        if total_qty <= 0:
            # Nothing of the variant left where the issue drew from (the last units went
            # out of a packing or output location): the difference belongs to the pool,
            # which is the company's. Move it, as value, to where the stock is — a value
            # row out of this location and one into that one, so each location's book still
            # equals what its open layers hold and the company's total does not change.
            elsewhere = (
                await cls.filter(product_variant=product_variant, company=company, remaining_qty__gt=0)
                .order_by("valuation_date ASC", "id ASC")
                .all()
            )
            if not elsewhere:
                # Nothing open anywhere in the company to carry it (the only stock left is
                # below zero). Leaving it on the empty location strands book value no unit
                # carries, which every later average then reads. It is cost of sales now —
                # the same booking a true-up of stock issued before it existed gets.
                await company.fetch_related("currency")
                move = costing_ctx.current_move.get()
                await cls.create(
                    valuation_date=(move.move_date if move is not None and move.move_date else utc_now()),
                    product_variant=product_variant, move_type="Delivery", company=company,
                    currency=company.currency, quantity=0.0, remaining_qty=0.0,
                    location=location, unit_cost=-amount,
                )
                return
            await company.fetch_related("currency")
            # Dated with the movement that emptied the location, like the rest of its layers.
            move = costing_ctx.current_move.get()
            common = {
                "valuation_date": (move.move_date if move is not None and move.move_date else utc_now()),
                "product_variant": product_variant, "move_type": "Internal",
                "company": company, "currency": company.currency, "quantity": 0.0, "remaining_qty": 0.0,
            }
            await cls.create(**common, location=location, unit_cost=-amount)
            await elsewhere[0].fetch_related("location")
            target = elsewhere[0].location
            await cls.create(**common, location=target, unit_cost=amount)
            await cls._restate_average_pool(product_variant, company, target, amount)
            return
        left = amount
        for index, layer in enumerate(open_layers):
            share = left if index == len(open_layers) - 1 else _money(amount * layer.remaining_qty / total_qty)
            left = _money(left - share)
            await cls.write_remaining(layer, layer.remaining_qty, value=_money(layer.remaining_value + share))

    async def write_remaining(cls, layer, quantity, value=None):
        """Set an open layer's remaining quantity, and the value that goes with it.

        The one sanctioned mutation of an otherwise immutable layer, and deliberately the
        only door to it: `update` refuses everything else. Consumption, re-basing, value
        adjustments and the one-time backfill of pools that were never depleted all come
        through here.

        ``value`` defaults to the remaining value scaled to the new quantity (all of it gone
        when the quantity reaches zero; the layer's own cost when it is re-opened from zero).
        """
        if value is None:
            if quantity <= 0:
                value = 0.0
            elif layer.remaining_qty > 0:
                value = _money(layer.remaining_value * quantity / layer.remaining_qty)
            else:
                value = _money(quantity * layer.unit_cost)
        value = _money(value)
        delta_qty = round(quantity - layer.remaining_qty, 6)
        delta_value = _money(value - layer.remaining_value)
        # Layers grant write to no group: a pool changes only through this door, as a
        # consequence of a stock operation or a costing change the caller was allowed to make,
        # so the write carries the system's authority (the Change Costing Method wizard is
        # the caller that reaches here un-elevated).
        token = _pool_update_ctx.set(True)
        try:
            with elevate():
                await layer.update(remaining_qty=quantity, remaining_value=value)
        finally:
            _pool_update_ctx.reset(token)
        if delta_qty or delta_value:
            # Every change to the pool is recorded with the move that made it — the history
            # a back-dated movement rewinds. A change no move made (a landed cost folded in,
            # a revaluation) is recorded too, as no move's: it travels with the goods.
            with elevate():
                await get_model("CostPoolChange").create(
                    layer=layer,
                    transfer_move=costing_ctx.current_move.get(),
                    adjustment=costing_ctx.current_adjustment.get(),
                    quantity=delta_qty,
                    value=delta_value,
                )

    async def pool_state(cls, product_variant, company=None):
        """What this variant's stock is worth and how much of it is on hand.

        Returns ``(pool_qty, book_value)``:

        - ``pool_qty`` is the sum of ``remaining_qty`` over the open layers — the units
          the pool can still be drawn on for.
        - ``book_value`` is the NETTED value of every layer (Σ ``total_cost``), which is
          what the stock is carried at. It is deliberately not ``Σ remaining × unit_cost``:
          value-only Adjustment layers (landed costs, purchase price variance) carry value
          with no quantity, and issues under Average/Standard leave the pool at the layers'
          own costs while removing value at the policy cost. The netted figure is the one
          the GL was posted from — the ledger reading.

        It is NOT what the stock on hand is carried at, and no revaluation starts from it:
        an issue of stock that predates every layer leaves a negative layer here with
        nothing on hand behind it. That figure is Σ ``remaining_value`` of `open_layers`.
        """
        layer_filter = {"product_variant": product_variant}
        if company is not None:
            layer_filter["company"] = company
            await cls._use_money_of(company)
        rows = await cls.filter(**layer_filter).values_list("total_cost", "remaining_qty").all()
        book_value = sum(float(r[0] or 0) for r in rows)
        pool_qty = sum(float(r[1] or 0) for r in rows)
        return round(pool_qty, 4), _money(book_value)

    async def open_layers(cls, product_variant, company):
        """The variant's open layers in ``company`` — the stock on hand, in removal order.

        What stock is CARRIED at is Σ ``remaining_value`` over these, and it is the one
        figure a restatement starts from (`rebase_pool`, `restate_standard`). The netted
        ledger (`pool_state`) is not: under Standard, an issue of stock that predates every
        layer leaves a negative layer the netted value counts, and restating from it would
        put that old issue's value back into stock.
        """
        return (
            await cls.filter(product_variant=product_variant, company=company, remaining_qty__gt=0)
            .prefetch_related("location", "lot", "uom", "currency")
            .order_by("valuation_date ASC", "id ASC")
            .all()
        )

    async def rebase_pool(cls, product_variant, company, new_unit_cost, valuation_date, origin=None):
        """Close this variant's open layers and reopen the pool at ``new_unit_cost``.

        This is the subledger half of a costing-method change. Each open layer is closed at
        exactly the value it carries (its ``remaining_value``), then one opening layer per
        (location, lot) takes the quantity back in:

        - at ``new_unit_cost`` when one is given (to Standard: quantity × the standard);
        - at the value the group carried when it is None — FIFO ↔ Average preserves value,
          and it preserves it per location, so each location's book still equals what its
          open layers hold.

        Quantity is preserved exactly; value moves by Σ reopened − Σ carried, which is the
        amount the caller must post to the GL. Starting from the open layers rather than the
        netted pool (`pool_state`) is the point: an issue of stock that predates the layers
        left a negative layer in the netted value, and re-basing from it would put that old
        issue's value back into stock — the defect `restate_standard` shares this answer to.
        A layer's rounded total missing its exact value by a cent gets a value-only layer
        (`_write_rows`), so Σ total_cost moves by exactly the delta and stays the ledger.

        Returns ``(pool_qty, carried_value, delta)``. A variant with nothing on hand returns
        zeros and writes nothing.
        """
        await cls._use_money_of(company)
        open_layers = await cls.open_layers(product_variant, company)
        pool_qty = round(sum(layer.remaining_qty for layer in open_layers), 4)
        carried = _money(sum(layer.remaining_value for layer in open_layers))
        if not open_layers or pool_qty <= 0:
            return 0.0, 0.0, 0.0

        label = origin or "Costing method change"

        def common(layer):
            return {
                "valuation_date": valuation_date,
                "product_variant": product_variant,
                "uom": layer.uom,
                "move_type": "Adjustment",
                "company": company,
                "currency": layer.currency,
                "origin": label,
            }

        # Close: one layer per open receipt, at exactly what it carries.
        groups = {}
        for layer in open_layers:
            taken = layer.remaining_qty
            held = _money(layer.remaining_value)
            await cls._write_rows(
                common(layer), layer.location,
                [(layer.lot, taken, round(held / taken, 4), held)], sign=-1,
            )
            await cls.write_remaining(layer, 0)
            key = (layer.location_id, layer.lot_id)
            group = groups.setdefault(key, {"layer": layer, "qty": 0.0, "value": 0.0})
            group["qty"] += taken
            group["value"] += held

        # Reopen: one layer per place the stock sits, at the new cost.
        reopened = 0.0
        for group in groups.values():
            qty = round(group["qty"], 4)
            if new_unit_cost is None:
                value = _money(group["value"])
                unit_cost = round(value / qty, 4)
            else:
                unit_cost = round(new_unit_cost or 0.0, 4)
                value = _money(qty * unit_cost)
            layer = group["layer"]
            await cls._write_rows(common(layer), layer.location, [(layer.lot, qty, unit_cost, value)], sign=1)
            reopened += value

        return pool_qty, carried, _money(reopened - carried)

    async def restate_standard(cls, product_variants):
        """Bring the stock of ``product_variants`` held at a standard cost to quantity × the
        standard now in force — the subledger and the general ledger together.

        A standard cost is the value stock is carried at, so writing a new one is a
        revaluation, not an edit: left alone, the units on hand stay at the old standard and
        leave at it, and the balance sheet never shows what the new standard says the stock
        is worth. Called wherever a standard is written (`Product.cost_price`,
        `ProductVariant.cost` — the form, the API and an import all reach those updates).

        Per company holding the stock, read as that company (each sets its own standard):
        a variant that does not carry a standard (`carries_actual_cost`: FIFO, Average, or
        Standard with none set) is left alone; otherwise every open layer is brought to its
        remaining quantity × the standard, and each location's difference is recorded by one
        value-only ``Adjustment`` layer naming the change — so Σ value still equals the
        ledger — and posted by `post_revaluation_entry`, the same posting and accounts a
        costing-method change uses. A pool already at its standard posts nothing, so calling
        this again changes nothing.

        It restates the OPEN layers (`open_layers`), not the pool's netted book value — the
        same starting point `rebase_pool` takes for a costing-method change. Under Standard
        the two differ when stock that predates any layer was issued — that issue left a
        negative layer the netted book counts — and restating the netted book would put that
        old issue's value back into stock.

        Returns ``[(company, variant, delta)]`` for every pool it revalued.
        """
        ids = sorted({variant.id for variant in product_variants if variant and variant.id})
        if not ids:
            return []
        done = []
        now = utc_now()
        Company = get_model("Company")
        ProductVariant = get_model("ProductVariant")
        # The revaluation's label is written in the acting user's words (`t`), so its figure is
        # punctuated in that same language.
        origin_locale = await ambient_number_locale()
        with elevate():
            # Every company, not just the one in force. A cost written for one company moves
            # only that company's standard, but one written with no company in force is the
            # shared value every company without its own inherits — and each of those
            # companies' stock must follow. A company whose standard did not move is at its
            # standard already and is skipped below, so asking all of them costs one query
            # each and changes nothing for them.
            company_ids = await Company.filter().order_by("id").values_list("id", flat=True).all()
            for company_id in company_ids:
                # The stock, the standard, and whether there is one are the company's own.
                await cls._use_money_of(company_id)
                with as_company(company_id):
                    rows = (
                        await cls.filter(product_variant__in=ids, company=company_id)
                        .order_by()
                        .annotate(pool=Sum("remaining_qty"))
                        .group_by("product_variant__id")
                        .all()
                    )
                    held = sorted(
                        row["product_variant__id"] for row in rows if float(row.get("pool") or 0.0) > 0
                    )
                    if not held:
                        continue
                    company = await Company.filter(id=company_id).first()
                    for variant in await ProductVariant.filter(id__in=held).include_archived().order_by("id").all():
                        if await cls.carries_actual_cost(variant):
                            continue
                        standard = round(float(await cls._get_unit_cost(variant) or 0.0), 4)
                        open_layers = await cls.open_layers(variant.id, company_id)
                        moves = []
                        for layer in open_layers:
                            target = _money(layer.remaining_qty * standard)
                            diff = _money(target - layer.remaining_value)
                            if abs(diff) >= 0.005:
                                moves.append((layer, target, diff))
                        if not moves:
                            continue
                        await variant.fetch_related("product")
                        await company.fetch_related("currency")
                        origin = t(
                            "Standard cost of {product} changed to {cost}",
                            product=variant.display_name,
                            cost=format_monetary(standard, company.currency, locale=origin_locale),
                        )
                        by_location = {}
                        for layer, target, diff in moves:
                            await cls.write_remaining(layer, layer.remaining_qty, value=target)
                            slot = by_location.setdefault(
                                layer.location_id, {"location": layer.location, "uom": layer.uom_id,
                                                    "amount": 0.0}
                            )
                            slot["amount"] = _money(slot["amount"] + diff)
                        await company.fetch_related("currency")
                        for slot in by_location.values():
                            if not slot["amount"]:
                                continue
                            await cls.create(
                                valuation_date=now,
                                product_variant=variant,
                                uom=slot["uom"],
                                location=slot["location"],
                                quantity=0.0,
                                remaining_qty=0.0,
                                unit_cost=slot["amount"],
                                move_type="Adjustment",
                                company=company,
                                currency=company.currency,
                                origin=origin,
                            )
                        delta = _money(sum(slot["amount"] for slot in by_location.values()))
                        if not delta:
                            continue
                        await cls.post_revaluation_entry(
                            company=company,
                            date=await company_today(company),
                            reference=origin,
                            narration=t(
                                "Inventory revaluation: {product} on hand restated at its new "
                                "standard cost.",
                                product=variant.display_name,
                            ),
                            entries=[{"product": variant.product, "amount": delta}],
                        )
                        done.append((company, variant, delta))
        return done

    async def post_revaluation_entry(cls, company, date, reference, narration, entries):
        """GL hook for a value change that is not a stock movement — a costing-method change,
        a new standard cost.

        ``entries`` is a list of ``{"product": Product, "amount": float}`` where a positive
        amount raises the value of stock on hand. A no-op in the free inventory app, which
        keeps a cost ledger and no accounts; ``inventory_accounting`` overrides it to post
        one balanced entry against each category's stock valuation and adjustment accounts.
        """
        return None
