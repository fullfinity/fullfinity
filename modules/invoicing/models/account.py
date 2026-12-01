# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

# The canonical account-type vocabulary. Shared with the account-role catalog
# (AccountRole.account_type / fallback_type) so the two never drift.
ACCOUNT_TYPES = [
    # Asset Accounts
    "Bank and Cash",
    "Receivable",
    "Current Assets",
    "Non-Current Assets",
    "Prepayments",
    "Fixed Assets",
    # Liability Accounts
    "Payable",
    "Current Liability",
    "Credit Card",
    "Non-Current Liability",
    # Equity Accounts
    "Equity",
    "Current Year Earnings",
    # Income Accounts
    "Income",
    "Other Income",
    # Expense Accounts
    "Expense",
    "Cost of Revenue",
    "Depreciation",
    "Finance Cost",
]


class Account(Model):
    _verbose_name = "Account"
    _track = True
    code = Char(
        max_length=20,
        description="Account Code",
        required=True,
    )
    name = Char(
        max_length=255,
        description="Account Name",
        required=True,
    )
    type = Selection(
        choices=ACCOUNT_TYPES,
        description="Account Type",
        required=True,
    )
    reconcile = Boolean(
        description="Allow Reconciliation?",
        default=False,
    )
    companies = ManyToMany(
        "Company",
        related_name="accounts",
        through="FkAccountCompany",
        description="Companies",
    )

    # The posted balance of the company being acted for (`env.company_id`), in its currency.
    # A shared account is used by companies keeping books in different currencies, so a
    # balance across several of them would add euros to dollars.
    balance = Monetary(
        description="Balance",
        calculate="get_balance",
        store=False,
        currency_field="company_currency",
    )
    company_currency = ManyToOne(
        "Currency",
        related_name="accounts_company_currency",
        description="Company Currency",
        calculate="compute_company_currency",
        store=False,
        on_delete="SET NULL",
    )

    # Effective code/name for the company being acted for (`env.company_id`). The stored
    # code/name are the template (first localization to define the account); the per-company
    # overlay on FkAccountCompany wins when present, so a single shared account shows its
    # national number and localized label to each company. store=False → resolved per
    # request. FkAccountCompany is a real per-company row (an FK), so it is keyed on
    # `env.company_id`, NOT on the switcher's arbitrarily-ordered selection.
    display_code = Char(
        description="Code",
        calculate="_compute_display",
        store=False,
    )
    display_name = Char(
        description="Name",
        calculate="_compute_display",
        store=False,
    )

    @Model.calculate("code", "name", "account_companies")
    async def _compute_display(self):
        env = env_ctx.get()
        # The company being acted for — NOT active_company_ids[0]. FkAccountCompany is a
        # real per-company row (an FK), not company_scoped storage, so keying it on the
        # switcher's arbitrarily-ordered checkbox selection showed one company's chart
        # code/name while working in another's.
        cid = env.company_id
        overlays = {}
        if cid and self:
            rows = await get_model("FkAccountCompany").filter(
                account__id__in=[r.id for r in self], company__id=cid
            ).all()
            overlays = {row.account_id: row for row in rows}
        for record in self:
            overlay = overlays.get(record.id)
            record.display_code = (overlay.code if overlay and overlay.code else record.code)
            record.display_name = (overlay.name if overlay and overlay.name else record.name)

    async def resolve_role(cls, role, company_id=None, fallback_type=None, required=True):
        """Resolve the Account that plays a named `role` for a company — the primitive
        behind "GL accounts just work". A feature calls ``resolve_role("bank_charges")``
        instead of shipping a blank-required account setting; it names only the role it
        needs, never a code/name/type.

        Resolution chain:
          1. the company's **AccountRoleMapping** for this role — the authoritative,
             per-company binding to a real account. It is set by seed materialization,
             by localization adoption, and (crucially) by the onboarding "Map Key
             Accounts" step, so it survives a customer tearing down our chart and
             importing their own — they re-point the mapping once, here, not across 30
             scattered config fields;
          2. else the first account of the role's **fallback type** in this company's own
             chart (or a global account) — a sensible default of the right kind so an
             unmapped role still posts somewhere valid instead of erroring;
          3. else a clear, actionable error routing the user to Setup → Key Accounts.
             We deliberately do NOT invent an account from Python-side defaults (that
             would smear chart data into code and pollute a chart the customer later
             imports).

        `role` is an AccountRole catalog slug (its `identifier`). Pass `fallback_type`
        only to override the catalog's fallback for a one-off call. Set `required=False`
        for "nice to have" contexts (form defaults) — it returns None instead of raising
        when nothing resolves, so opening a form never toasts an error.

        Resolved on the system's authority. Which account a posting goes to is the chart's
        answer, not the reader's: the role catalog and mappings are accounting setup, and
        the people whose actions post — a subscriptions manager applying a plan change, a
        payroll user, a storekeeper valuing stock — hold no read on them. The caller gets
        back one account, the one its posting was always going to use.
        """
        with elevate():
            return await cls._resolve_role_record(role, company_id, fallback_type, required)

    async def product_line_accounts(cls, requests: list) -> list:
        """The account each product line posts to — THE answer, for a page of lines at once.

        Each request is ``(product, side, company_id)`` or None: `product` a Product
        (template) record, `side` "Sale" or "Purchase". The answer is the product
        category's income (sale) or expense (purchase) account, else the company's
        `default_income` / `default_expense` role (`resolve_role`, not required — posting
        surfaces a genuinely unconfigured chart). Aligned with `requests`; None where a
        request is None or nothing resolves.

        Invoice lines, recurring-entry lines and subscription/plan lines all ask this, so a
        product books to the same account whichever of them raised it. The category
        accounts are company-scoped settings, so each is read for the LINE's company
        (`as_company`), not whichever company the reader is acting for — one read per
        company on the page, and one role resolution per (role, company).
        """
        ProductCategory = get_model("ProductCategory")
        by_company = {}
        for request in requests:
            if request is None:
                continue
            product, _side, company_id = request
            if product is not None and product.category_id:
                by_company.setdefault(company_id, set()).add(product.category_id)

        categories = {}
        for company_id, category_ids in by_company.items():
            with as_company(company_id):
                rows = await ProductCategory.filter(id__in=sorted(category_ids)).all()
                await rows.fetch_related("income_account", "expense_account")
            for category in rows:
                categories[(company_id, category.id)] = category

        roles = {}
        answers = []
        for request in requests:
            if request is None:
                answers.append(None)
                continue
            product, side, company_id = request
            category = (
                categories.get((company_id, product.category_id))
                if product is not None and product.category_id
                else None
            )
            account = None
            if category is not None:
                account = category.expense_account if side == "Purchase" else category.income_account
            if account is None and company_id:
                role = "default_expense" if side == "Purchase" else "default_income"
                if (role, company_id) not in roles:
                    roles[(role, company_id)] = await cls.resolve_role(
                        role, company_id=company_id, required=False
                    )
                account = roles[(role, company_id)]
            answers.append(account)
        return answers

    async def _resolve_role_record(cls, role, company_id, fallback_type, required):
        env = env_ctx.get()
        if company_id is None:
            # The company being acted for — NOT active_company_ids[0]. This resolves the
            # account a document POSTS to; keying it on the switcher's arbitrarily-ordered
            # selection resolved another company's account (or none, falling through to the
            # type fallback) whenever more than one company was ticked.
            company_id = env.company_id

        catalog = await get_model("AccountRole").filter(identifier=role).first()

        # 1. Explicit per-company binding — the authoritative source.
        #
        # Read it under `as_company(company_id)`: callers routinely resolve for a company
        # the reader has NOT ticked in the company switcher (a payslip's own company, a
        # consolidation subsidiary, a cron over every company). The mapping table is
        # company-scoped, so without narrowing the selection this read returned NOTHING for
        # those companies and resolution fell through to the type fallback below — silently
        # posting to a different account rather than erroring.
        if company_id and catalog:
            with as_company(company_id):
                mapping = (
                    await get_model("AccountRoleMapping")
                    .filter(company__id=company_id, role__id=catalog.id)
                    .prefetch_related("account")
                    .first()
                )
            if mapping and mapping.account:
                return mapping.account

        # 2. Type fallback. Mirror the account company-isolation rule: a company sees its
        #    own scoped accounts plus any global (unscoped) account.
        ftype = fallback_type or (catalog.fallback_type or catalog.account_type if catalog else None)
        if ftype:
            scope = Q(type=ftype)
            if company_id:
                scope &= cls.company_visibility_q(company_id)
            account = await cls.filter(scope).order_by("code ASC").first()
            if account:
                return account

        # 3. Genuine config hole — point the user at the one screen that fixes it.
        if not required:
            return None
        label = catalog.name if catalog else role
        raise UserError(t(
            "No account is configured for “{label}”. Open Setup → Key Accounts to map "
            "it to an account in your chart of accounts.",
            label=label,
        ))

    async def adopt_base_chart(cls, company_id):
        """Adopt the shipped base chart for one company — every company owns a chart.

        The base chart (`invoicing/data/accounts.yaml`) ships as SHARED records: no
        `companies` link, so the record rules' `companies__isnull=True` branch makes it
        visible to everyone. That works only until some company adopts a fiscal
        localization — because every localization pack reuses the SAME account records
        (deduped by `identifier`, with the national code/name in the per-company
        overlay). So the first company to adopt claimed the shared rows, and what the
        other companies lost was not "another country's chart", it was THE BASE CHART:
        empty account pickers, and `resolve_role`'s type fallback finding nothing.

        Adopting the base chart per company closes that: `companies` is never empty for
        a chart account, so no company's chart can be claimed out from under it by
        another company's adoption. The `isnull=True` branch then means what it says —
        a genuinely global account (one a user created without scoping it).

        No code/name overlay is written: the base chart's own `code`/`name` ARE this
        company's numbering until it adopts a localization, and `_compute_display` falls
        back to them when the overlay is blank. A later `apply_localization_chart` upserts
        the national code/name onto the same row.

        Idempotent — an existing link (from a localization adoption or an explicit
        restriction) is left exactly as it is. Runs on company creation, on invoicing
        install for every existing company, and once per DB via the change ledger.
        """
        import os

        import yaml as _yaml

        if not company_id:
            return
        module = await get_model("Module").filter(identifier="invoicing").first()
        if not module or not module.path:
            return
        chart_path = os.path.join(module.path, "data", "accounts.yaml")
        if not os.path.exists(chart_path):
            return
        with open(chart_path) as f:
            entries = _yaml.safe_load(f) or []

        Fk = get_model("FkAccountCompany")
        # `as_company` for the same reason as `resolve_role` and the overlay upsert below:
        # the "already linked?" probe is company-filtered while the elevated create is not,
        # and this runs for a company the caller routinely has NOT selected (company
        # creation runs under the creator's selection; the install loop spans every company).
        # Unscoped, the probe misses the existing row and inserts a duplicate.
        identifiers = [
            entry["identifier"] for entry in entries
            if isinstance(entry, dict) and entry.get("data_type") == "Account" and entry.get("identifier")
        ]
        with as_company(company_id):
            accounts = await cls.filter(identifier__in=identifiers).all() if identifiers else []
            await cls._keep_unheld_accounts_shared(Fk, [account.id for account in accounts])
            for account in accounts:
                if await Fk.filter(account__id=account.id, company__id=company_id).first():
                    continue
                with elevate():
                    await Fk.create(account=account.id, company=company_id)

    async def _keep_unheld_accounts_shared(cls, Fk, account_ids):
        """Link every company to each of `account_ids` that no company holds yet, before a
        chart adoption links one company to it.

        An account no company holds is SHARED — every company reads it, and a company's Key
        Accounts may already point at it. That is what a chart account is between an update
        that seeds it (a role's new account added to the base chart, an account a module's
        `data/` ships) and the next adoption. Linking just the adopting company would make
        it that company's alone: every other company would lose it, while its own Key
        Accounts still named it, and its next posting would be refused as another
        company's account. Production Variance went that way: seeded by an update, then
        taken by the first company to adopt a localization after it, so the other
        company's unbuilds could not post.

        `companies__isnull` reads every company's links, as the isolation rule does, so an
        account held by a company outside the current one is not mistaken for unheld."""
        if not account_ids:
            return
        unheld = await cls.filter(
            Q(id__in=list(account_ids)) & Q(companies__isnull=True)
        ).include_archived().all()
        if not unheld:
            return
        with elevate():
            company_ids = await get_model("Company").filter().include_archived().values_list("id", flat=True).all()
            for other_id in company_ids:
                with as_company(other_id):
                    await Fk.create([{"account": account.id, "company": other_id} for account in unheld])

    async def apply_localization_chart(cls, module, company_id):
        """Adopt a fiscal localization's chart for one company.

        The chart's accounts are SHARED records (deduped by `identifier` across every
        country's chart). This scopes them to `company_id` and records that country's
        national code + localized name as the per-company overlay on FkAccountCompany —
        so the same shared account shows the right number/label to each company. Runs on
        every adoption (first install AND a later company picking an already-installed
        localization), which is why it reads the chart file directly rather than relying
        on module-install seeding.

        Which file: the AccountChart the company keeps under this localization (a pack
        with several numberings — Germany's SKR 03 and SKR 04 — declares them as
        AccountCharts), else the pack's single `data/chart_of_accounts.yaml`. An account
        the chart lists that no module seeded is created here, already linked to the
        company: a full national chart runs to a thousand accounts, and seeding them on
        install would show them, unlinked, to every company in the database.

        Choosing another chart of the same pack re-runs this: the shared accounts are
        renumbered, and the accounts only the previous chart had are retired from the
        company (`_retire_unlisted_chart_accounts`).
        """
        import os
        import yaml as _yaml

        if not module or not module.path or not company_id:
            return
        chart = await get_model("AccountChart").for_company(module, company_id)
        if chart is not None:
            entries = await chart.entries()
        else:
            chart_path = os.path.join(module.path, "data", "chart_of_accounts.yaml")
            if not os.path.exists(chart_path):
                return
            with open(chart_path) as f:
                entries = _yaml.safe_load(f) or []

        Fk = get_model("FkAccountCompany")
        # Scoped to the company being set up, for the same reason as `resolve_role` above:
        # the overlay probe below is a company-filtered read guarding an unfiltered INSERT.
        # Callers pass a company that is routinely not the reader's selected one — the
        # settings form saves against `env.company_id` (which differs from the selection
        # when the user's default company isn't ticked), and the localization backfill
        # loops every company. Unscoped, the probe missed the existing overlay and wrote a
        # SECOND row per (account, company); `_compute_display` then picks between them
        # with an arbitrary `.first()`, so the account's code and name render
        # nondeterministically.
        with as_company(company_id):
            await cls._apply_localization_overlays(Fk, entries, company_id)
            if chart is not None:
                await cls._retire_unlisted_chart_accounts(Fk, chart, entries, company_id)

        # Now that the localization's accounts are scoped to this company, bind the
        # account roles that resolve to them (idempotent — never overwrites a mapping the
        # customer already set).
        await get_model("AccountRole").materialize_mappings(company_id)

    async def _apply_localization_overlays(cls, Fk, entries, company_id):
        """Upsert one FkAccountCompany overlay per chart account for `company_id`, creating
        the accounts the chart lists that do not exist yet. Batched: a national chart is a
        thousand accounts, so it is three reads and two bulk inserts, not one round trip
        per account."""
        rows = [
            entry for entry in entries
            if isinstance(entry, dict) and entry.get("data_type") == "Account" and entry.get("identifier")
        ]
        if not rows:
            return
        identifiers = [entry["identifier"] for entry in rows]
        accounts = {
            account.identifier: account
            for account in await cls.filter(identifier__in=identifiers).include_archived().all()
        }
        # An account the chart defines (it carries a type) and nobody has created yet. Its
        # template code/name are this chart's; every adopting company reads its own overlay.
        missing = [
            entry for entry in rows
            if entry["identifier"] not in accounts and entry.get("type") and entry.get("code") and entry.get("name")
        ]
        # A shared account the chart lists stays every company's (`_keep_unheld_accounts_shared`).
        await cls._keep_unheld_accounts_shared(Fk, [account.id for account in accounts.values()])
        if missing:
            created = await cls.create([
                {
                    "identifier": entry["identifier"],
                    "code": str(entry["code"]),
                    "name": entry["name"],
                    "type": entry["type"],
                    "reconcile": bool(entry.get("reconcile")),
                }
                for entry in missing
            ])
            for account in created:
                accounts[account.identifier] = account

        account_ids = [account.id for account in accounts.values()]
        existing = {
            row.account_id: row
            for row in await Fk.filter(account__id__in=account_ids, company__id=company_id).all()
        }
        new_rows = []
        for entry in rows:
            account = accounts.get(entry["identifier"])
            if account is None:
                continue
            vals = {"code": str(entry.get("code")) if entry.get("code") is not None else None, "name": entry.get("name")}
            row = existing.get(account.id)
            if row is None:
                new_rows.append({"account": account.id, "company": company_id, **vals})
            elif row.code != vals["code"] or row.name != vals["name"]:
                await row.update(**vals)
        if new_rows:
            await Fk.create(new_rows)

    async def _retire_unlisted_chart_accounts(cls, Fk, chart, entries, company_id):
        """Take the accounts that only ANOTHER chart of the same localization lists away from
        `company_id` — what is left of the chart it kept before switching.

        Only an account nothing was ever posted to goes: one with journal items stays, with
        the number it had, because the books that hold those items still have to add up.
        An account another company still uses loses only this company's link; one no
        company uses any more is deleted (an account with no links at all would otherwise
        become visible to every company)."""
        listed = {entry["identifier"] for entry in entries}
        others = set()
        for other in await get_model("AccountChart").filter(localization=chart.localization_id).all():
            if other.id != chart.id:
                others |= {entry["identifier"] for entry in await other.entries()}
        stale = sorted(others - listed)
        if not stale:
            return
        accounts = await cls.filter(identifier__in=stale).include_archived().all()
        links = await Fk.filter(account__id__in=[a.id for a in accounts], company__id=company_id).all()
        linked = {row.account_id: row for row in links}
        if not linked:
            return
        used = {
            row["account__id"]
            for row in await get_model("JournalEntryLine")
            .filter(account__id__in=list(linked))
            .order_by()
            .annotate(n=Count("id"))
            .group_by("account__id")
            .all()
        }
        unlink = [row for account_id, row in linked.items() if account_id not in used]
        if not unlink:
            return
        await Fk.delete(unlink)
        # `companies__isnull` reads every company's links, as the isolation rule does: an
        # account no company holds any more would be offered to all of them.
        orphans = await cls.filter(
            Q(id__in=[row.account_id for row in unlink]) & Q(companies__isnull=True)
        ).include_archived().all()
        if orphans:
            await cls.delete(orphans)

    @Model.calculate()
    async def compute_company_currency(self):
        # The acting company's currency — the one `balance` is in. Not
        # `assign_company_currency`: an account's `companies` say who may USE it, not whose
        # books the balance is read from.
        currency = await get_user_company_currency(None)
        for record in self:
            record.company_currency = currency

    @Model.calculate("journal_entry_lines")
    async def get_balance(self) -> float:
        """Posted balance per account — ONE grouped query for the whole page.

        This used to fetch every posted journal entry line of the account and add them up
        in Python. `balance` is non-stored and sits on the Chart of Accounts list, so a
        page of N accounts pulled the ledger N times over. Only the totals are wanted, so
        the database computes them: one row per account, no line rows crossing the wire.

        Not an `aggregate=Sum(...)`: the filter tests the ENTRY's state and the acting
        companies, and an aggregate's filter may only touch the summed row's own columns
        (a FILTER clause has nowhere to put a join).
        """
        records = [record for record in self]
        for record in records:
            record.balance = 0.0
        ids = [record.id for record in records if record.id]
        if not ids:
            return

        # One company's books, so one currency: the company being acted for. (Summing every
        # SELECTED company added amounts kept in different currencies as plain numbers.) With
        # none — background work that selected several — the selection, as before.
        env = env_ctx.get()
        base_filter = Q(account__in=ids) & Q(entry__state="Posted")
        if env.company_id:
            base_filter = base_filter & Q(company=env.company_id)
        elif env.active_company_ids:
            base_filter = base_filter & Q(company__in=env.active_company_ids)

        rows = (
            await get_model("JournalEntryLine")
            .filter(base_filter)
            .order_by()
            .annotate(debit_total=Sum("debit"), credit_total=Sum("credit"))
            .group_by("account__id")
            .all()
        )
        totals = {
            row["account__id"]: (row.get("debit_total") or 0) - (row.get("credit_total") or 0)
            for row in rows
        }
        for record in records:
            record.balance = totals.get(record.id, 0.0)


class FkAccountCompany(Model):
    account = ManyToOne("Account", related_name="account_companies", on_delete="CASCADE")
    company = ManyToOne("Company", related_name="company_accounts", on_delete="CASCADE")
    # Per-company overlay for the shared account. The same role account (e.g. the
    # receivable account, keyed by its stable `identifier`) is shared across companies,
    # but each company's national chart numbers it differently and labels it in its own
    # language — so the effective code/name live here, per company, not on the shared
    # Account. Empty overlay → fall back to Account.code / Account.name. Populated when a
    # company adopts a fiscal localization.
    code = Char(max_length=20, description="Account Code")
    name = Char(max_length=255, description="Account Name")

    # A company's number and name for an account are master data of its books: a booking
    # reads as "4400 Erlöse" in that company's ledger, its exports and its audit files, so
    # renumbering or renaming it changes what every booking on it says. Bookkeeping law (the
    # German GoBD among others) asks that such a change leave a trail, and it is good
    # practice anywhere — so in every country, each change is logged on the ACCOUNT's
    # history (the overlay row has none a reader opens), naming the company it applies to.
    # It is a `Tracking` entry, so it can be neither edited nor deleted (`Message`).
    # Creating an overlay is not logged: that is the company adopting its chart, a thousand
    # accounts at once, and the row itself records who created it and when.
    async def update(cls, records, **vals):
        changed = [name for name in ("code", "name") if name in vals]
        before = {record.id: {"code": record.code, "name": record.name} for record in records} if changed else {}
        result = await super().update(records, **vals)
        for record in records:
            if record.id in before:
                old = before[record.id]
                await record._log_overlay_change(
                    {name: old[name] for name in changed}, {name: vals[name] for name in changed}
                )
        return result

    async def delete(cls, records):
        """Removing a company's own number takes the account back to the shared one — a
        renumbering like any other, so it is logged the same way."""
        for record in records:
            await record._log_overlay_change({"code": record.code, "name": record.name}, {"code": None, "name": None})
        return await super().delete(records)

    async def _log_overlay_change(self, old, new):
        if not self.account_id or all((old[name] or None) == (new[name] or None) for name in new):
            return
        await self.fetch_related("company")
        await get_model("Message").log_field_change(
            "Account", self.account_id, new, old, company=self.company,
        )
