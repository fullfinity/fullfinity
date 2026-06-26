from fullfinity.engine.base import *


class PosIntegration(Model):
    """Auto-provision POS tenders for a payment provider when it's enabled.

    Removes a setup hoop: as soon as a terminal-capable provider (e.g. Stripe) is
    enabled — and POS is installed (this extension only loads then) — a matching
    **Card** tender is created and bound to it; a **QR** tender for a QR-type
    integration. The admin then just adds the tender to a register and sets that
    lane's reader id. Idempotent — never creates a duplicate.
    """

    __inherit__ = "Integration"

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        # Watch the `enabled` field itself — robust to *how* it's enabled (the Enable
        # action routes through save() -> update(), as do direct/bulk/QuerySet writes).
        # save() only carries `enabled` in vals when it actually changes, so this fires
        # on the false->true transition without spurious runs; pos_ensure_tenders is
        # idempotent regardless.
        if vals.get("enabled"):
            for record in records:
                await record.pos_ensure_tenders()
        return result

    async def pos_ensure_tenders(self):
        """Create the POS tender(s) this payment provider implies, if missing."""
        if self.integration_category != "Online Payment":
            return

        kinds = []
        if await self.supports_terminal():
            kinds.append("Card")
        if (self.payment_integration_type or "") == "QR Code":
            kinds.append("QR")
        if not kinds:
            return

        # A tender must post to a journal: the provider's configured payment journal,
        # else the company's first Bank/Cash journal. Without one, skip (the admin can
        # set a payment journal and re-enable).
        await self.fetch_related("payment_journal", "company")
        journal = self.payment_journal
        if not journal:
            journal = await get_model("Journal").filter(type__in=["Bank", "Cash"], company=self.company_id).first()
        if not journal:
            return

        PosTenderType = get_model("PosTenderType")
        display = self.get_payment_display_name()
        for kind in kinds:
            if await PosTenderType.filter(integration=self.id, kind=kind).first():
                continue
            await PosTenderType.create(
                name=f"{display} {kind}",
                kind=kind,
                integration=self.id,
                journal=journal.id,
                company=self.company_id,
            )

    async def pos_provision_enabled_providers(cls):
        """Backfill tenders for providers already enabled before POS was installed.
        Called from POS post-install."""
        for integ in await cls.filter(integration_category="Online Payment", enabled=True).all():
            await integ.pos_ensure_tenders()
