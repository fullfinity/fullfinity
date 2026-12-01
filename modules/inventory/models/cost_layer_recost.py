# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

from . import _costing_context as costing_ctx
from .cost_layer import _money, _pool_update_ctx


class CostLayerRecost(Model):
    """Back-dated movements: stock is valued in the order it really moved.

    A movement carries an effective date (`TransferMove.move_date`). Dated now, it is
    valued against the pool as it stands — the ordinary path. Dated behind movements
    already recorded for the same product, the pool it should have met no longer exists:
    later issues have drawn on what was there, and a receipt it should have fed them was
    never on hand when they ran. So the movement and every move after it that its goods
    could have reached are valued AGAIN, in effective-date order:

    1. **Undo**, latest first. Every change a later move made to the pool is on record
       (`CostPoolChange`) and is reversed, so the open layers stand exactly as they did at
       the back date. The later moves' own layers are archived — kept, counted by nothing.
       Value added to their goods outside any move (a landed cost, a vendor bill's price
       difference) is set aside to travel with them.
    2. **Re-cost**, earliest first: the back-dated move, then each later move, through the
       very same engine that valued them the first time (`_layers_for_move`) — FIFO
       draws in date order, Average takes the running average at each move's date, a
       negative-stock issue is valued and later trued up exactly as it would have been.
       The set-aside value goes back onto the replacement layers.
    3. **Correct**: each re-costed move's difference (replacement − archived) is booked on
       that move's own date (`_post_recost`), and a module that derived something from a
       move's value refreshes it (`_after_recost`).

    Which moves: under Average every later move of the product in the company — the
    average is the company's. Under FIFO only those whose goods the back-dated move could
    reach: the moves at the same location (and lot), and, following relocations, the
    moves at the places those goods went on to. Standard values every movement at the
    standard, so nothing after it changes: only its own date does.

    Locked periods: a movement dated in a locked period is refused (`TransferMove.
    assert_datable`), and every move it re-costs is dated after it — so each correction is
    dated in an open period, the period of the move it corrects. A closed period is never
    changed, and nothing has to be pushed to "the first open day".
    """

    __inherit__ = "CostLayer"

    async def create_layers_for_move(cls, transfer_move):
        with costing_ctx.recording(transfer_move):
            plan = await cls._recost_plan(transfer_move)
            if plan is None:
                return await super().create_layers_for_move(transfer_move)
        company, later = plan
        return await cls._recost_from(transfer_move, company, later)

    # ------------------------------------------------------------------ the window

    async def _recost_plan(cls, transfer_move):
        """``(company, later_moves)`` when ``transfer_move`` is dated behind moves of its
        product that its value could change; None for the ordinary path."""
        with elevate():
            await transfer_move.fetch_related(
                "product_variant", "location_from", "location_to", "transfer", "lot", "uom"
            )
            variant = transfer_move.product_variant
            if not variant:
                return None
            await variant.fetch_related("product")
            if not variant.product:
                return None
            company = await cls.resolve_move_company(
                transfer_move.transfer, transfer_move.location_from, transfer_move.location_to
            )
            if not company:
                await transfer_move.fetch_related("company")
                company = transfer_move.company
            if not company:
                return None
            with as_company(company.id):
                if await cls._get_costing_method(variant.product) == "Standard":
                    return None
                if not await cls.carries_value(variant, company):
                    return None
                later = (
                    await cls.filter(
                        product_variant=variant.id, company=company.id,
                        valuation_date__gt=transfer_move.move_date,
                    )
                    .order_by("valuation_date ASC", "id ASC")
                    .all()
                )
                if not later:
                    return None
                await cls._assert_recostable(variant, company, transfer_move.move_date, later)
                moves = await cls._reachable_moves(transfer_move, variant, later)
        if not moves:
            return None
        return company, moves

    async def assert_recostable(cls, product_variant, company, move_date):
        """Refuse a back date the cost of ``product_variant`` cannot be rebuilt from — THE
        one check, asked by `create_layers_for_move` and by a transfer before validating."""
        if not company or move_date is None:
            return
        with elevate(), as_company(company.id):
            await product_variant.fetch_related("product")
            if await cls._get_costing_method(product_variant.product) == "Standard":
                return
            later = await cls.filter(
                product_variant=product_variant.id, company=company.id, valuation_date__gt=move_date,
            ).order_by("valuation_date ASC", "id ASC").all()
            if later:
                await cls._assert_recostable(product_variant, company, move_date, later)

    async def _assert_recostable(cls, variant, company, move_date, later):
        """Two things after ``move_date`` stop the moves after it from being valued again:

        - a REVALUATION of the product's stock — a costing-method change or a new standard
          cost (a layer naming its origin), or a production run settling what it consumed
          (quantity written outside any move). What a run MADE is not one
          (`_settled_output`). Each was measured against the
          stock on hand at its own date, and a movement dated before it changes that stock.
          Re-valuing it would mean re-running the revaluation, which no back date may do.
        - a move recorded before costs kept their pool history (`TransferMove.pool_tracked`)
          — what it drew from the pool is not known, so it cannot be undone.
        """
        for layer in later:
            if layer.transfer_move_id:
                continue
            if await cls._settled_output(layer):
                continue
            if layer.quantity or layer.origin:
                await variant.fetch_related("product")
                raise UserError(
                    t(
                        "{product} was revalued on {date} ({what}) — the stock it valued is "
                        "what was on hand that day. A movement cannot be dated before it. "
                        "Date it on or after {date}.",
                        product=variant.display_name or variant.product.name,
                        date=readable_date(layer.valuation_date.date()),
                        what=layer.origin or t("a production run settled"),
                    )
                )
        move_ids = sorted({layer.transfer_move_id for layer in later if layer.transfer_move_id})
        untracked = await get_model("TransferMove").filter(
            id__in=move_ids or [0], pool_tracked=False
        ).order_by("move_date DESC").first()
        if untracked:
            raise UserError(
                t(
                    "{product} has a movement on {date} ({origin}) recorded before stock "
                    "costs kept their history, so the costs after it cannot be rebuilt. Date "
                    "this movement on or after {date}.",
                    product=variant.display_name or variant.product.name,
                    date=readable_date(untracked.move_date.date()),
                    origin=untracked.origin or t("a stock movement"),
                )
            )

    async def _settled_output(cls, layer):
        """Whether ``layer`` is a production run's settlement RECEIVING what the run made —
        which a back date does not need to re-run.

        Settling a run fills, at the production location, the negative layers its output
        moves left there (`settle_production_run`): a closed layer (nothing remains) whose
        value is exactly what those output moves took out. It nets them to nothing; it
        changes no stock on hand and nothing an average reads. The output moves themselves
        are re-costed like any other (at what the run gave them), and a variance folded
        into the goods is a value adjustment, re-split like any other. So a delivery of a
        MANUFACTURED product may be dated back across its runs.

        The settlement's other half — drawing the CONSUMED components off production — is
        not replayable: it consumes layers outside any move, and re-costing the move that
        brought a component into production would reopen them. A component's back date
        across a settled run therefore stays refused, as does any revaluation that names
        its origin (a new standard cost, a costing-method change)."""
        if layer.origin or layer.quantity <= 0 or layer.remaining_qty:
            return False
        await layer.fetch_related("location")
        return bool(layer.location) and layer.location.location_type == "Production"

    async def _lift_settled_output(cls, transfer_move, variant, company):
        """Archive what production runs settled after ``transfer_move`` received of
        ``variant`` (the fill and its rounding row), so the replay's averages do not count
        it before the output moves it nets against are re-recorded. Returns
        ``[(key, layer)]`` in date order, to be restored at their own moment."""
        rows = await cls.filter(
            product_variant=variant.id, company=company.id, transfer_move__isnull=True,
            valuation_date__gt=transfer_move.move_date, location__location_type="Production",
        ).order_by("valuation_date ASC", "id ASC").all()
        lifted = []
        for layer in rows:
            if layer.pooled_split or layer.origin or layer.remaining_qty or layer.quantity < 0:
                continue
            await cls._set_remaining(layer, 0.0, 0.0, active=False)
            lifted.append(((layer.valuation_date, layer.id), layer))
        return lifted

    async def _reachable_moves(cls, transfer_move, variant, later):
        """The moves recorded after ``transfer_move`` whose value it can change, in date
        order. Average: all of them (one average per company). FIFO: those meeting its
        goods — same place (and lot) — following each relocation to where the goods went."""
        by_move = {}
        order = []
        for layer in later:
            move_id = layer.transfer_move_id
            if not move_id or move_id == transfer_move.id:
                continue
            if move_id not in by_move:
                by_move[move_id] = []
                order.append(move_id)
            by_move[move_id].append(layer)
        if not order:
            return []

        TransferMove = get_model("TransferMove")
        moves = {
            move.id: move
            for move in await TransferMove.filter(id__in=order).prefetch_related(
                "product_variant", "location_from", "location_to", "transfer", "lot", "uom"
            ).all()
        }
        # Effective-date order, the order the goods moved in.
        ordered = sorted(moves.values(), key=lambda move: (move.move_date, move.id))

        if await cls._get_costing_method(variant.product) == "Average":
            return ordered

        tracked = variant.product.tracking in ("Lot", "Serial")

        def key(location_id, lot_id):
            return (location_id, lot_id if tracked else None)

        reach = set()
        for location in (transfer_move.location_from, transfer_move.location_to):
            if cls._holds_value(location):
                reach.add(key(location.id, transfer_move.lot_id))
        reached = []
        for move in ordered:
            keys = {key(layer.location_id, layer.lot_id) for layer in by_move[move.id]}
            for location in (move.location_from, move.location_to):
                if cls._holds_value(location):
                    keys.add(key(location.id, move.lot_id))
            if keys & reach:
                reached.append(move)
                reach |= keys
        return reached

    # ------------------------------------------------------------------ the replay

    async def _recost_from(cls, transfer_move, company, later):
        """Value ``transfer_move`` and re-value ``later`` in date order (see the class)."""
        TransferMove = get_model("TransferMove")
        CostPoolChange = get_model("CostPoolChange")
        variant = transfer_move.product_variant
        archived = {}  # move id -> its layers before the re-cost
        carried = {}  # move id -> {(location id, lot id): value added outside any move}
        # Every undo, fold and re-valuation is kept to the company currency's own precision —
        # a dinar's three decimals, not a hard-coded two.
        await cls._use_money_of(company)
        with elevate(), as_company(company.id):
            # 0. Lift the pooled value adjustments the back date reaches into (Average: a
            #    landed cost or bill difference whose split depends on the history it now
            #    joins) — re-applied at their own moment in step 2, split again.
            lifted = await cls._lift_pooled_adjustments(transfer_move, variant, company)
            resplits = []
            # ...and the production runs settled since (what they MADE, `_settled_output`):
            # out of the pool while the moves before them replay, back at their own moment.
            settled = await cls._lift_settled_output(transfer_move, variant, company)

            # 1. Undo, latest first.
            for move in reversed(later):
                changes = await CostPoolChange.filter(transfer_move=move.id).all()
                undo = {}  # layer id -> (quantity, value) this move took off it
                for change in changes:
                    qty, value = undo.get(change.layer_id, (0.0, 0.0))
                    undo[change.layer_id] = (qty + change.quantity, value + change.value)
                if undo:
                    for layer in await cls.filter(id__in=list(undo)).include_archived().all():
                        qty, value = undo[layer.id]
                        await cls._set_remaining(
                            layer,
                            round(layer.remaining_qty - qty, 6),
                            _money(layer.remaining_value - value),
                        )
                    await CostPoolChange.delete(changes)
                layers = await cls.filter(transfer_move=move.id).all()
                folds = {}
                if layers:
                    for change in await CostPoolChange.filter(
                        layer__in=[layer.id for layer in layers], transfer_move__isnull=True
                    ).prefetch_related("layer").all():
                        slot = (change.layer.location_id, change.layer.lot_id)
                        folds[slot] = _money(folds.get(slot, 0.0) + change.value)
                carried[move.id] = {slot: value for slot, value in folds.items() if value}
                archived[move.id] = layers
                for layer in layers:
                    await cls._set_remaining(layer, 0.0, 0.0, active=False)

            # 2. Re-cost, earliest first — the back-dated move, then the rest.
            pending_token = costing_ctx.pending_move.set(transfer_move)
            try:
                with costing_ctx.recording(transfer_move, replay=True):
                    own = await cls._layers_for_move(transfer_move, company)
                await cls._restate_move_cost(transfer_move, own)
                results = []
                for move in later:
                    while settled and settled[0][0] < (move.move_date, move.id):
                        await cls._set_remaining(settled.pop(0)[1], 0.0, 0.0, active=True)
                    while lifted and lifted[0][0] < (move.move_date, move.id):
                        _key, _adjustment, _before = lifted.pop(0)
                        resplits.append(await cls._reapply_pooled_adjustment(_adjustment, variant, company, before=_before))
                    with costing_ctx.recording(move, replay=True):
                        await move.product_variant.fetch_related("product")
                        fresh = await cls._layers_for_move(move, company)
                    fresh = fresh + await cls._carry_folds(move, fresh, carried.get(move.id) or {}, company)
                    await cls._restate_move_cost(move, fresh)
                    results.append((move, archived[move.id], fresh))
                while lifted:
                    _key, _adjustment, _before = lifted.pop(0)
                    resplits.append(await cls._reapply_pooled_adjustment(_adjustment, variant, company, before=_before))
                while settled:
                    await cls._set_remaining(settled.pop(0)[1], 0.0, 0.0, active=True)
            finally:
                costing_ctx.pending_move.reset(pending_token)

            # 3. Book the differences, then let whatever derived from a move's value catch up.
            await cls._post_resplit(company, transfer_move, [r for r in resplits if r[1]])
            await cls._post_recost(company, results)
            await cls._after_recost(company, [move for move, _old, _new in results])
        return own

    async def _lift_pooled_adjustments(cls, transfer_move, variant, company):
        """Take out of the pool every value adjustment of ``variant`` that had seen movements
        dated after ``transfer_move`` — exactly what it folded into the open layers
        (`CostPoolChange.adjustment`) — and archive its value-only layers (one per location it
        was booked at; they share a key). Returns ``[(through key, primary layer, total
        capitalised before)]`` in the order they were applied."""
        from datetime import datetime
        CostPoolChange = get_model("CostPoolChange")
        candidates = await cls.filter(
            product_variant=variant.id, company=company.id, transfer_move__isnull=True, quantity=0,
        ).order_by("id").all()
        groups = {}
        order = []
        for adjustment in candidates:
            split = adjustment.pooled_split or {}
            through = split.get("through")
            if not through:
                continue
            key = (datetime.fromisoformat(through[0]), through[1])
            if not transfer_move.move_date < key[0]:
                continue  # it had seen nothing dated after the back date
            group_key = split.get("key") or f"layer:{adjustment.id}"
            if group_key not in groups:
                groups[group_key] = [key, None, 0.0]
                order.append(group_key)
            entry = groups[group_key]
            if split.get("primary", True) and entry[1] is None:
                entry[1] = adjustment
            entry[2] = _money(entry[2] + float(adjustment.total_cost))
            changes = await CostPoolChange.filter(adjustment=adjustment.id).all()
            by_layer = {}
            for change in changes:
                by_layer[change.layer_id] = _money(by_layer.get(change.layer_id, 0.0) + change.value)
            if by_layer:
                for layer in await cls.filter(id__in=list(by_layer)).include_archived().all():
                    await cls._set_remaining(
                        layer, layer.remaining_qty, _money(layer.remaining_value - by_layer[layer.id])
                    )
                await CostPoolChange.delete(changes)
            await cls._set_remaining(adjustment, 0.0, 0.0, active=False)
        lifted = [tuple(groups[k]) for k in order if groups[k][1] is not None]
        lifted.sort(key=lambda item: item[0])
        return lifted

    async def _reapply_pooled_adjustment(cls, adjustment, variant, company, before=None):
        """Apply a lifted adjustment again at its own moment of the replay — the same amount
        on the same receipts (or the layers that replaced them), split by the pool as it now
        stands. Returns ``(new layer's variant, capitalised now − capitalised before)``."""
        split = adjustment.pooled_split
        targets = []
        for old in await cls.filter(id__in=split.get("targets") or [0]).include_archived().all():
            if old.active:
                targets.append(old)
                continue
            if old.transfer_move_id:
                targets += await cls.filter(
                    transfer_move=old.transfer_move_id, location=old.location_id, quantity__gt=0,
                ).all()
        await adjustment.fetch_related("location")
        with costing_ctx.recording(None):
            capitalized, _expensed = await cls.apply_value_adjustment(
                variant, company, split["amount"], targets,
                location=adjustment.location, valuation_date=adjustment.valuation_date,
                extra_vals=await cls._adjustment_extra_vals(adjustment), through=split["through"],
            )
        was = before if before is not None else float(adjustment.total_cost)
        return variant, _money(capitalized - was)

    async def _adjustment_extra_vals(cls, adjustment):
        """What a re-split value-only layer carries over from the one it replaces — the seam
        for the module that owns the adjustment (a landed cost's link)."""
        return {}

    async def _post_resplit(cls, company, transfer_move, resplits):
        """Book what re-splitting pooled value adjustments moved between stock and cost of
        sales — the seam, a no-op in the cost ledger (``resplits``: ``[(variant, more
        capitalised)]``; positive moves value from cost of sales into stock)."""
        return None

    async def _set_remaining(cls, layer, quantity, value, active=None):
        """Undo-side write of a layer's remaining figures — NOT a pool change in its own
        right (it takes one back), so unlike `write_remaining` it records nothing."""
        vals = {"remaining_qty": max(quantity, 0.0), "remaining_value": value}
        if active is not None:
            vals["active"] = active
        token = _pool_update_ctx.set(True)
        try:
            await cls.update([layer], **vals)
        finally:
            _pool_update_ctx.reset(token)

    async def _carry_folds(cls, move, fresh, folds, company):
        """Put value added to ``move``'s goods outside any move back onto its replacement
        layers, where those goods are still on hand. What finds none of them on hand —
        the goods have all gone since — leaves stock as cost of sales, on the move's date."""
        extra = []
        for (location_id, lot_id), value in folds.items():
            targets = [
                layer for layer in fresh
                if layer.quantity > 0 and layer.remaining_qty > 0
                and layer.location_id == location_id and layer.lot_id == lot_id
            ]
            if targets:
                held = sum(layer.remaining_qty for layer in targets)
                left = value
                with costing_ctx.recording(None):
                    for index, layer in enumerate(targets):
                        share = left if index == len(targets) - 1 else _money(value * layer.remaining_qty / held)
                        left = _money(left - share)
                        await cls.write_remaining(
                            layer, layer.remaining_qty, value=_money(layer.remaining_value + share)
                        )
                continue
            await company.fetch_related("currency")
            with costing_ctx.recording(move):
                extra.append(
                    await cls.create(
                        valuation_date=move.move_date,
                        product_variant=move.product_variant,
                        uom=move.uom,
                        location=location_id,
                        lot=lot_id,
                        move_type="Delivery",
                        transfer=move.transfer,
                        company=company,
                        currency=company.currency,
                        quantity=0.0,
                        remaining_qty=0.0,
                        unit_cost=-value,
                    )
                )
        return extra

    async def _restate_move_cost(cls, move, layers):
        """What one unit of ``move`` was valued at, now: the value its issue side took off
        the books over its quantity. A move that issued nothing (a receipt) keeps the cost
        it came in at."""
        if not move.quantity or not cls._holds_value(move.location_from):
            return
        out = [layer for layer in layers if layer.location_id == move.location_from_id]
        if not any(layer.quantity < 0 for layer in out):
            return
        value = -sum(float(layer.total_cost) for layer in out)
        await get_model("TransferMove").restate_unit_cost(move, value / move.quantity)

    async def _post_recost(cls, company, results):
        """Book what re-costing changed — the seam, a no-op in the cost ledger.

        ``results`` is ``[(move, archived_layers, replacement_layers)]``: for each re-costed
        move, the layers it had and the ones that replace them. Their difference is the
        correction; `inventory_accounting` posts it, dated on the move's own date.
        """
        return None

    async def _after_recost(cls, company, moves):
        """Seam for whatever was derived from a move's value — a sale's recognized cost of
        goods sold — to catch up with re-costed ``moves``. Nothing derives from it here."""
        return None
