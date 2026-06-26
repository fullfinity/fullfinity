from fullfinity.engine.base import *

import traceback


class Integration(Model):
    _verbose_name = "Integration"
    name = Char(description="Integration Name", max_length=100, required=True)
    description = Text(description="Description")
    image = File(description="Image")
    company = ManyToOne(
        "Company",
        related_name="integrations",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
    )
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
    enabled = Boolean(description="Enabled", default=False)
    last_synced_date = Datetime(description="Last Synced On")
    cron_sync_method = Char(description="Cron Sync Method", max_length=100)
    integration_category = Selection(
        choices=["Online Payment", "Messaging", "Shipping"],
        description="Integration Category",
        hint="Which category this integration belongs to (set from each module's manifest).",
    )

    async def enable_integration(self):
        self.enabled = True
        await self.save()

    async def disable_integration(self):
        self.enabled = False
        await self.save()

    async def available_messaging_channels(cls):
        """Safe default for the chatter composer's channel fetch: the `messaging` module
        overrides this (via __inherit__) with the real provider union, but when messaging
        ISN'T installed this base keeps the rail working — [] means Email-only, so the
        endpoint returns cleanly instead of 500/404 on a missing method."""
        return []

    async def get_state(self):
        self.state = "Not Installed"
        await self.fetch_related("module")
        if self.module and self.module.state == "Installed":
            self.state = "Installed"
            if self.enabled:
                self.state = "Enabled"

    async def install_module(self):
        await self.fetch_related("module")
        if self.module:
            await self.module.immediate_install()

    async def cron_sync_all(cls, integration=None):
        integration_obj = get_model("Integration")
        if not integration:
            integrations = await integration_obj.filter(enabled__eq=True).all()
        else:
            integrations = [integration]

        if integrations:
            for integration in integrations:
                if integration.cron_sync_method:
                    # dynamic: method name is stored on the DB record
                    cron_sync_method = getattr(integration_obj, integration.cron_sync_method)
                    if cron_sync_method:
                        try:
                            logger.info(
                                f"{env_ctx.get().db_name} : Starting cron job for integration {integration.name}"
                            )
                            await cron_sync_method()
                            logger.info(
                                f"{env_ctx.get().db_name} : Cron job for integration {integration.name} completed successfully"
                            )
                        except Exception as e:
                            raise UserError(
                                f"{env_ctx.get().db_name} : Cron job for integration {integration.name} failed : {e}\n{traceback.format_exc()}"
                            )

    async def sync_now(self):
        integration_obj = get_model("Integration")
        await integration_obj.cron_sync_all(integration=self)


class IntegrationMapper(Model):
    _verbose_name = "Integration Mapper"
    local_id = Char(description="Document ID", max_length=255, required=True)
    remote_id = Char(description="Remote ID", max_length=255, required=True)
    integration = ManyToOne(
        "Integration", related_name="mappings", description="Integration", required=True, on_delete="CASCADE"
    )
    model = Char(description="Model", max_length=255, required=True)
