from fullfinity.engine.base import *


async def post_update():
    """Backfill the kanban `fold` default onto existing Won/Lost stages.

    The Won/Lost seed stages ship with `fold: true`, but they use
    `apply_once: true`, so databases created before the `fold` field existed
    never received the value. Backfill it exactly once (guarded by a param) so
    we don't re-fold a stage a user has deliberately unfolded on later updates.
    """
    from fullfinity.engine.middleware import get_param, set_param

    if await get_param("crm_stage_fold_backfilled") == "true":
        return

    CrmStage = get_model("CrmStage")
    stages = await CrmStage.filter(Q(is_won=True) | Q(is_lost=True)).all()
    for stage in stages:
        if not stage.fold:
            await stage.update(fold=True)

    await set_param("crm_stage_fold_backfilled", "true")
