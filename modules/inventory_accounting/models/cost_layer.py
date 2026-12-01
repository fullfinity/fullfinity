# SPDX-License-Identifier: Apache-2.0
from datetime import datetime

from fullfinity.engine.base import *


class CostLayerInventoryAccounting(Model):
    """Perpetual-inventory GL posting, layered onto the cost ledger.

    ``CostLayer.create_layers_for_move`` is the single choke point through which
    every inventory value movement passes. We override it to post a balanced
    journal entry after the layers exist — driven by each layer's signed
    ``total_cost`` — so receipts, deliveries, scrap, adjustments and returns all
    post (and reverse) correctly with no special-casing. Value adjustments made outside
    a move (landed costs, vendor-bill variances) never pass through here; their owners
    post them through :meth:`post_inventory_entry`.

    All of this is inert unless the layer's company has ``perpetual_inventory``
    enabled, preserving the historical cost-ledger-only behavior by default.
    """

    __inherit__ = "CostLayer"

    async def create_layers_for_move(cls, transfer_move):
        layers = await super().create_layers_for_move(transfer_move)
        if layers:
            await cls._post_move_accounting(transfer_move, layers)
        elif transfer_move.move_type == "Dropship":
            await transfer_move.fetch_related("product_variant")
            # A quantity-only item has no cost of sales to book — its cost is carried elsewhere.
            if transfer_move.product_variant and await cls.carries_value(transfer_move.product_variant):
                await cls._post_dropship_accounting(transfer_move)
        return layers

    async def _is_perpetual(cls, company_id):
        if not company_id:
            return False
        return bool(await get_model("CompanyConfig").get_value("perpetual_inventory", company_id, default=False))

    async def posting_category(cls, category_id, company_id):
        """The product category as ``company_id`` reads it — the one way every inventory
        posting gets at a category's accounts.

        The accounts are company-scoped: one shared category holds a different account per
        company. A record resolves such a field for the company in force when it was LOADED,
        so a category reached through a variant or product loaded while another company was
        in force answered with that company's account — company B's stock valuation
        account turned up on company A's receipt. The category is therefore read afresh
        here, as the company whose stock moved, with its accounts loaded; every value read
        off what this returns is that company's. Returns None for a blank ``category_id``.
        """
        if not category_id:
            return None
        with elevate(), as_company(company_id):
            category = (
                await get_model("ProductCategory").filter(id=category_id).include_archived().first()
            )
            if category is not None:
                await category.fetch_related(
                    "stock_valuation_account", "grni_account",
                    "stock_adjustment_account", "expense_account",
                )
        return category

    async def _counterpart_account(cls, category, move_type, company_id, transfer_move=None):
        """The account facing the stock valuation account for a given move type.

        ``move_type`` is the move's VALUATION kind (`CostLayer.valuation_kind`): a vendor
        return arrives here as a ``Receipt`` (it unwinds one, against GR/IR) and a customer
        return as a ``Delivery`` (against the cost of sales it reverses).

        ``transfer_move`` is passed so an extension can route by the move's linkage —
        e.g. the sale_inventory_accounting bridge defers a sale-linked delivery's COGS
        to a Deferred COGS interim account instead of expensing it at shipment.

        ``category`` is read as ``company_id`` (`posting_category`).
        """
        Account = get_model("Account")
        if move_type == "Receipt":
            acct = category.grni_account
            if not acct:
                acct = await Account.resolve_role(
                    "grni", company_id=company_id, required=True
                )
            return acct
        if move_type == "Delivery":
            # COGS, recognized at shipment.
            acct = category.expense_account
            if not acct:
                acct = await Account.resolve_role(
                    "default_expense", company_id=company_id, required=True
                )
            return acct
        if move_type in ("Scrap", "Adjustment"):
            acct = category.stock_adjustment_account
            if not acct:
                acct = await Account.resolve_role(
                    "stock_adjustment", company_id=company_id, required=True
                )
            return acct
        return None

    async def _category_accounts(cls, variant, company_id):
        """(product, category, stock valuation account) for a moved variant, the category
        read as ``company_id`` (`posting_category`)."""
        await variant.fetch_related("product")
        product = variant.product
        category = await cls.posting_category(product.category_id if product else None, company_id)
        if not category:
            raise ConfigurationError(
                "Automated inventory valuation could not find a product category "
                "for a stock move. Assign a category before posting stock."
            )
        valuation = category.stock_valuation_account
        if not valuation:
            valuation = await get_model("Account").resolve_role(
                "stock_valuation", company_id=company_id, required=True
            )
        return product, category, valuation

    def _missing_accounts_error(cls, category):
        return ConfigurationError(
            t(
                "Product category '{category_name}' is missing the inventory "
                "valuation accounts required for automated inventory valuation. "
                "Configure them on the category or in Settings → Inventory.",
                category_name=category.name,
            )
        )

    async def _post_move_accounting(cls, transfer_move, layers):
        # Every layer of one move shares company + currency.
        first = layers[0]
        await first.fetch_related("company", "company__currency")
        company = first.company
        if not company or not await cls._is_perpetual(company.id):
            return

        await transfer_move.fetch_related("location_from", "location_to")
        if cls.valuation_kind(transfer_move) is None:
            # A relocation between our own locations is value-neutral — all but a layer it
            # wrote under another type (the true-up of stock issued before it existed), which
            # `_move_lines` books as the cost of sales it is.
            layers = [layer for layer in layers if layer.move_type != transfer_move.move_type]
            if not layers:
                return

        lines = await cls._move_lines(transfer_move, layers, company)
        if not lines:
            return

        # Dated when the goods moved — the move's effective date, which every layer of it
        # is valued at — not when someone recorded it.
        val_date = first.valuation_date
        entry_date = val_date.date() if isinstance(val_date, datetime) else val_date
        await cls.post_inventory_entry(
            company=company,
            journal=await cls._resolve_inventory_journal(company.id),
            date=entry_date,
            reference=transfer_move.origin or f"{transfer_move.move_type}/{transfer_move.id}",
            lines=lines,
        )

    async def _move_lines(cls, transfer_move, layers, company):
        """The journal lines that state ``layers`` of ``transfer_move`` — Dr/Cr the stock
        valuation account against each layer's counterpart. The one reading of a move's
        layers for the ledger: posting a move and correcting a re-costed one both use it.

        A layer the move wrote under its own type faces the move's valuation kind; one it
        wrote under another type corrects something else — the true-up of stock issued
        before it was received is a cost of sales, booked as one whatever move happened to
        settle it. A layer that moves value only between the company's own locations (a
        relocation, an average restated across locations) has no counterpart and posts
        nothing.
        """
        kind = cls.valuation_kind(transfer_move)
        move_type = transfer_move.move_type
        digits = await cls.money_digits(company)
        lines = []
        for layer in layers:
            value = round(layer.total_cost, digits)
            amount = abs(value)
            if amount == 0:
                continue
            faces = kind if layer.move_type == move_type else layer.move_type
            if faces in (None, "Internal"):
                continue

            await layer.fetch_related("product_variant")
            product, category, valuation = await cls._category_accounts(layer.product_variant, company.id)
            counterpart = await cls._counterpart_account(
                category, faces, company.id, transfer_move if layer.move_type == move_type else None
            )
            if not valuation or not counterpart:
                raise cls._missing_accounts_error(category)

            label = transfer_move.origin or f"{move_type}: {product.name}"
            # A value-only layer (a rounding cent, a true-up) has no quantity to read the
            # direction from; its value says it.
            incoming = layer.quantity > 0 if layer.quantity else value > 0
            # `source` says where each account was configured, for the refusal in
            # `_check_accounts_usable`; it is not written to the journal line.
            stock_line = {"account": valuation, "label": label,
                          "source": cls._valuation_source(product, category)}
            other_line = {"account": counterpart, "label": label,
                          "source": cls._counterpart_source(category)}
            if incoming:
                lines.append({**stock_line, "debit": amount, "credit": 0.0})
                lines.append({**other_line, "debit": 0.0, "credit": amount})
            else:
                lines.append({**other_line, "debit": amount, "credit": 0.0})
                lines.append({**stock_line, "debit": 0.0, "credit": amount})
        return lines

    async def _post_recost(cls, company, results):
        """Book what a back-dated movement changed about the moves after it.

        For each re-costed move: the lines its replacement layers state, less the lines its
        archived layers stated — netted per account, so the entry carries exactly the
        difference (more cost of sales, less stock; or the reverse). Dated on the move's own
        effective date: the correction belongs to the period the goods moved in, which is
        always open (a back date inside a locked period is refused, and every move it
        re-costs is dated after it). A move whose value did not change posts nothing.
        """
        await super()._post_recost(company, results)
        if not company or not await cls._is_perpetual(company.id):
            return
        journal = None
        digits = await cls.money_digits(company)
        for move, archived, fresh in results:
            await move.fetch_related("location_from", "location_to")
            signed = {}  # account id -> [account, debit − credit]
            for sign, layers in ((-1, archived), (1, fresh)):
                for line in await cls._move_lines(move, layers, company):
                    slot = signed.setdefault(line["account"].id, [line["account"], 0.0])
                    slot[1] = round(slot[1] + sign * (line["debit"] - line["credit"]), digits)
            label = t("Re-costed: {reference}", reference=move.origin or f"{move.move_type}/{move.id}")
            lines = [
                {
                    "account": account,
                    "debit": amount if amount > 0 else 0.0,
                    "credit": -amount if amount < 0 else 0.0,
                    "label": label,
                }
                for account, amount in signed.values()
                if abs(amount) >= 0.5 * 10 ** -digits
            ]
            if not lines:
                continue
            journal = journal or await cls._resolve_inventory_journal(company.id)
            await cls.post_inventory_entry(
                company=company,
                journal=journal,
                date=move.move_date.date(),
                reference=label,
                lines=lines,
                narration=t(
                    "Re-costed because a stock movement was dated before it: its goods are "
                    "now valued in the order they actually moved."
                ),
            )

    async def _post_resplit(cls, company, transfer_move, resplits):
        """Book a re-split of pooled value adjustments (`CostLayerRecost.
        _reapply_pooled_adjustment`): what a landed cost or bill difference now keeps in
        stock beyond what it kept before came out of cost of sales, and the reverse — on the
        accounts the adjustment used (the category's stock valuation and cost of sales),
        netted per account, dated on the back-dated movement that changed the history."""
        await super()._post_resplit(company, transfer_move, resplits)
        if not resplits or not company or not await cls._is_perpetual(company.id):
            return
        digits = await cls.money_digits(company)
        signed = {}
        for variant, delta in resplits:
            _product, category, valuation = await cls._category_accounts(variant, company.id)
            cost_of_sales = await cls._counterpart_account(category, "Delivery", company.id, None)
            if not valuation or not cost_of_sales:
                raise cls._missing_accounts_error(category)
            for account, amount in ((valuation, delta), (cost_of_sales, -delta)):
                slot = signed.setdefault(account.id, [account, 0.0])
                slot[1] = round(slot[1] + amount, digits)
        label = t("Re-costed: {reference}", reference=transfer_move.origin or f"{transfer_move.move_type}/{transfer_move.id}")
        lines = [
            {"account": account, "debit": amount if amount > 0 else 0.0,
             "credit": -amount if amount < 0 else 0.0, "label": label}
            for account, amount in signed.values() if abs(amount) >= 0.5 * 10 ** -digits
        ]
        if not lines:
            return
        await cls.post_inventory_entry(
            company=company,
            journal=await cls._resolve_inventory_journal(company.id),
            date=transfer_move.move_date.date(),
            reference=label,
            lines=lines,
            narration=t(
                "Landed costs re-split because a stock movement was dated before them: the "
                "share of the goods still on hand is measured against the history as it now stands."
            ),
        )

    async def _post_dropship_accounting(cls, transfer_move):
        """A dropship is bought and sold without passing through stock, so no layer is ever
        written — but the vendor's bill for it still lands on GR/IR (it is a stocked
        product), and the sale still has a cost. Book that cost when the goods reach the
        customer: Dr cost of sales / Cr GR/IR at what the move was bought for, which the
        bill then clears exactly as it clears a receipt.
        """
        await transfer_move.fetch_related(
            "product_variant", "transfer", "location_from", "location_to", "company"
        )
        variant = transfer_move.product_variant
        if not variant:
            return
        company = await cls.resolve_move_company(
            transfer_move.transfer, transfer_move.location_from, transfer_move.location_to
        ) or transfer_move.company
        if not company or not await cls._is_perpetual(company.id):
            return
        amount = round(transfer_move.quantity * transfer_move.unit_cost, await cls.money_digits(company))
        if amount <= 0:
            return
        with elevate():
            product, category, _valuation = await cls._category_accounts(variant, company.id)
            if not product.track_inventory:
                return
            cost_of_sales = await cls._counterpart_account(category, "Delivery", company.id, None)
            grni = await cls._counterpart_account(category, "Receipt", company.id, None)
            if not cost_of_sales or not grni:
                raise cls._missing_accounts_error(category)
            label = transfer_move.origin or f"Dropship: {product.name}"
            move_date = transfer_move.move_date
            await cls.post_inventory_entry(
                company=company,
                journal=await cls._resolve_inventory_journal(company.id),
                date=move_date.date() if move_date else None,
                reference=transfer_move.origin or f"Dropship/{transfer_move.id}",
                lines=[
                    {"account": cost_of_sales, "debit": amount, "credit": 0.0, "label": label},
                    {"account": grni, "debit": 0.0, "credit": amount, "label": label},
                ],
            )

    async def _post_production_run(cls, company, consumed, made, variance, reference=None, when=None):
        """Book a settled production run (`CostLayer.settle_production_run`).

        Moving inputs into production and the output back out are relocations between the
        company's own locations, so neither posts: the inputs' value stays on the stock
        valuation account(s) it was received on. Settling the run is where that changes —
        one entry states the whole run:

        - each input's value OUT of its category's stock valuation account (credit);
        - each output's value INTO its own category's stock valuation account (debit);
        - the production variance — what the run cost beyond the standard of what it made —
          on the `production_variance` account: a debit when the run cost more, a credit
          when it cost less.

        Netted per account, so a run whose inputs and outputs share one valuation account
        and that carries no variance (an actual-cost run) posts nothing at all, as before;
        a standard-cost run posts exactly Dr/Cr Production Variance against the stock
        account. Either way each stock valuation account ends equal to the layers valued
        on it.
        """
        if not company or not await cls._is_perpetual(company.id):
            return None
        digits = await cls.money_digits(company)
        variance = round(variance or 0.0, digits)
        signed = {}  # account id -> [account, debit − credit]
        # Where each account came from, so a posting that cannot use it names what to fix.
        sources = {}

        def add(account, amount, source):
            entry = signed.setdefault(account.id, [account, 0.0])
            entry[1] = round(entry[1] + amount, digits)
            sources.setdefault(account.id, source)

        with elevate():
            for sign, pairs in ((-1, consumed), (1, made)):
                for variant, value in pairs:
                    value = round(value or 0.0, digits)
                    if not value:
                        continue
                    product, category, valuation = await cls._category_accounts(variant, company.id)
                    if not valuation:
                        raise cls._missing_accounts_error(category)
                    add(valuation, sign * value, cls._valuation_source(product, category))
            if variance:
                add(
                    await get_model("Account").resolve_role(
                        "production_variance", company_id=company.id, required=True
                    ),
                    variance,
                    t("the Production Variance key account"),
                )

        label = reference or "Production"
        lines = []
        for account, amount in signed.values():
            if abs(amount) < 0.5 * 10 ** -digits:
                continue
            lines.append({
                "account": account,
                "debit": amount if amount > 0 else 0.0,
                "credit": -amount if amount < 0 else 0.0,
                "label": label,
            })
        if not lines:
            return None
        entry_date = when.date() if isinstance(when, datetime) else when
        return await cls.post_inventory_entry(
            company=company,
            journal=await cls._resolve_inventory_journal(company.id),
            date=entry_date,
            reference=reference or "Production",
            lines=lines,
            narration="Production variance" if variance else "Production run",
            sources=sources,
        )

    def _counterpart_source(cls, category):
        """Where the account facing stock valuation is set, as the user finds it."""
        return t(
            "product category '{category}' (or the Key Accounts it falls back to)",
            category=category.name if category is not None else "",
        )

    def _valuation_source(cls, product, category):
        """Where a product's stock valuation account is set, as the user finds it."""
        if category is not None and category.stock_valuation_account:
            return t(
                "the Stock Valuation Account of product category '{category}' (for {product})",
                category=category.name,
                product=product.name if product else category.name,
            )
        return t("the Stock Valuation key account")

    async def _check_accounts_usable(cls, company, lines, sources):
        """Refuse an account restricted to other companies, saying where it was configured.

        Read with SQL on purpose: an account restricted to ANOTHER company is exactly the one
        this company's reads cannot see, so the ORM would report it as unrestricted. The
        predicate is written out in full — the account ids, nothing else."""
        account_ids = sorted({
            line["account"] if isinstance(line["account"], int) else line["account"].id
            for line in lines
            if line.get("account")
        })
        if not account_ids:
            return
        await get_model("FkAccountCompany").flush("FkAccountCompany")
        rows = await env_ctx.get().conn.fetch(
            "SELECT account_id, array_agg(company_id) AS companies FROM fkaccountcompany "
            "WHERE account_id = ANY($1::int[]) GROUP BY account_id",
            account_ids,
        )
        for line in lines:
            if line.get("source") and line.get("account"):
                account_id = line["account"] if isinstance(line["account"], int) else line["account"].id
                sources.setdefault(account_id, line["source"])
        restricted = [r["account_id"] for r in rows if company.id not in set(r["companies"] or [])]
        if not restricted:
            return
        # The name is read the same way, for the same reason: this company cannot read it.
        account = await env_ctx.get().conn.fetchrow(
            "SELECT id, code, name FROM account WHERE id = $1", restricted[0]
        )
        raise UserError(
            t(
                "Account {account} is not available to {company}, but {source} posts "
                "{company}'s stock valuation to it. Set an account of {company}'s there.",
                account=" ".join(str(part) for part in (account["code"], account["name"]) if part),
                company=company.name,
                source=sources.get(account["id"]) or t("an inventory valuation setting"),
            )
        )

    async def _resolve_inventory_journal(cls, company_id):
        # Resolve without forcing setup: the configured override → the company's first
        # Miscellaneous journal → any. Only raise if the DB has no Miscellaneous journal
        # at all (accounting isn't set up), not merely because this setting is blank.
        journal = await get_model("Journal").resolve_default(
            company_id, "Miscellaneous", config_key="inventory_journal"
        )
        if not journal:
            raise ConfigurationError(
                "Automated inventory valuation is enabled but no Miscellaneous journal "
                "exists to post to. Add one in Accounting, or turn off Automated Inventory "
                "Valuation in Settings → Inventory."
            )
        return journal

    async def post_inventory_entry(
        cls, company, journal, date, reference, lines, currency=None, narration=None, sources=None,
        entry_values=None,
    ):
        """Build, validate and post a balanced inventory journal entry.

        ``lines`` is a list of dicts ``{account, debit, credit, label}`` with
        amounts already expressed in the company's base currency. Reused by
        ``landed_cost`` for its capitalization entry. Runs elevated because stock
        moves happen under many user roles.

        ``sources`` — optional ``{account id: where it was configured}``. An account the
        company cannot use is refused HERE, before the entry is built, naming the account,
        the company and that source: the write-time cross-company check would otherwise
        refuse the journal line with a message about journal entry lines, which says
        nothing about the stock operation the user ran or the setting that is wrong.

        ``entry_values`` — optional extra fields for the entry itself, written when it is
        created (before it posts and freezes): how a caller links the entry back to the
        record it was booked for.
        """
        await cls._check_accounts_usable(company, lines, sources or {})
        await company.fetch_related("currency")
        entry_currency = currency or company.currency
        digits = await cls.money_digits(company)

        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")

        with elevate():
            entry = await JournalEntry.create(
                date=date,
                journal=journal,
                state="Draft",
                reference=reference,
                currency=entry_currency,
                narration=narration,
                **(entry_values or {}),
            )
            je_lines = []
            for line in lines:
                account = line["account"]
                je_lines.append(
                    {
                        "entry": entry.id,
                        "account": account.id if hasattr(account, "id") else account,
                        "debit": round(line.get("debit", 0.0) or 0.0, digits),
                        "credit": round(line.get("credit", 0.0) or 0.0, digits),
                        "label": line.get("label") or reference or "Inventory valuation",
                    }
                )
            await JournalEntryLine.create(je_lines)
            await entry.post()

        return entry

    async def post_revaluation_entry(cls, company, date, reference, narration, entries):
        """Post the GL side of an inventory revaluation — a value change with no stock move.

        Used when a product category's costing method changes and when a Standard-costed
        product's standard cost changes (`CostLayer.restate_standard`): the cost pool is
        re-based in the subledger and the difference booked here, against the same stock valuation
        account every receipt and delivery uses, facing the category's inventory adjustment
        account (a revaluation is a gain or loss, not a purchase and not a sale).

        Inert unless the company runs perpetual inventory, exactly like the move postings —
        a cost-ledger-only company re-bases its pools and posts nothing.
        """
        if not company or not await cls._is_perpetual(company.id):
            return None

        Account = get_model("Account")
        journal = await cls._resolve_inventory_journal(company.id)
        digits = await cls.money_digits(company)

        lines = []
        for entry in entries:
            amount = round(entry.get("amount") or 0.0, digits)
            if amount == 0:
                continue
            product = entry.get("product")
            if not product:
                continue
            category = await cls.posting_category(product.category_id, company.id)
            if not category:
                raise ConfigurationError(
                    "Automated inventory valuation could not find a product category "
                    "for a revalued product. Assign a category before revaluing stock."
                )
            valuation = category.stock_valuation_account or await Account.resolve_role(
                "stock_valuation", company_id=company.id, required=True
            )
            adjustment = category.stock_adjustment_account or await Account.resolve_role(
                "stock_adjustment", company_id=company.id, required=True
            )
            if not valuation or not adjustment:
                raise ConfigurationError(
                    t(
                        "Product category '{category_name}' is missing the inventory "
                        "valuation accounts required to revalue its stock. Configure them "
                        "on the category or in Settings → Inventory.",
                        category_name=category.name,
                    )
                )

            label = f"{reference}: {product.name}"
            magnitude = abs(amount)
            if amount > 0:
                # Stock is worth more than it was carried at.
                lines.append({"account": valuation, "debit": magnitude, "credit": 0.0, "label": label})
                lines.append({"account": adjustment, "debit": 0.0, "credit": magnitude, "label": label})
            else:
                lines.append({"account": adjustment, "debit": magnitude, "credit": 0.0, "label": label})
                lines.append({"account": valuation, "debit": 0.0, "credit": magnitude, "label": label})

        if not lines:
            return None

        return await cls.post_inventory_entry(
            company=company,
            journal=journal,
            date=date,
            reference=reference,
            lines=lines,
            narration=narration,
        )
