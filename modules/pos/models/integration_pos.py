# SPDX-License-Identifier: Apache-2.0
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
        if not await self.does_provide("payments"):
            return

        kinds = []
        if await self.supports_terminal():
            kinds.append("Card")
        # POS QR is a provider CAPABILITY, not the web presentation mode — so a provider
        # can do Checkout on the web AND offer a scan-to-pay QR at the POS from the same
        # integration (previously this keyed on payment_integration_type == "QR Code",
        # which forced the whole integration into web-QR to get a POS QR tender).
        if await self.supports_qr():
            kinds.append("QR")
        if not kinds:
            return

        # The Integration is a shared record with per-company config; the tender belongs
        # to the company that just enabled it — the active company (whose company_scoped
        # `enabled` was set). Its payment_journal is company_scoped too, so it resolves
        # for that company here.
        env = env_ctx.get()
        # The company being acted for, which is the one whose company_scoped `enabled` this
        # save just set. `env.company_id` already falls back to the user's default company,
        # so there is nothing left for a second lookup to add.
        company_id = env.company_id

        # A tender must post to a journal: the provider's configured payment journal,
        # else the company's first Bank/Cash journal. Without one, skip (the admin can
        # set a payment journal and re-enable).
        await self.fetch_related("payment_journal")
        journal = self.payment_journal
        if not journal:
            # resolve_default scopes to the company and won't return another company's
            # journal; the previous read was company-filtered against a company that is
            # not always among the ticked ones (it falls back to the user's company).
            journal = await get_model("Journal").resolve_default(company_id, ["Bank", "Cash"])
        if not journal:
            return

        PosTenderType = get_model("PosTenderType")
        display = self.get_payment_display_name()
        for kind in kinds:
            # Scoped: this is a company-filtered guard in front of an unfiltered create,
            # so without it a company outside the current selection gets duplicate tenders.
            with as_company(company_id):
                exists = await PosTenderType.filter(
                    integration=self.id, kind=kind, company=company_id
                ).first()
            if exists:
                continue
            await PosTenderType.create(
                name=f"{display} {kind}",
                kind=kind,
                integration=self.id,
                journal=journal.id,
                company=company_id,
            )

    async def pos_provision_enabled_providers(cls):
        """Backfill tenders for providers already enabled before POS was installed.
        Called from POS post-install."""
        for integ in await get_model("Integration").providers("payments"):
            await integ.pos_ensure_tenders()
