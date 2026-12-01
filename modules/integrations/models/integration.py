# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.modules.core.models._client_actions import app_reload

# IntegrationKind codes already confirmed to exist, per database. Positive answers only, so
# it can never make a real kind look unknown; see `Integration._assert_integration_kind`.
_KNOWN_KINDS: dict = {}


class Integration(Model):
    _verbose_name = "Integration"
    name = Char(description="Integration Name", max_length=100, required=True)
    description = Text(description="Description")
    image = File(description="Image")
    # An Integration is a SHARED record (like Configuration): there is one "Stripe"
    # record, and everything company-specific — credentials, `enabled`, the payment
    # journal/fee account — is `company_scoped` so each company plugs in its own values
    # against the same record. Hence no `company` FK.
    state = Selection(
        choices=["Installed", "Not Installed", "Enabled"],
        default="Not Installed",
        max_length=100,
        calculate="get_state",
        store=False,
    )
    module = ManyToOne(
        "Module",
        related_name="integrations",
        description="Module",
        on_delete="SET NULL",
    )
    enabled = Boolean(description="Enabled", default=False, company_scoped=True)
    last_synced_date = Datetime(description="Last Synced On")
    cron_sync_method = Char(description="Cron Sync Method", max_length=100)
    # The catalogue SHELF, and nothing else: which heading a person browses this integration
    # under. Code never asks it what a provider can do — that is `provides`, below — so a shelf
    # can be renamed or merged without any payment, carrier or bank-feed lookup noticing.
    #
    # A fixed list, owned here. A first-party module picks from it (or Other) and never adds
    # one with `_selection_add`: the catalogue lists every integration on disk, installed or
    # not, and a choice that only arrives with its module's install leaves that integration
    # uncategorized exactly while someone is browsing for it. Enforced by
    # `check --only integrations`.
    integration_category = Selection(
        choices=[
            "Online Payment",
            "Banking",
            "Accounting",
            "Shipping",
            "Sales Channels",
            "Marketing",
            "Communication",
            "Storage",
            "Sign-In",
            "Automation",
            "AI",
            "Other",
        ],
        description="Category",
        hint="Where this integration is listed in the catalogue (set from each module's manifest).",
    )
    # What kind of provider this is, for the code that chooses between interchangeable ones
    # (the payment step, a carrier picker, the bank-feed sync). Linked from the module's
    # manifest (`provides: [payments]`) by the integration registry; ask it through
    # `providers()` / `does_provide()` or `Q(provides__code='payments')`.
    provides = ManyToMany(
        "IntegrationKind",
        related_name="integrations",
        through="FkIntegrationKind",
        description="Provides",
        hint="The kinds of provider this integration is, declared by its module.",
    )

    # Test vs. production endpoints, for every category that has two of them — per company,
    # since one company may still be in the vendor's sandbox while another is live (their
    # credentials are per-company too). A vendor with a single host for both environments
    # simply passes the same URL twice to `api_base_url`.
    integration_mode = Selection(
        choices=["Test", "Live"],
        default="Test",
        max_length=20,
        company_scoped=True,
        description="Mode",
        hint="Test uses the provider's sandbox endpoints; Live uses its production endpoints.",
    )

    # A vendor's sandbox is often gated behind already being their customer, which leaves
    # someone building or verifying a provider with nothing to call. Pointing the provider at
    # a stub that speaks the vendor's shapes is the way to exercise a whole flow with no
    # account at all.
    #
    # Test-only, and enforced (not merely ignored) below: an integration that thinks it is
    # talking to a vendor while its traffic goes somewhere else is the one failure mode this
    # must never have.
    sandbox_url = Char(
        max_length=255,
        company_scoped=True,
        description="Sandbox URL",
        hint="Send this provider's requests to a mock or proxy instead of its sandbox — e.g. "
             "http://localhost:8787. Test mode only; leave blank to use the provider's own endpoints.",
    )

    supports_enable = Boolean(
        calculate="calc_supports_enable",
        store=False,
        description="Supports Enable",
        hint="Whether switching this integration on and off means anything. Providers configured "
             "by connecting an account (mail, calendar) override this to False.",
    )

    supports_test_mode = Boolean(
        calculate="calc_supports_test_mode",
        store=False,
        description="Supports Test Mode",
        hint="Whether this integration distinguishes a test environment from a live one. Backs the "
             "Mode and Sandbox URL controls on the form.",
    )

    @Model.calculate()
    async def calc_supports_test_mode(self):
        """Whether the provider behind this integration has a test environment at all.

        False by default — the inverse of `supports_enable`, and deliberately so. Enable is
        meaningful for anything, so a third party gets it for free; a Test/Live switch that
        changes no endpoint is a dead control, and showing one is worse than showing none. A
        category interface (shipping, payments, banking, e-invoicing) OPTS IN for its own
        records.

        Extending this: override, narrow to your own records, and call `super()` for the rest.
        Several modules extend one compute, so an override that skips the delegation discards
        whatever the others decided.
        """
        for record in self:
            record.supports_test_mode = False

    async def _assert_integration_kind(cls, kind: str):
        """Raise unless `kind` is a shipped IntegrationKind code.

        Asking for a kind nobody ships is a typo in code, and answering it with "no
        providers" would hide it for good. A kind once seen is remembered for this database,
        so a compute asking every row of a page costs no query per row; only a kind not yet
        seen is looked up (and so a third party's kind, seeded by its own install, is found
        without a restart).
        """
        known = _KNOWN_KINDS.setdefault(env_ctx.get().db_name, set())
        if kind in known:
            return
        if not await get_model("IntegrationKind").filter(code=kind).with_fields("id").first():
            raise ConfigurationError(f"Unknown integration kind {kind!r}: the kinds are seeded in integrations/data/integration_kinds.yaml, and a new one is added there together with the code that asks for it.")  # i18n: diagnostic
        known.add(kind)

    async def provides_commands(cls, *kinds: str):
        """`provides` write commands linking exactly these kinds — for code (and tests) that
        create an Integration no manifest backs. An unknown kind raises.

            await Integration.create(name="Probe", provides=await Integration.provides_commands("payments"))
        """
        records = await get_model("IntegrationKind").filter(code__in=list(kinds)).with_fields("id", "code").all()
        found = {record.code: record.id for record in records}
        for kind in kinds:
            if kind not in found:
                await cls._assert_integration_kind(kind)  # raises, naming it
        return [["set", [found[kind] for kind in kinds]]]

    async def providers(cls, kind: str, enabled_only: bool = True):
        """Every integration that provides `kind` ("payments", "shipping", …), oldest first.

        The one answer to "which integrations are X providers". `enabled_only` reads
        `enabled` for the company in force, like any company_scoped field. An unknown kind
        raises.

        `module` comes prefetched: every provider's `_is_<provider>` guard reads it, so a
        caller dispatching to each of them costs no query per provider."""
        await cls._assert_integration_kind(kind)
        query = cls.filter(provides__code=kind)
        if enabled_only:
            query = query.filter(enabled=True)
        return await query.order_by("id ASC").prefetch_related("module").all()

    async def does_provide(self, kind: str) -> bool:
        """Whether this integration provides `kind`. An unknown kind raises.

        In a compute over a page, `fetch_related("provides")` on the set first (one query
        for every row) — this then reads what is already loaded."""
        await get_model("Integration")._assert_integration_kind(kind)
        await self.fetch_related("provides")
        return any(k.code == kind for k in (self.provides or []))

    @Model.validate("sandbox_url", "integration_mode")
    async def _check_sandbox_url(self):
        """A live integration may not be redirected. Refused at the write rather than ignored
        at the call, so nobody transacts against a stub believing otherwise."""
        if not self.sandbox_url:
            return
        if self.integration_mode == "Live":
            raise ValidationError(
                t("Clear the Sandbox URL before switching this integration to Live.")
            )
        if not self.sandbox_url.startswith(("http://", "https://")):
            raise ValidationError(t("The Sandbox URL must start with http:// or https://."))

    async def api_base_url(self, test_url: str, live_url: str) -> str:
        """The host a provider should call: the vendor's own endpoint, or the sandbox override.

        Every provider resolves its base through this instead of branching on
        `integration_mode` itself, so the override reaches all of them and Live can never be
        redirected. A vendor with one host for both environments passes the same URL twice.

        It is also where every such provider is kept to the live database: a Live integration in
        a database that is not live (a copy, or a test server) refuses here, before any request is
        built. Reads included — a read with production credentials still rotates single-use
        tokens (HMRC, TrueLayer) and spends production's quota. Test mode keeps working, so a
        copy can still exercise a whole flow against the vendor's sandbox.
        """
        if self.integration_mode == "Live":
            await self.refuse_unless_live()
            return live_url
        return (self.sandbox_url or "").rstrip("/") or test_url

    async def refuse_unless_live(self):
        """Raise when this database must not reach this integration's real provider.

        For a provider with no test environment (a marketplace, a calendar) every call is a real
        one, so its code calls this directly before reaching out. A provider with one calls
        `api_base_url`, which asks only when the integration is in Live mode.
        """
        from fullfinity.engine.environment import REASON_ENVIRONMENT, not_live_reason

        reason = await not_live_reason()
        if reason is None:
            return
        if reason == REASON_ENVIRONMENT:
            raise UserError(t(
                "This is a test environment, so {name} cannot connect to its live service. "
                "Switch it to Test mode to try it here.", name=self.name))
        raise UserError(t(
            "This database is a copy, so {name} cannot connect to its live service. Switch it "
            "to Test mode to try it here, or make this the live database.", name=self.name))

    @Model.calculate()
    async def calc_supports_enable(self):
        """Whether switching this integration on and off means anything.

        True by default, so a third-party integration gets Enable without doing anything — a
        provider configured by connecting an account instead OPTS OUT explicitly, in its own
        code. Deciding this centrally from the category would have silently denied
        the buttons to a third party whose category merely matched, with nothing in their
        module to explain why.

        Extending this: override, narrow to your own records, and call `super()` for the rest.
        Several modules extend one compute, so an override that skips the delegation discards
        whatever the others decided.
        """
        for record in self:
            record.supports_enable = True

    async def enable_integration(self):
        self.enabled = True
        await self.save()

    async def disable_integration(self):
        self.enabled = False
        await self.save()

    @Model.client_callable
    async def available_messaging_channels(cls):
        """Safe default for the collaboration composer's channel fetch: the `messaging` module
        overrides this (via __inherit__) with the real provider union, but when messaging
        ISN'T installed this base keeps the rail working — [] means Email-only, so the
        endpoint returns cleanly instead of 500/404 on a missing method."""
        return []

    async def get_state(self):
        for record in self:
            await record.fetch_related("module")
            if record.module:
                # Manifest-backed integration (Stripe, PayPal, …): its lifecycle
                # follows the module install + the enabled flag.
                record.state = "Not Installed"
                if record.module.state == "Installed":
                    record.state = "Installed"
                    if record.enabled:
                        record.state = "Enabled"
            else:
                # Built-in integration with no backing module (the sandbox test
                # gateway): there is nothing to install — it's available directly,
                # so its state is driven purely by the enabled flag.
                record.state = "Enabled" if record.enabled else "Installed"

    async def install_module(self):
        await self.fetch_related("module")
        if self.module:
            name = self.module.name
            await self.module.immediate_install()
            # An install changes the models, views and menus this client is holding, so
            # refetching the integration list isn't enough — it has to boot again.
            return app_reload(t("{name} has been installed.", name=name))

    async def switch_off_everywhere(self):
        """Turn `enabled` off for the whole database, not just the company in force.

        `enabled` is company_scoped, so an ordinary write reaches one company's slot. Two
        things follow, and both have to be swept:

        - every company has its own slot, and a sweep that skips one leaves that company
          with the integration still switched on;
        - a value written with NO company in force (switched on from a job, a CLI run, an
          install hook) lands in a separate company-less slot that every company falls back
          to when it holds no value of its own. The per-company loop never reaches it, so
          on its own the loop clears each company's entry and the record still reads
          Enabled — which is exactly what the bare write below covers.
        """
        await self.update(enabled=False)
        Company = get_model("Company")
        for company in await Company.filter().with_fields("id").all():
            with as_company(company.id):
                await self.update(enabled=False)

    async def uninstall_module(self):
        """Remove the integration's module — the inverse of `install_module`.

        Switching it off first is not cosmetic. Uninstalling drops the provider's credential
        columns, while `enabled` lives on the base record and survives — so an integration
        left switched on comes back from a later re-install reading "Enabled" with nothing
        behind it, and fails at first use instead of asking to be set up.
        """
        await self.fetch_related("module")
        if not self.module:
            return None
        name = self.module.name

        await self.switch_off_everywhere()
        await self.module.immediate_uninstall()
        # Same reason as install: the client is holding models, views and menus that no
        # longer exist.
        return app_reload(t("{name} has been uninstalled.", name=name))

    async def cron_sync_all(cls, integration=None):
        """Run each enabled integration's `cron_sync_method` — once per method, each in its
        own savepoint.

        `enabled` is company_scoped and a cron runs with no company of its own, so reading it
        once saw only the scheduler's company: a provider switched on in any other company was
        never synced. Enabled is therefore read company by company. The methods themselves are
        class-level and loop the companies they serve, so each distinct method runs once no
        matter how many companies (or providers sharing it — every bank feed names
        `sync_bank_feed`) switched it on.

        One provider failing no longer takes the rest down with it: it used to raise, which
        rolled back every other provider's work in the same run. A failure is rolled back to
        its savepoint and logged, and the run goes on; the return value reports both.
        """
        integration_obj = get_model("Integration")
        if integration:
            integrations = [integration]
        else:
            seen = {}
            Company = get_model("Company")
            company_ids = [c.id for c in await Company.filter(active=True).with_fields("id").all()]
            for company_id in company_ids or [None]:
                with as_company(company_id):
                    for record in await integration_obj.filter(enabled=True).bypass_cache().all():
                        seen.setdefault(record.id, record)
            integrations = list(seen.values())

        db_name = env_ctx.get().db_name
        methods = []
        for record in integrations:
            if record.cron_sync_method and record.cron_sync_method not in methods:
                methods.append(record.cron_sync_method)

        report = {"ran": [], "failed": []}
        for method_name in methods:
            # Dynamic dispatch is unavoidable here: the method name is data, declared by each
            # integration module's manifest (`cron_sync_method`) and stored on the record.
            method = getattr(integration_obj, method_name, None)
            if method is None:
                logger.error(f"{db_name}: integration cron method {method_name!r} does not exist")
                report["failed"].append(method_name)
                continue
            try:
                async with savepoint():
                    await method()
                report["ran"].append(method_name)
            except Exception:
                logger.exception(f"{db_name}: integration cron {method_name} failed")
                report["failed"].append(method_name)
        if integration and report["failed"]:
            # A person pressed Sync Now: tell them, rather than the log.
            raise UserError(t("{name} could not sync. Check the integration's settings and try again.",
                              name=integration.name))
        return report

    async def sync_now(self):
        integration_obj = get_model("Integration")
        await integration_obj.cron_sync_all(integration=self)  # a failure raises, naming it
        # The person who pressed Sync Now hears that it ran; a provider with more to say
        # overrides this and returns its own report.
        return {
            "type": "notify",
            "color": "green",
            "title": self.name,
            "message": t("Synced."),
        }


class IntegrationMapper(Model):
    _verbose_name = "Integration Mapper"
    _name_field = "remote_id"
    local_id = Char(description="Document ID", max_length=255, required=True)
    remote_id = Char(description="Remote ID", max_length=255, required=True)
    previous_remote_id = Char(
        description="Previous Remote ID",
        max_length=255,
        hint="The remote ID this mapping was stored under before the provider changed which of "
        "its IDs it keys on.",
    )
    integration = ManyToOne(
        "Integration", related_name="mappings", description="Integration", required=True, on_delete="CASCADE"
    )
    model = Char(description="Model", max_length=255, required=True)
