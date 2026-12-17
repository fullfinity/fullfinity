# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import rounding_to_digits
from datetime import timedelta


class LandedCost(Model):
    """Distribute additional costs (freight, duty, insurance, …) over the products
    received on one or more receipts (and, via the mrp bridge, manufacturing orders),
    increasing their inventory valuation.

    Each cost line carries its own split method, so freight can spread by value while
    duty spreads by weight on the same document. Validating allocates every line across
    the target goods and folds each share into the goods that carry actual cost (FIFO,
    Average), recorded by a value-only ``Adjustment`` cost layer per product. A product
    held at a STANDARD cost (`CostLayer.carries_actual_cost`) keeps its standard: its
    share is a variance — purchase price variance on a receipt, production variance on a
    manufacturing order — never stock. When the company runs automated inventory
    valuation, one entry posts all of it (Dr Stock Valuation / Dr the variance account /
    Cr each cost line's account), reusing the shared inventory posting helper.
    """

    _verbose_name = "Landed Cost"
    # Unique within the COMPANY, matching how it is numbered: each company
    # counts its own, so two may hold the same reference.
    _unique_together = [("company", "name")]
    # Numbered from the documents that exist, not a stored counter — see
    # `_numbering`. Scope is stated rather than assumed.
    _numbering = {
        "name": {
            "when": "create",
            "sequence": "landed_cost_sequence",
            "date": "date",
        },
    }
    _name_field = "name"

    # Once validated (Posted) or Cancelled the document has adjusted cost layers and
    # posted a capitalization journal entry, so it must be frozen against backend edits.
    # Only `state` stays writable so action_cancel can transition Posted → Cancelled;
    # every other post-freeze write (the reversal cost layers) happens inside elevate().
    _controlled_edits = [{
        "rows": True,
        "exclusions": ["state"],
        "condition": "Q(state__in=['Posted', 'Cancelled'])",
    }]
    _track = True
    _collaborate = True

    # Unique: this is the document's identity. Nothing refused a second row carrying
    # the same number, so a concurrency bug in the generator went unnoticed until two
    # orders turned up as SO-2026-00022. The engine fills it from `_numbering` before the
    # row is written, and the column carries NO `default=`: `_fill_numbered_fields` skips
    # a column that already holds a value, so a "Draft" placeholder is what every row
    # would land with — and the second one dies on this constraint.
    name = Char(max_length=50, required=True, clone=False, description="Reference")
    date = Date(default=lambda self: company_today(), required=True, description="Date")
    company = ManyToOne(
        "Company",
        related_name="landed_costs",
        required=True,
        on_delete="CASCADE",
        description="Company",
        default=lambda self: get_user_company(self),
    )
    currency = ManyToOne(
        "Currency",
        related_name="landed_costs",
        on_delete="RESTRICT",
        description="Currency",
        default=lambda self: self.get_default_currency(),
    )
    state = Selection(choices=["Draft", "Posted", "Cancelled"], default="Draft", clone=False, description="Status")
    # What the charges are spread over — one kind of document per landed cost, and only
    # its picker is shown. Each app that brings a kind adds it (`_selection_add`): purchase
    # orders through the purchase bridge, manufacturing orders through the mrp bridge. A
    # mixed list was possible before and read as two unrelated required inputs; a freight
    # bill is for goods bought, an outside-processing charge for goods made — never one
    # document covering both.
    applies_to = Selection(
        choices=["Receipts"],
        max_length=40,
        required=True,
        description="Applies To",
        default=lambda self: self._default_applies_to(),
        hint="Which documents' goods these charges are spread over.",
    )
    transfers = ManyToMany(
        "Transfer",
        related_name="landed_costs",
        through="FkLandedCostTransfer",
        description="Receipts",
        searchable=True,
        clone=False,
        filter="Q(transfer_type__move_type='Receipt') & Q(state='Done')",
    )
    vendor_bill = ManyToOne(
        "FinancialDocument",
        related_name="landed_costs",
        on_delete="SET NULL",
        description="Vendor Bill",
        hint="The bill these charges were invoiced on, if the landed cost was created from one.",
    )
    journal = ManyToOne(
        "Journal",
        related_name="landed_costs",
        on_delete="SET NULL",
        description="Journal",
        hint="Journal for the capitalization entry (defaults to the configured Inventory Journal).",
    )
    journal_entry = ManyToOne(
        "JournalEntry",
        related_name="landed_costs",
        on_delete="SET NULL",
        description="Journal Entry",
        clone=False,
    )
    # The entry cancelling posted to take the cost back out. Linked so it belongs to this
    # landed cost like the capitalization entry does — cancelling it by hand would book the
    # cost into stock a second time while this record reads Cancelled.
    reversal_entry = ManyToOne(
        "JournalEntry",
        related_name="reversed_landed_costs",
        on_delete="SET NULL",
        description="Reversal Entry",
        clone=False,
    )
    cost_lines = OneToMany("LandedCostLine", related_name="landed_cost", description="Cost Lines", clone=True)
    allocations = OneToMany("LandedCostAllocation", related_name="landed_cost", description="Valuation Adjustments")
    cost_layers = OneToMany("CostLayer", related_name="landed_cost", description="Cost Layers", clone=False)
    amount_total = Monetary(
        default=0.0,
        currency_field="currency",
        store=True,
        calculate="compute_amount_total",
        description="Total",
    )

    def _default_applies_to(self):
        """Overridable: the kind a new landed cost starts on. A bridge whose kind is the one
        people usually reach for (purchase orders) answers it and passes the rest on."""
        return "Receipts"

    async def get_default_currency(self):
        company = await get_user_company(self)
        if company:
            await company.fetch_related("currency")
            return company.currency
        return None

    @Model.calculate("cost_lines", "cost_lines__amount", "currency")
    async def compute_amount_total(self):
        await self.fetch_related("currency")
        for record in self:
            digits = rounding_to_digits(record.currency.rounding if record.currency else None, default=2)
            record.amount_total = round(sum(l.amount for l in (record.cost_lines or [])), digits)

    async def _digits(self):
        """(document currency decimals, company currency decimals): a cost line and its
        shares are in the landed cost's currency, the stock value it becomes in the
        company's — 2 for dollars, 3 for dinars."""
        await self.fetch_related("currency", "company")
        document = rounding_to_digits(self.currency.rounding if self.currency else None, default=2)
        return document, await get_model("CostLayer").money_digits(self.company)

    # `create` is not overridden: its only job was numbering, which the model
    # now declares in `_numbering` and the engine fills.

    # ------------------------------------------------------------------ targets
    async def _target_layers(self):
        """Overridable hook: return a list of ``(cost_layer, transfer, manufacturing_order)``
        tuples whose received goods these costs distribute over. Base implementation
        returns the incoming ``Receipt`` layers of every selected transfer; the mrp
        bridge appends manufacturing-order finished-good layers.
        """
        if self.applies_to != "Receipts":
            return []
        await self.fetch_related("transfers")
        return await self._receipt_layers(self.transfers or [])

    async def _receipt_layers(self, transfers):
        """``(cost_layer, transfer, None)`` for the goods each receipt brought in — shared by
        a landed cost applied to receipts and one applied to purchase orders (their receipts)."""
        CostLayer = get_model("CostLayer")
        result = []
        for transfer in transfers:
            layers = (
                await CostLayer.filter(transfer=transfer, move_type="Receipt")
                .prefetch_related("product_variant", "product_variant__product", "location")
                .all()
            )
            for layer in layers:
                result.append((layer, transfer, None))
        return result

    async def _unused_target_vals(self):
        """Overridable: the writes that clear every target list `applies_to` did not choose.

        Switching the kind hides the old picker but keeps what was picked in it; left there,
        a validated landed cost would still be listed on receipts it never touched. Each
        module that adds a kind clears its own list when another is chosen, and passes on.
        """
        if self.applies_to != "Receipts":
            await self.fetch_related("transfers")
            if self.transfers:
                return {"transfers": [["clear"]]}
        return {}

    async def _collect_target_bases(self):
        """Aggregate the target layers into cost bases keyed by
        ``(transfer, manufacturing_order, variant, location)`` with qty/value/weight/volume.
        """
        bases = {}
        for layer, transfer, mo in await self._target_layers():
            variant = layer.product_variant
            product = variant.product if variant else None
            location = layer.location
            key = (
                transfer.id if transfer else None,
                mo.id if mo else None,
                variant.id if variant else None,
                location.id if location else None,
            )
            base = bases.get(key)
            if not base:
                base = {
                    "variant": variant,
                    "location": location,
                    "transfer": transfer,
                    "manufacturing_order": mo,
                    "qty": 0.0,
                    "value": 0.0,
                    "weight": 0.0,
                    "volume": 0.0,
                }
                bases[key] = base
            qty = layer.quantity
            base["qty"] += qty
            base["value"] += layer.total_cost
            base["weight"] += qty * product.weight if product else 0.0
            base["volume"] += qty * product.volume if product else 0.0
        return list(bases.values())

    def _base_weight(self, base, method):
        if method == "Equal":
            return 1.0
        if method == "By Quantity":
            return base["qty"] or 0.0
        if method == "By Weight":
            return base["weight"] or 0.0
        if method == "By Volume":
            return base["volume"] or 0.0
        return base["value"] or 0.0  # By Value (default)

    async def _allocation_vals(self, line, base, share):
        """Build a LandedCostAllocation row for one cost line against one base.
        Overridden by the mrp bridge to also stamp ``manufacturing_order``.

        Whether the share goes onto the goods or is a variance is decided here, once, by
        `CostLayer.carries_actual_cost` — and stored on the row, so cancelling takes back
        exactly what validating booked even if the product's costing has changed since.
        """
        variant = base["variant"]
        at_standard = bool(variant) and not await get_model("CostLayer").carries_actual_cost(variant)
        return {
            "landed_cost": self.id,
            "cost_line": line.id,
            "product_variant": base["variant"].id if base["variant"] else None,
            "transfer": base["transfer"].id if base["transfer"] else None,
            "location": base["location"].id if base["location"] else None,
            "quantity": base["qty"],
            "prev_value": round(base["value"], (await self._digits())[1]),
            "additional_cost": share,
            "booked_as_variance": at_standard,
        }

    def _variance_role(self, allocation):
        """The account role a share held at standard is booked to. A charge on received
        goods is what buying them cost beyond standard: a purchase price variance. The mrp
        bridge answers production variance for a share on a manufacturing order."""
        return "purchase_price_variance"

    # ------------------------------------------------------------------ actions
    async def action_compute(self):
        """Rebuild the valuation-adjustment breakdown from the current lines and targets."""
        if self.state != "Draft":
            raise UserError("Only draft landed costs can be recomputed.")
        unused = await self._unused_target_vals()
        if unused:
            await self.update(**unused)
        await self._validate_target_companies()
        await self.fetch_related("cost_lines", "allocations")

        LandedCostAllocation = get_model("LandedCostAllocation")
        if self.allocations:
            await LandedCostAllocation.delete(list(self.allocations))

        bases = await self._collect_target_bases()
        if not bases:
            return

        rows = []
        digits, _company_digits = await self._digits()
        for line in self.cost_lines or []:
            amount = round(line.amount, digits)
            if amount == 0:
                continue
            method = line.split_method or "By Value"
            weights = [self._base_weight(b, method) for b in bases]
            total_weight = sum(weights)
            if total_weight <= 0:
                # Skipping it left the line out of the goods' cost while the capitalization
                # entry still credited it in full — stock valuation ahead of the cost ledger
                # by exactly this line, with nothing raised.
                raise UserError(t(
                    "Cost line '{line}' can't be split {method}: the goods it applies to give "
                    "it nothing to split by. Choose another split method.",
                    line=line.description, method=line.split_method,
                ))
            allocated = 0.0
            last = len(bases) - 1
            for idx, (base, weight) in enumerate(zip(bases, weights)):
                if idx == last:
                    share = round(amount - allocated, digits)  # last base absorbs rounding drift
                else:
                    share = round(amount * weight / total_weight, digits)
                    allocated += share
                if share == 0:
                    continue
                rows.append(await self._allocation_vals(line, base, share))

        if rows:
            await LandedCostAllocation.create(rows)

    async def _validate_target_companies(self):
        await self.fetch_related("transfers", "company")
        for transfer in self.transfers or []:
            await transfer.fetch_related("company")
            if transfer.company and self.company and transfer.company.id != self.company.id:
                raise UserError(
                    t(
                        "Receipt '{transfer_name}' belongs to another company. All targets must "
                        "belong to {company_name}.",
                        transfer_name=transfer.name,
                        company_name=self.company.name,
                    )
                )

    async def action_validate(self):
        if self.state != "Draft":
            raise UserError("Only draft landed costs can be validated.")
        await self.fetch_related("cost_lines", "company", "currency")
        total = round(sum(l.amount for l in (self.cost_lines or [])), (await self._digits())[0])
        if total <= 0:
            raise UserError("Add at least one cost line with a positive amount.")

        await self.action_compute()
        await self.fetch_related(
            "allocations", "allocations__product_variant", "allocations__location", "allocations__cost_line"
        )
        if not self.allocations:
            raise UserError(
                "Nothing to allocate. Choose at least one document under Applies To whose "
                "goods have been received."
            )

        groups = await self._value_groups()
        when = await self._valued_at(groups, sign=1)
        await self._apply_groups(groups, sign=1, when=when)
        await self._post_capitalization_entry(groups, sign=1, when=when)
        await self.update(state="Posted")
        return await get_action(model="LandedCost", record_id=self.id)

    async def _value_groups(self):
        """The cost to add per (variant, location), in COMPANY currency, with the layers that
        received those goods. Shares booked as a variance are grouped apart, per account
        role, and carry no layers: they never touch the goods.

        Cost layers and the inventory entry are both kept in the company's currency. A cost
        entered in a foreign currency (a freight invoice in CAD) is translated once, here,
        at the landed cost's date — so the subledger and the general ledger move by the same
        amount.
        """
        await self.fetch_related(
            "company", "allocations", "allocations__product_variant", "allocations__location",
        )
        groups = {}
        for alloc in self.allocations or []:
            variant = alloc.product_variant
            location = alloc.location
            role = self._variance_role(alloc) if alloc.booked_as_variance else None
            key = (variant.id if variant else None, location.id if location else None, role)
            group = groups.get(key)
            if not group:
                group = {
                    "variant": variant, "location": location, "amount": 0.0, "targets": [],
                    "variance_role": role,
                }
                groups[key] = group
            group["amount"] += alloc.additional_cost

        for layer, _transfer, _mo in await self._target_layers():
            key = (layer.product_variant_id, layer.location_id, None)
            if key in groups:
                groups[key]["targets"].append(layer)

        for group in groups.values():
            digits, company_digits = await self._digits()
            group["amount"] = round(
                await self._to_company(round(group["amount"], digits), self.company), company_digits
            )
        return groups

    async def _valued_at(self, groups, sign):
        """The moment the cost enters (or, ``sign`` -1, leaves) the goods — one moment for the
        cost ledger and the general ledger alike, in UTC like every movement.

        It is folded into the pool as it stands NOW, so it can be no later than now: the
        document's date is a calendar day in the user's zone, and its midnight read as UTC
        sat hours in the future in any zone ahead of UTC — after the very movements recorded
        since, and missing from an as-of valuation taken in between. Dated on a past day it
        counts from the end of that day where the company is (not UTC's end of it: hours
        early or late, and on the neighbouring day's books near midnight). Either way never
        before the goods it is added to arrived. A cancellation takes it out now."""
        now = utc_now()
        if sign < 0:
            return now
        if self.date >= await company_today(self.company_id):
            when = now
        else:
            next_start = await company_day_start(self.date + timedelta(days=1), self.company_id)
            when = (next_start - timedelta(microseconds=1)).replace(tzinfo=None)
        arrived = [
            layer.valuation_date
            for group in groups.values() for layer in group["targets"] if layer.valuation_date
        ]
        if arrived:
            when = max(when, max(arrived))
        return min(when, now)

    async def _apply_groups(self, groups, sign, when):
        """Fold each group's cost into the goods it belongs to (``sign`` -1 takes it back
        out, on cancel). Records on each group how much was capitalized — the units still
        on hand — and how much was expensed — the units already sold, whose cost of sales
        is understated by exactly that share. A group held at standard touches no layer:
        the whole of it is the variance."""
        CostLayer = get_model("CostLayer")
        for group in groups.values():
            group["capitalized"], group["expensed"], group["variance"] = 0.0, 0.0, 0.0
            if not group["variant"] or not group["amount"]:
                continue
            if group["variance_role"]:
                group["variance"] = sign * group["amount"]
                continue
            # Valued at the moment its entry is dated (`_valued_at`), so the cost ledger and
            # the general ledger move together.
            capitalized, expensed = await CostLayer.apply_value_adjustment(
                group["variant"], self.company, sign * group["amount"], group["targets"],
                location=group["location"], extra_vals={"landed_cost": self},
                valuation_date=when,
            )
            group["capitalized"], group["expensed"] = capitalized, expensed

    async def _post_capitalization_entry(self, groups, sign, when):
        """When automated inventory valuation is on, post the entry behind the groups:
        Dr Stock Valuation (the capitalized share), Dr Cost of Sales (the share for goods
        already sold) and Dr the variance account (the share of goods held at standard) /
        Cr each cost line's account. ``sign`` -1 posts the reversal.
        """
        await self.fetch_related("company", "company__currency", "cost_lines", "cost_lines__account", "currency")
        company = self.company
        if not company:
            return
        perpetual = await get_model("CompanyConfig").get_value("perpetual_inventory", company.id, default=False)
        if not perpetual:
            return

        journal = self.journal
        if not journal:
            # Resolve without forcing setup: the inventory_journal override → the company's
            # first Miscellaneous journal → the shipped company-less one. Mirrors
            # CostLayer._resolve_inventory_journal so both inventory-posting paths agree.
            journal = await get_model("Journal").resolve_default(
                company.id, "Miscellaneous", config_key="inventory_journal"
            )
        if not journal:
            raise ConfigurationError(
                "Automated inventory valuation is on but no Miscellaneous journal exists "
                "to post the landed cost capitalization entry to. Add one in Accounting, or "
                "turn off Automated Inventory Valuation in Settings → Inventory."
            )

        Account = get_model("Account")
        # Signed amount per account: positive is a debit when capitalizing.
        by_account = {}

        def add(account, amount):
            slot = by_account.setdefault(account.id, {"account": account, "amount": 0.0})
            slot["amount"] += amount

        for group in groups.values():
            variant = group["variant"]
            if not variant:
                continue
            await variant.fetch_related("product")
            # Read as the landed cost's company: the category's accounts are each company's own.
            category = await get_model("CostLayer").posting_category(
                variant.product.category_id if variant.product else None, company.id
            )
            if not category:
                raise ConfigurationError("A target product has no category to post landed cost valuation.")
            if group["capitalized"]:
                # Fall back to the stock_valuation role (mapping → chart) so landed cost
                # posts without per-category setup; resolve_role raises a clear "Key
                # Accounts" error only if the chart has no valuation account at all.
                account = category.stock_valuation_account or await Account.resolve_role(
                    "stock_valuation", company_id=company.id
                )
                add(account, group["capitalized"])
            if group["expensed"]:
                account = category.expense_account or await Account.resolve_role(
                    "default_expense", company_id=company.id
                )
                add(account, group["expensed"])
            if group["variance"]:
                account = await Account.resolve_role(group["variance_role"], company_id=company.id)
                add(account, group["variance"])

        lines = []
        digits, company_digits = await self._digits()
        for slot in by_account.values():
            amount = round(slot["amount"], company_digits)
            if amount:
                lines.append({
                    "account": slot["account"],
                    "debit": max(amount, 0.0), "credit": max(-amount, 0.0),
                    "label": self.name,
                })

        total_credit = 0.0
        for line in self.cost_lines or []:
            if not line.account:
                raise ConfigurationError("Every landed cost line needs an account to post the capitalization entry.")
            amount = round(sign * await self._to_company(round(line.amount, digits), company), company_digits)
            total_credit += amount
            lines.append({
                "account": line.account,
                "debit": max(-amount, 0.0), "credit": max(amount, 0.0),
                "label": line.description or self.name,
            })

        # Absorb any currency-rounding drift onto the first inventory line so the entry
        # balances.
        drift = round(sum(l["credit"] - l["debit"] for l in lines), company_digits)
        if drift and lines:
            first = lines[0]
            if first["debit"]:
                first["debit"] = round(first["debit"] + drift, company_digits)
            else:
                first["credit"] = round(first["credit"] - drift, company_digits)

        CostLayer = get_model("CostLayer")
        entry = await CostLayer.post_inventory_entry(
            # The company's day of that moment — its UTC date is the neighbouring day's books
            # for a few hours either side of midnight.
            company=company, journal=journal, date=await company_date(when, company.id),
            reference=self.name if sign > 0 else f"{self.name} (Reversal)", lines=lines,
        )
        if sign > 0:
            await self.update(journal_entry=entry)
        else:
            await self.update(reversal_entry=entry)

    async def _to_company(self, amount, company):
        await self.fetch_related("currency")
        await company.fetch_related("currency")
        if not self.currency or not company.currency or self.currency.id == company.currency.id:
            return amount
        CurrencyRate = get_model("CurrencyRate")
        return await CurrencyRate.convert(amount, self.currency.id, company.currency.id, company.id, self.date)

    async def action_cancel(self):
        if self.state != "Posted":
            raise UserError("Only posted landed costs can be cancelled.")
        await self.fetch_related("company", "currency")

        # Take the cost back out of the goods it went into. What is still on hand comes out
        # of stock; what has been sold since was carried out at the higher cost, so it comes
        # back out of cost of sales — the same split the validation made, made again now.
        groups = await self._value_groups()
        when = await self._valued_at(groups, sign=-1)
        await self._apply_groups(groups, sign=-1, when=when)
        await self._post_capitalization_entry(groups, sign=-1, when=when)

        await self.update(state="Cancelled")
        return await get_action(model="LandedCost", record_id=self.id)


class LandedCostLine(Model):
    _verbose_name = "Landed Cost Line"
    _name_field = "description"

    landed_cost = ManyToOne(
        "LandedCost",
        related_name="cost_lines",
        description="Landed Cost",
        required=True,
        on_delete="CASCADE",
    )
    product = ManyToOne(
        "Product",
        related_name="landed_cost_lines",
        description="Product",
        on_delete="SET NULL",
        hint="A landed-cost product (freight, duty, insurance…).",
    )
    description = Char(
        max_length=255,
        required=True,
        description="Description",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )
    account = ManyToOne(
        "Account",
        related_name="landed_cost_lines",
        description="Account",
        on_delete="RESTRICT",
        hint="Account credited when the charge is capitalized into inventory.",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )
    split_method = Selection(
        choices=["Equal", "By Quantity", "By Value", "By Weight", "By Volume"],
        default="By Value",
        description="Split Method",
    )
    amount = Monetary(default=0.0, description="Amount", currency_field="currency")
    # Currency the line's amount is in — the parent landed cost's.
    currency = ManyToOne(
        "Currency",
        related_name="landed_cost_lines_currency",
        description="Currency",
        related_field="landed_cost__currency",
        store=False,
        on_delete="SET NULL",
    )

    # Picking the cost product (freight, duty, insurance…) names the line and picks the
    # account it is credited to. That is the LINE's rule, so it holds on every path — the
    # form, the API, an import — where it used to be the form's product effect alone: a
    # line created any other way was refused for want of a description, or posted without
    # an account. Each value is the caller's once given (editable computes); a change of
    # product derives it again. A line with no product keeps what it was given.

    # `landed_cost` names whose books the account is read for. It is the line's parent, set
    # when the line is made, so declaring it re-derives nothing a person typed later; the
    # parent's company is deliberately NOT a dependency (re-companying a landed cost must
    # not overwrite a description someone edited).
    @Model.calculate("product", "landed_cost")
    async def compute_from_product(self):
        # The account is the category's expense account AS THE LANDED COST'S COMPANY reads
        # it: `expense_account` is company-scoped, so it answers for the company in force
        # when it is READ — the user's, outside a block, not the books the charge is posted
        # to. So each company's categories are read inside that company, once for every line
        # of that company on the page (never once per line).
        await self.fetch_related("product", "landed_cost")
        fallback_company = env_ctx.get().company_id
        wanted = {}
        for line in self:
            if line.product and line.product.category_id:
                company_id = (line.landed_cost.company_id if line.landed_cost else None) or fallback_company
                wanted.setdefault(company_id, set()).add(line.product.category_id)
        accounts = {}
        ProductCategory = get_model("ProductCategory")
        for company_id, category_ids in wanted.items():
            with as_company(company_id):
                categories = (
                    await ProductCategory.filter(id__in=sorted(category_ids)).include_archived().all()
                )
                # Loaded for the whole set at once — and read inside, because a
                # company-scoped value comes off a record for the company in force when read.
                await categories.fetch_related("expense_account")
                for category in categories:
                    accounts[(company_id, category.id)] = category.expense_account

        for line in self:
            product = line.product
            if not product:
                line.description = line.description
                line.account = line.account
                continue
            line.description = product.name
            company_id = (line.landed_cost.company_id if line.landed_cost else None) or fallback_company
            line.account = accounts.get((company_id, product.category_id)) or line.account

    @Model.ui_effect("product")
    async def on_product_change(self):
        """Clearing the cost product clears what it filled in, so the line doesn't keep
        charging the old product's expense account under its name. (Picking one derives the
        line through `compute_from_product`.)"""
        if self.product:
            return
        self.description = ""
        self.account = None


class LandedCostAllocation(Model):
    """Read-only breakdown: how much extra cost each cost line puts on each target
    product. Regenerated by ``action_compute`` and frozen once posted.
    """

    _verbose_name = "Landed Cost Allocation"
    _name_field = "product_variant"

    landed_cost = ManyToOne(
        "LandedCost",
        related_name="allocations",
        description="Landed Cost",
        required=True,
        on_delete="CASCADE",
    )
    cost_line = ManyToOne(
        "LandedCostLine",
        related_name="allocations",
        description="Cost Line",
        on_delete="CASCADE",
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="landed_cost_allocations",
        description="Product",
        on_delete="SET NULL",
    )
    transfer = ManyToOne(
        "Transfer",
        related_name="landed_cost_allocations",
        description="Receipt",
        on_delete="SET NULL",
    )
    location = ManyToOne(
        "Location",
        related_name="landed_cost_allocations",
        description="Location",
        on_delete="SET NULL",
    )
    quantity = Float(default=0.0, description="Quantity", precision="uom__rounding", suffix_field="uom")
    prev_value = Monetary(default=0.0, description="Original Value", currency_field="currency")
    additional_cost = Monetary(default=0.0, description="Additional Cost", currency_field="currency")
    booked_as_variance = Boolean(
        default=False,
        description="Booked as Variance",
        hint="The product is carried at its standard cost, so this share is booked as a "
        "price variance instead of being added to the goods.",
    )
    # Currency the allocated amounts are in — the parent landed cost's.
    currency = ManyToOne(
        "Currency",
        related_name="landed_cost_allocations_currency",
        description="Currency",
        related_field="landed_cost__currency",
        store=False,
        on_delete="SET NULL",
    )
    # Unit the quantities on this record are measured in — derived from the product so
    # an amount is never shown as a bare number in a unit the reader has to guess.
    uom = ManyToOne(
        "UoM",
        related_name="landed_cost_allocations",
        description="Unit of Measure",
        related_field="product_variant__uom",
        store=False,
        on_delete="SET NULL",
    )


class FkLandedCostTransfer(Model):
    landed_cost = ManyToOne("LandedCost", related_name="landed_cost_transfers", on_delete="CASCADE")
    transfer = ManyToOne("Transfer", related_name="transfer_landed_costs", on_delete="CASCADE")
