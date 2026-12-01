# SPDX-License-Identifier: Apache-2.0
"""Data steps for the Point of Sale – Promotions bridge."""

from fullfinity.engine.base import *

# The tender kinds this bridge makes takeable. A register offers only the tenders it lists,
# so without a tender of each kind the gift-card and loyalty flows exist and never appear.
PROMOTION_TENDER_KINDS = (("Gift Card", "Gift Card"), ("Loyalty", "Loyalty Points"))


async def provision_promotion_tenders(env=None):
    """A Gift Card and a Loyalty tender for every company that runs a register, linked to
    each of its registers that has no tender of that kind.

    Runs at install (`post_install`) and once on databases that already had the bridge
    (`data` id=5). Idempotent: an existing tender of the kind — archived included, since
    archiving one is a decision — is reused, and a register already taking the kind is left
    alone. The journal follows the kind (`PosTenderType.compute_journal`).
    """
    PosRegister = get_model("PosRegister")
    PosTenderType = get_model("PosTenderType")
    registers = await PosRegister.filter().prefetch_related("tender_types").all()
    by_company = {}
    for register in registers:
        if register.company_id:
            by_company.setdefault(register.company_id, []).append(register)
    for company_id, company_registers in by_company.items():
        with as_company(company_id):
            tenders = {}
            for kind, name in PROMOTION_TENDER_KINDS:
                tender = await PosTenderType.filter(
                    kind=kind, company=company_id, active__in=[True, False]
                ).first()
                if tender is None:
                    tender = (await PosTenderType.create(
                        name=name, kind=kind, is_cash=False, company=company_id,
                    ))[0]
                tenders[kind] = tender
            for register in company_registers:
                taken = {tender.kind for tender in register.tender_types or []}
                missing = [tenders[kind].id for kind in tenders if kind not in taken and tenders[kind].active]
                if missing:
                    await register.update(tender_types=[["link", missing]])


async def backfill_register_sold_gift_cards(env):
    """`data` id=6: a gift card sold at a register is Sold (`GiftCard.source`, added with
    the default Issued). Idempotent; a no-op on a fresh database."""
    if not await env.conn.fetchval(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = 'giftcard' AND column_name = 'pos_sale_line_id'"
    ):
        return
    await env.conn.execute(
        "UPDATE giftcard SET source = 'Sold' "
        "WHERE pos_sale_line_id IS NOT NULL AND source IS DISTINCT FROM 'Sold'"
    )
