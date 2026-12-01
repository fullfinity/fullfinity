# SPDX-License-Identifier: Apache-2.0
"""Time Off data migrations — hooks referenced by this module's schema-change ledger
(schema_changes.yaml). Each hook takes ``env`` and is a no-op where it doesn't apply, so it
replays safely once per database via the id clock."""

import logging

logger = logging.getLogger(__name__)

# The annual-leave types we ship (the country packs' statutory annual leave, and the demo's).
# They are accumulating paid leave, so their untaken balance is owed.
SHIPPED_ANNUAL_LEAVE = (
    "l10n_ae_leave_annual",
    "l10n_sa_leave_annual",
    "l10n_bh_leave_annual",
    "demo_hr_timeoff_type_annual",
)


async def flag_shipped_annual_leave_as_liability(env):
    """Mark the annual-leave types we shipped as accruing a liability.

    The flag is new, so every existing row backfilled to False — and those seeds are
    `apply_once`, so correcting the data files reaches only NEW databases. Nobody can have
    chosen False deliberately on a field that did not exist, so the shipped annual-leave
    types are set here. Types the customer created themselves are theirs to decide.
    """
    TimeOffType = env.model_cache.get("TimeOffType")
    if TimeOffType is None:
        return
    types = await TimeOffType.filter(
        identifier__in=list(SHIPPED_ANNUAL_LEAVE), is_paid=True, accrue_liability=False
    ).include_archived().all()
    if types:
        await TimeOffType.update(types, accrue_liability=True)
        logger.info("Flagged %s shipped annual-leave type(s) as accruing a liability.", len(types))


# The types that already stood in for one of the standard types hr_timeoff now ships: each
# country pack's statutory annual leave, and the demo's three. Before the standard types
# shipped, these were simply "the" Annual/Sick/Unpaid of the database.
SHIPPED_REPLACEMENTS = {
    "l10n_ae_leave_annual": "hr_timeoff_type_annual",
    "l10n_sa_leave_annual": "hr_timeoff_type_annual",
    "l10n_bh_leave_annual": "hr_timeoff_type_annual",
    "demo_hr_timeoff_type_annual": "hr_timeoff_type_annual",
    "demo_hr_timeoff_type_sick": "hr_timeoff_type_sick",
    "demo_hr_timeoff_type_unpaid": "hr_timeoff_type_unpaid",
}


async def ship_standard_time_off_types(env):
    """Give an existing database the standard time off types without doubling any up.

    A fresh install loads `data/time_off_types.yaml`, and every pack/demo type that replaces
    one of them archives it as it is created. An existing database runs this hook BEFORE its
    data files are re-imported, while its pack and demo types already exist — they are
    `apply_once`, so they are never created again and never get to archive anything. So the
    standard types are created here, through the loader and from the same file (one
    definition of them); the existing types are linked to what they replace; and a replaced
    type nothing has been booked against is archived. The re-import that follows finds the
    standard types present and leaves them alone.

    A database with no pack and no demo simply gains Annual (accruing a liability), Sick and
    Unpaid — which is the point: until now it had no accruing type at all.
    """
    import os

    TimeOffType = env.model_cache.get("TimeOffType")
    Module = env.model_cache.get("Module")
    if TimeOffType is None or Module is None:
        return
    module = await Module.filter(identifier="hr_timeoff").first()
    if module is None:
        return
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "time_off_types.yaml")
    await module.import_view(path, set())

    standard = {
        t.identifier: t
        for t in await TimeOffType.filter(
            identifier__in=sorted(set(SHIPPED_REPLACEMENTS.values()))
        ).include_archived().all()
    }
    replacing = await TimeOffType.filter(
        identifier__in=list(SHIPPED_REPLACEMENTS), replaces__isnull=True
    ).include_archived().all()
    linked = []
    for leave_type in replacing:
        target = standard.get(SHIPPED_REPLACEMENTS[leave_type.identifier])
        if target is None:
            continue
        await TimeOffType.update([leave_type], replaces=target.id)
        linked.append(leave_type.id)
    if linked:
        fresh = await TimeOffType.filter(id__in=linked).include_archived().all()
        retired = await TimeOffType._retire_replaced(fresh)
        logger.info(
            "Linked %s shipped time off type(s) to the standard types they replace; archived %s unused.",
            len(linked), len(retired),
        )
