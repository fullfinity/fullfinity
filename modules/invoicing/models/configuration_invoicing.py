# SPDX-License-Identifier: Apache-2.0
from datetime import date

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.modules.core.models._client_actions import app_reload
from ._fiscal import MONTHS, QUARTER_STARTS, RETURN_PERIODS, fiscal_year_bounds, recent_return_periods


class ConfigurationInvoicing(Model):
    """
    Extends Configuration with invoicing-related settings.
    These defaults are used when setting up product categories and other
    invoicing-related records.
    """

    __inherit__ = "Configuration"

    async def _resolve_account_role(self, role):
        """Resolve an account setting left blank — the shared resolver behind every account
        override on this tab.

        `required=False` is deliberate: a resolver runs on ordinary reads, including simply
        opening the settings form, so it must never raise. A consumer for which a missing
        account IS fatal raises its own error (pointing at Setup → Key Accounts) when this
        comes back empty — the decision belongs to the posting, not to the lookup.
        """
        return await get_model("Account").resolve_role(
            role, company_id=env_ctx.get().company_id, required=False
        )

    async def _resolve_journal_default(self, journal_type):
        """Resolve a journal setting left blank — the company's first journal of that type.

        Deliberately WITHOUT `resolve_default`'s `config_key`: a resolver only runs once
        `get_config` has established that nothing is stored for this setting, so re-reading
        it would be a wasted round trip through storage already known to be empty.
        """
        return await get_model("Journal").resolve_default(
            env_ctx.get().company_id, journal_type
        )

    # Feature toggle: when on, quotations, sales orders and customer invoices expose
    # separate Invoice/Delivery address fields (auto-defaulted from the customer's own
    # address contacts). Stored globally in Params so view `visible_setting`
    # Q-expressions can read it. Off by default — most businesses bill and ship
    # to a single address. The field is defined here (invoicing) because invoices use
    # it and invoicing has no dependency on sales; it is surfaced on the Sales
    # settings tab (see sales/views/configuration_inherit.yaml) and so is left
    # ungated at the field level — its enclosing tab governs who may edit it.
    separate_document_addresses = Boolean(
        default=False,
        description="Separate Invoice & Delivery Addresses",
        hint="Show separate billing and shipping address fields on quotations, sales orders and invoices",
    )

    # The company's fiscal year end. Every report default, period comparison and the balance
    # sheet's current-year earnings read it through `fiscal_year` below — never a 1 January
    # of their own. Defaults to the calendar year; a localization can suggest its country's
    # statutory year end (fiscal_defaults.yaml), which the company may change.
    fiscal_year_end_month = Selection(
        MONTHS,
        default="December",
        description="Fiscal Year Ends In",
        hint="The month your financial year ends in",
        company_scoped=True, groups=["invoicing_admin"],
    )
    fiscal_year_end_day = Integer(
        default=31,
        min_value=1,
        max_value=31,
        description="Fiscal Year End Day",
        hint="The day of that month the year ends; past the month's end means its last day",
        company_scoped=True, groups=["invoicing_admin"],
    )

    async def fiscal_year(cls, on: date, company_id: int = None) -> tuple:
        """(first day, last day) of the company's fiscal year containing `on` — the one
        answer to "which fiscal year is this date in?". `company_id` defaults to the
        company being acted for (`env.company_id`)."""
        company_id = company_id or env_ctx.get().company_id
        month = await cls.get_config("fiscal_year_end_month", company_id) or "December"
        day = await cls.get_config("fiscal_year_end_day", company_id) or 31
        return fiscal_year_bounds(on, month, day)

    # How often the company files its tax return — the periods the Tax Return offers and opens
    # on. A localization suggests its country's usual period (fiscal_defaults.yaml); the company
    # sets its own, since frequency depends on its turnover and on what the authority assigned.
    tax_return_period = Selection(
        RETURN_PERIODS,
        default="Quarterly",
        description="Tax Return Period",
        hint="How often you file your VAT or GST return",
        company_scoped=True, groups=["invoicing_admin"],
    )
    tax_return_quarter_start = Selection(
        QUARTER_STARTS,
        default="January",
        description="Periods Start In",
        hint="The month a return period starts in, as your tax authority assigned it — the "
        "grid repeats every period (quarters starting in April also start in July, October "
        "and January).",
        company_scoped=True, groups=["invoicing_admin"],
    )

    async def tax_return_periods(cls, on: date, count: int = 8, company_id: int = None) -> list:
        """The company's last `count` tax return periods up to the one containing `on`, latest
        first, as (first day, last day) — the one answer to "which return periods are there?"."""
        company_id = company_id or env_ctx.get().company_id
        return recent_return_periods(
            on, count,
            await cls.get_config("tax_return_period", company_id) or "Quarterly",
            await cls.get_config("tax_return_quarter_start", company_id) or "January",
            await cls.get_config("fiscal_year_end_month", company_id) or "December",
            await cls.get_config("fiscal_year_end_day", company_id) or 31,
        )

    # Fiscal localization (l10n module)
    fiscal_localization = ManyToOne(
        "Module",
        related_name="config_fiscal_localization",
        description="Fiscal Localization",
        hint="Chart of accounts and tax configuration for this company's country",
        company_scoped=True, groups=["invoicing_admin"],
        on_delete="SET NULL",
        # The manifest's `fiscal_localization: true`, never the Localization category: that
        # category also holds time off, payroll, report and e-invoicing packs.
        filter="Q(fiscal_localization=True)",
    )

    # Which of the localization's charts numbers this company's accounts — Germany ships
    # DATEV's SKR 03 and SKR 04 for the same accounts (see AccountChart). Blank keeps the
    # localization's first chart; choosing another renumbers the company's accounts on save.
    account_chart = ManyToOne(
        "AccountChart",
        related_name="config_account_chart",
        description="Chart of Accounts",
        hint="The numbering of your accounts, where your localization offers more than one",
        company_scoped=True, groups=["invoicing_admin"],
        on_delete="SET NULL",
        filter="Q(localization=fiscal_localization)",
        default=lambda self: self._resolve_account_chart(),
    )

    async def _resolve_account_chart(self):
        """The chart a company that has not chosen one keeps: its localization's first."""
        company_id = env_ctx.get().company_id
        module_id = await get_model("CompanyConfig").get_value("fiscal_localization", company_id)
        if not module_id:
            return None
        return await get_model("AccountChart").filter(localization=int(module_id)).first()

    # Income, expense and down-payment accounts are NOT settings. Each named exactly one
    # account role at exactly the same granularity as the role itself, so the setting could
    # only ever be set to what Setup → Key Accounts already says — the same account asked
    # for twice, in two places, with nothing on either screen saying which one wins.
    # Consumers resolve the role directly: `Account.resolve_role("default_income", …)`.

    # Default payment terms
    default_customer_payment_terms = ManyToOne(
        "PaymentTerm",
        related_name="config_default_customer_terms",
        description="Default Customer Payment Terms",
        hint="Default payment terms for new customer invoices",
        company_scoped=True, groups=["invoicing_admin"],
        on_delete="SET NULL",
    )
    default_vendor_payment_terms = ManyToOne(
        "PaymentTerm",
        related_name="config_default_vendor_terms",
        description="Default Vendor Payment Terms",
        hint="Default payment terms for new vendor bills",
        company_scoped=True, groups=["invoicing_admin"],
        on_delete="SET NULL",
    )

    # Default taxes
    default_sale_tax = ManyToOne(
        "Tax",
        related_name="config_default_sale_tax",
        description="Default Sale Tax",
        hint="Pre-filled as the Customer Taxes of each new product. Invoice lines take their tax from the product, so existing products keep the taxes they have.",
        company_scoped=True, groups=["invoicing_admin"],
        on_delete="SET NULL",
        filter="Q(applies_on__in=['Sale', 'Both'])",
    )
    default_purchase_tax = ManyToOne(
        "Tax",
        related_name="config_default_purchase_tax",
        description="Default Purchase Tax",
        hint="Pre-filled as the Vendor Taxes of each new product. Bill lines take their tax from the product, so existing products keep the taxes they have.",
        company_scoped=True, groups=["invoicing_admin"],
        on_delete="SET NULL",
        filter="Q(applies_on__in=['Purchase', 'Both'])",
    )

    # Default terms and conditions
    default_terms_conditions = Text(
        description="Default Terms & Conditions",
        hint="Default terms and conditions for new invoices",
        company_scoped=True, groups=["invoicing_admin"],
    )

    # Feature toggle: multi-currency. Off by default — most businesses trade in a
    # single (company) currency, so the currency selectors, exchange rate/gain/loss
    # fields, and the Currencies management screen are all hidden until this is on.
    # Stored globally in Params (not company_scoped) so view `visible_setting`
    # Q-expressions can gate those fields on it.
    enable_multi_currency = Boolean(
        default=False,
        description="Multi-Currency",
        hint="Trade, invoice, and get paid in currencies other than your company currency, "
        "with exchange rates and automatic gain/loss postings",
        groups=["invoicing_admin"],
    )

    # Feature toggle: installs/uninstalls the licensed Exchange Rate Sync module. Declared
    # HERE, on the free invoicing config, rather than in the module it installs -- a toggle that
    # only appeared once its own module was present could never be used to install it. Enabling
    # it while unlicensed raises LicenseError from the install path, which the client turns into
    # the upgrade dialog; that is the intended path, not a failure.
    #
    # Instance-wide by nature: a module is installed into a DATABASE, so this cannot be the
    # per-company control. Which companies actually sync is `Integration.enabled`, which is
    # company_scoped.
    enable_rate_sync = Boolean(
        installs_app="currency_sync",
        description="Automatic Exchange Rates",
        hint="Fetch daily reference rates for the currencies you have enabled, so foreign-"
        "currency documents value correctly without anyone entering a rate by hand",
        groups=["invoicing_admin"],
    )

    # Feature toggle: surfaces cost and margin wherever something is sold — quotations and
    # sales orders (Sales) and customer invoices and credit notes (here). It lives in
    # Invoicing, which every selling app builds on, so an install without Sales still has
    # margins on its invoices and one switch answers for both. Stored globally in Params so
    # view `visible_setting` Q-expressions can gate the cost/margin fields on it. Off by
    # default; WHO sees the figures once it is on is the `invoicing_costs_margins` group,
    # declared on the fields themselves.
    enable_margins = Boolean(
        default=False,
        description="Margins",
        hint="Show product cost and profit margin on quotations, sales orders, invoices and "
        "credit notes",
        groups=["invoicing_admin"],
    )

    # Feature toggle: installs/uninstalls the Dimensions module (identifier `cost_center`):
    # income and expenses tracked by department, project or any other dimension.
    # `installs_app` mirrors the module's install state; the base Configuration.action_save
    # applies the install/uninstall centrally.
    enable_dimensions = Boolean(
        installs_app="cost_center",
        description="Dimensions",
        hint="Track income and expenses by department, project, location or anything else",
        groups=["invoicing_admin"],
    )

    # Feature toggle: installs/uninstalls the EU One-Stop Shop module. Instance-wide, as any
    # module install is; whether a COMPANY is registered — and so charges EU consumers their
    # own country's VAT — is that module's per-company setting.
    enable_eu_oss = Boolean(
        installs_app="l10n_eu_oss",
        description="EU One-Stop Shop",
        hint="Charge consumers in other EU countries their own country's VAT by product "
        "category, and file the quarterly OSS return",
        groups=["invoicing_admin"],
    )

    # Feature toggle: installs/uninstalls Inter-Company Transactions (enterprise).
    enable_intercompany = Boolean(
        installs_app="intercompany",
        description="Inter-Company Transactions",
        hint="When one of your companies invoices another, create the matching bill in the other "
        "company's books",
        groups=["invoicing_admin"],
    )

    # Exchange differences post to the `currency_exchange_gain` / `currency_exchange_loss`
    # roles, resolved at the posting rather than restated as settings (see the note above).

    # Outstanding (undeposited) funds toggle.
    #
    # Defined here on the free invoicing config (not the enterprise accounting
    # config) purely so the free payment-posting code can read it without a
    # hard dependency on the enterprise module. It defaults to False (payments
    # post the cash side straight to Bank). It is only ever *set* from the
    # enterprise Accounting settings tab, whose view section is dropped from
    # composition when unlicensed — so a free user never turns it on and
    # thus can never strand cash in the clearing account (bank reconciliation,
    # which drains the clearing account to Bank, is enterprise-only).
    use_outstanding_accounts = Boolean(
        default=False,
        description="Use Outstanding Receipts/Payments Accounts",
        hint="Post payments to a per-journal in-transit (undeposited funds) account first; "
        "bank reconciliation then moves them to the Bank account and books any bank fee or "
        "exchange difference.",
        company_scoped=True, groups=["invoicing_admin"],
    )

    async def use_outstanding_for(cls, company_id):
        """Whether payments post to the in-transit clearing (undeposited-funds)
        account rather than straight to Bank.

        An opt-in toggle, off by default: turn it on when you'll drain the clearing
        account to Bank — via bank reconciliation, or a plain manual journal entry
        (`Dr Bank / Cr Clearing`) each payout. Leaving it off posts straight to Bank,
        which never strands cash. Invoicing-owned and applied uniformly to every
        payment provider; no per-gateway setup and no dependency on any other app."""
        return bool(await cls.get_config("use_outstanding_accounts", company_id))

    # Account settings are explicit OVERRIDES of the account roles (Key Accounts): a blank
    # field is not pre-filled — it means "use the role's resolved account" and stays blank.
    # No _default_get prefill: Configuration is transient and action_save persists every
    # company_scoped field, so prefilling would PIN the resolved account into CompanyConfig
    # on the next save and override Key Accounts thereafter. Every consumer resolves the
    # role live when the override is blank (see sale_return, purchase_return, the invoice
    # wizard, _exchange_account).

    async def action_save(self):
        """Override to handle fiscal localization module install/upgrade."""
        env = env_ctx.get()
        # Current company for company_scoped config = the user's default company
        # (env.company_id), matching where base Configuration reads/writes it.
        company_id = env.company_id
        CompanyConfig = get_model("CompanyConfig")

        # Get previous fiscal_localization value before save
        prev_localization_id = await CompanyConfig.get_value("fiscal_localization", company_id)
        prev_chart_id = await CompanyConfig.get_value("account_chart", company_id)

        # Get new value
        new_localization_id = self.fiscal_localization_id
        new_chart_id = self.account_chart_id

        if new_localization_id and new_localization_id != prev_localization_id:
            # The picker offers only accounting packs; a write from anywhere else is held to
            # the same answer, or saving would install the module and record it as the books'
            # country.
            picked = await get_model("Module").filter(id=new_localization_id).first()
            if not picked or not picked.fiscal_localization:
                raise ValidationError(t(
                    "{name} is not a fiscal localization. Choose a pack that brings a chart "
                    "of accounts and taxes.",
                    name=picked.name if picked else new_localization_id,
                ))

        # Call parent save
        result = await super().action_save()

        # Handle fiscal localization module install/upgrade
        if new_localization_id and new_localization_id != prev_localization_id:
            applied = await self._handle_fiscal_localization_change(new_localization_id, company_id)
            # Adopting a localization installs or updates a module, which changes the
            # models, views and menus this client is holding. Refetching the settings form
            # isn't enough — it has to boot again.
            if applied:
                return app_reload(t("{name} has been applied.", name=applied))
        elif new_localization_id and (new_chart_id or None) != (int(prev_chart_id) if prev_chart_id else None):
            # Another chart of the same localization: the company's accounts are renumbered.
            module = await get_model("Module").filter(id=new_localization_id).first()
            with elevate():
                await get_model("Account").apply_localization_chart(module, company_id)

        return result

    async def _handle_fiscal_localization_change(self, module_id, company_id):
        """Install/upgrade the selected fiscal localization AND adopt its chart for
        this company.

        The chart's role accounts are shared across companies (deduped by identifier);
        adopting a localization scopes them to this company and records the country's
        national code + localized name as a per-company overlay. This runs on every
        selection — including a second company picking an already-installed
        localization — so the overlay is written even when the module install itself
        is a no-op.

        Returns the pack's label once adopted, so the caller can name it when telling the
        client to boot again; None when there was no such module.
        """
        Module = get_model("Module")
        module = await Module.filter(id=module_id).first()
        if not module:
            return None

        with elevate():
            if module.state != "Installed":
                await module.immediate_install()
            else:
                await module.immediate_update()
            await get_model("Configuration").adopt_localization(module, company_id)

        return module.name

    async def adopt_country_localization(cls, company, allow_install=False):
        """Adopt the l10n pack matching `company`'s country — a DEFAULT, never an override.

        Returns immediately when the company already has a `fiscal_localization`, so a
        deliberate pick in Settings is never rewritten. That guard is what makes this safe
        to call from every point where a country can appear:

        - **company creation** — a company created with a country set;
        - **country change** — a company created blank whose country is filled in later
          (`Company.update`), which creation alone would miss;
        - **invoicing install** — every existing company, matched by country.

        A company with no country, or a country we ship no pack for, is left on the base
        chart. That is a complete, postable setup — it owns the base chart, has its roles
        mapped and its own journals; national numbering and taxes arrive whenever a pack is
        adopted.

        `allow_install` is the difference between the callers, and it is deliberate. The
        install path may install the pack (installing modules is already what is happening
        at that moment). The company-create/country-change paths adopt only a pack that is
        ALREADY installed: a second German company in a DB that already has `l10n_de` gets
        German numbering automatically, but editing a company never triggers a DB-wide
        module install as a side effect.
        """
        if not company:
            return
        # Already adopted → nothing to default. Also makes re-runs no-ops.
        if await get_model("CompanyConfig").get_value("fiscal_localization", company.id):
            return

        await company.fetch_related("country")
        if not company.country or not company.country.code:
            return

        # l10n packs are named by the ISO alpha-2 code ("l10n_us").
        alpha_2 = company.country.iso_alpha_2()
        if not alpha_2:
            return

        # Match the pack by its exact identifier (a stable handle) — NOT a path suffix.
        # `path__endswith="l10n_gb"` matches l10n_gb AND its siblings l10n_gb_payroll /
        # l10n_gb_reports, and `.first()` (no ORDER BY) could pick the wrong one — which is
        # how a UK company silently pulled in the entire payroll suite. The pack's
        # identifier IS `l10n_<alpha2>`, so equality is exact and unambiguous.
        l10n_identifier = f"l10n_{alpha_2.lower()}"
        module = await get_model("Module").filter(identifier=l10n_identifier, fiscal_localization=True).first()
        if not module:
            return
        if module.state != "Installed" and not allow_install:
            return

        with elevate():
            if module.state != "Installed":
                logger.info("Auto-installing localization module: %s", module.name)
                await module.immediate_install()
            await cls.adopt_localization(module, company.id)

    async def adopt_localization(cls, module, company_id):
        """Adopt a fiscal localization for one company: scope the pack's chart accounts
        and taxes to it, and write its default settings. Idempotent — safe on first
        install and on a later re-selection. Must run inside an `elevate()` block.

        There is ONE adoption path. It used to take a `scope_records` flag so an l10n
        module's own `post_install` could record the defaults *without* scoping the
        records — because scoping the shared chart to the only company that existed at
        install time would strand a company added later (empty account pickers, and
        `resolve_role`'s type fallback finding nothing). That hazard is gone: every
        company now adopts the base chart when it is created
        (`Account.adopt_base_chart`), so no company depends on the chart staying
        unscoped, and adoption is unconditionally safe.
        """
        if not module or not company_id:
            return
        await get_model("Account").apply_localization_chart(module, company_id)
        await get_model("Tax").apply_localization_taxes(module, company_id)
        await get_model("TaxRule").apply_localization_rules(module, company_id)
        await cls._apply_localization_defaults(module, company_id)

    async def extend_adopted_localization(cls, module_identifier, marker):
        """Give every company that ALREADY adopted `module_identifier` what the pack ships
        now — taxes and tax rules added since it adopted. Once per database, keyed by
        `marker`.

        Adoption runs when a company picks the pack, so a tax or rule the pack gains later
        reaches new companies only: the record is seeded on update, but no existing
        company adopts it, and its tax pickers and rule matching never see it. A pack that
        adds some calls this from its `post_update` hook — after its data is loaded, which
        a ledger migration (replayed before the data import) cannot be. Only the additive
        steps run: the company's default taxes and payment terms are its own choice and
        are not rewritten. `marker` makes it once: a rule the company deletes afterwards
        stays deleted.
        """
        from fullfinity.engine.middleware import get_param, set_param

        if await get_param(marker) == "true":
            return
        module = await get_model("Module").filter(identifier=module_identifier).first()
        if module is None:
            return
        CompanyConfig = get_model("CompanyConfig")
        with elevate():
            for company in await get_model("Company").filter().all():
                adopted = await CompanyConfig.get_value("fiscal_localization", company.id)
                if not adopted or int(adopted) != module.id:
                    continue
                await get_model("Tax").apply_localization_taxes(module, company.id)
                await get_model("TaxRule").apply_localization_rules(module, company.id)
        await set_param(marker, "true")

    async def _apply_localization_defaults(cls, module, company_id):
        """Write this localization's per-company config defaults for the adopting
        company, and record which localization it adopted.

        Only genuine defaults are written here — the sale/purchase tax and the
        customer/vendor payment terms — each read as a `CompanyConfig` override at the
        consumption site, where a blank value falls back to role/type resolution.
        Account defaults are deliberately NOT written: they resolve per company via
        `Account.resolve_role` when left blank (see `create_invoice_wizard`), so pinning
        them would defeat the Key Accounts mapping.

        Values come from the pack's `fiscal_defaults.yaml`, kept at the module root (NOT
        under `data/`, so the module's seed loader never tries to import it as records).
        Everything is written **per company** (`company_id`), so a second company
        adopting a different localization can no longer clobber the first company's
        defaults — the bug the old global (company-less) writes in each l10n
        `post_install` caused.
        """
        import os
        import yaml as _yaml

        if not module or not module.path or not company_id:
            return
        CompanyConfig = get_model("CompanyConfig")
        # Always record which localization this company adopted (per company).
        await CompanyConfig.set_value("fiscal_localization", module.id, company_id)

        defaults_path = os.path.join(module.path, "fiscal_defaults.yaml")
        if not os.path.exists(defaults_path):
            return
        with open(defaults_path) as f:
            spec = _yaml.safe_load(f) or {}

        resolvers = {
            "default_sale_tax": get_model("Tax"),
            "default_purchase_tax": get_model("Tax"),
            "default_customer_payment_terms": get_model("PaymentTerm"),
            "default_vendor_payment_terms": get_model("PaymentTerm"),
        }
        for key, model in resolvers.items():
            identifier = spec.get(key)
            if not identifier:
                continue
            record = await model.filter(identifier=identifier).first()
            if record:
                await CompanyConfig.set_value(key, record.id, company_id)

        # The country's statutory fiscal year end, as a starting point. Unlike the defaults
        # above it is never written over a year end the company already chose: the books'
        # periods hang off it, and re-adopting a localization must not move them.
        year_end_month = spec.get("fiscal_year_end_month")
        if year_end_month and await CompanyConfig.get_value("fiscal_year_end_month", company_id) is None:
            if year_end_month not in MONTHS:
                raise ConfigurationError(  # i18n: diagnostic — a malformed localization pack, for its author
                    f"{module.identifier}/fiscal_defaults.yaml: fiscal_year_end_month '{year_end_month}' "
                    f"is not a month name ({', '.join(MONTHS)})."
                )
            await CompanyConfig.set_value("fiscal_year_end_month", year_end_month, company_id)
            await CompanyConfig.set_value(
                "fiscal_year_end_day", int(spec.get("fiscal_year_end_day") or 31), company_id
            )
        await cls._suggest_return_period(module, spec, company_id)

    async def _suggest_return_period(cls, module, spec, company_id):
        """The country's usual tax return period, as a starting point — never over one the
        company already chose (like the fiscal year end above)."""
        CompanyConfig = get_model("CompanyConfig")
        for key, choices in (("tax_return_period", RETURN_PERIODS), ("tax_return_quarter_start", QUARTER_STARTS)):
            value = spec.get(key)
            if not value:
                continue
            if value not in choices:
                raise ConfigurationError(  # i18n: diagnostic — a malformed localization pack, for its author
                    f"{module.identifier}/fiscal_defaults.yaml: {key} '{value}' is not one of {', '.join(choices)}."
                )
            if await CompanyConfig.get_value(key, company_id) is None:
                await CompanyConfig.set_value(key, value, company_id)

    async def suggest_return_periods_for_adopters(cls):
        """Give every company that adopted a localization before return periods existed its
        country's usual period. Once per database; a period a company set is never touched."""
        import os
        import yaml as _yaml
        from fullfinity.engine.middleware import get_param, set_param

        marker = "invoicing_return_periods_suggested"
        if await get_param(marker) == "true":
            return
        CompanyConfig = get_model("CompanyConfig")
        with elevate():
            for company in await get_model("Company").filter().all():
                adopted = await CompanyConfig.get_value("fiscal_localization", company.id)
                module = await get_model("Module").filter(id=int(adopted)).first() if adopted else None
                path = os.path.join(module.path, "fiscal_defaults.yaml") if module and module.path else None
                if not path or not os.path.exists(path):
                    continue
                with open(path) as f:
                    await cls._suggest_return_period(module, _yaml.safe_load(f) or {}, company.id)
        await set_param(marker, "true")
