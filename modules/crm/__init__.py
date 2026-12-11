# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


async def post_install():
    """Back-date demo leads/opportunities so the pipeline shows a real trend over time.

    ``created_date`` is stamped to ``now()`` on create and can't be set from seed YAML, so a
    fresh demo DB would otherwise pile every lead onto install-day — flattening every
    created-over-time / won-lost-over-time report. Here we spread the demo leads across the
    trailing year by stage: won/lost deals were created (and closed) months ago; active
    proposal/negotiation deals are weeks old with a near-future expected close; fresh leads
    are days old. Anchored to the install date and guarded by a param so it runs exactly once.
    """
    from datetime import datetime, timezone, timedelta
    from fullfinity.engine.middleware import get_param, set_param

    try:
        if await get_param("demo") != "true":
            return
    except Exception:
        return
    # The demo shows the whole CRM, leads included: with Use Leads off its lead records sit
    # behind a menu nobody sees. Set only while unset — a choice made since is kept. Stored
    # as the Settings form stores a Boolean ("true").
    if await get_param("crm_use_leads") is None:  # raw-param: "never stored", not the setting's value
        await set_param("crm_use_leads", "true")
    if await get_param("crm_demo_backdated") == "true":
        return

    CrmLead = get_model("CrmLead")
    leads = (
        await CrmLead.filter(identifier__startswith="demo_")
        .prefetch_related("stage")
        .order_by("id ASC")
        .all()
    )
    if not leads:
        await set_param("crm_demo_backdated", "true")
        return

    now = datetime.now(timezone.utc)

    # Per-stage spread. created_base/step back-date creation. closed_after = days from creation
    # to the recorded close (won/lost). expect_base/expect_step STAGGER each open opportunity's
    # Expected Closing across the future (idx-indexed) so the pipeline-by-close-date forecast
    # shows a real distribution instead of every deal in a stage sharing one close date — later
    # stages close sooner, earlier stages further out.
    plan = {
        "crm_stage_won": {"created_base": 330, "step": 55, "closed_after": 55},
        "crm_stage_lost": {"created_base": 300, "step": 65, "closed_after": 40},
        "crm_stage_negotiation": {"created_base": 90, "step": 12, "expect_base": 4, "expect_step": 6},
        "crm_stage_proposal": {"created_base": 70, "step": 11, "expect_base": 12, "expect_step": 8},
        "crm_stage_qualified": {"created_base": 110, "step": 15, "expect_base": 24, "expect_step": 12},
        "crm_stage_new": {"created_base": 40, "step": 5, "expect_base": 45, "expect_step": 16},
    }

    buckets: dict[str, list] = {}
    for lead in leads:
        key = lead.stage.identifier if lead.stage else "crm_stage_new"
        buckets.setdefault(key, []).append(lead)

    for key, bucket in buckets.items():
        cfg = plan.get(key, plan["crm_stage_new"])
        for idx, lead in enumerate(bucket):
            created_days = max(1, cfg["created_base"] - idx * cfg["step"])
            created_dt = now - timedelta(days=created_days)
            vals = {"created_date": created_dt}

            if "closed_after" in cfg:  # won / lost — closed in the past
                closed_dt = created_dt + timedelta(days=cfg["closed_after"])
                if closed_dt > now:
                    closed_dt = now - timedelta(days=5)
                vals["date_stage_changed"] = closed_dt
                vals["date_closed"] = closed_dt.date()
            else:  # active / fresh — stage last touched shortly after creation
                touched = created_dt + timedelta(days=min(7, created_days // 2))
                vals["date_stage_changed"] = touched
                # Every open OPPORTUNITY gets a staggered future Expected Closing; unqualified
                # leads don't carry a forecast close date.
                if "expect_base" in cfg and lead.type == "Opportunity":
                    expect_days = cfg["expect_base"] + idx * cfg["expect_step"]
                    vals["date_closed"] = (now + timedelta(days=expect_days)).date()

            await lead.update(**vals)

    await set_param("crm_demo_backdated", "true")

    # Give the CRM demo a real sales team. Standalone CRM ships with only system users, so
    # opportunities have no owner — empty avatars, an empty "My Focus", and nothing to assign
    # activities to. Seed a few salespeople, hand them the opportunities, and hang a realistic
    # spread of next-step activities off them so the pipeline shows a genuine mix of health
    # states (overdue / due-today / scheduled / none) instead of a uniform "no next step" wall.
    if await get_param("crm_demo_activities_seeded") != "true":
        User = get_model("User")
        Group = get_model("Group")
        Company = get_model("Company")
        Activity = get_model("Activity")
        ActivityType = get_model("ActivityType")

        company = await Company.filter().order_by("id ASC").first()
        internal = await Group.filter(identifier="core_internal").first()

        # Sales team. Keep the real users already on the DB — crucially the admin the DB
        # creator logs in as (identifier "admin_user", created right after core installs and
        # before this app does) — and top up with seeded salespeople so the team looks real.
        # The earlier bug overwrote the pool, dropping the admin, which left My Focus empty.
        # People only — a service account holds keys, not a pipeline.
        existing = await User.filter(
            active=True, id__gt=4, service_account=False
        ).order_by("id ASC").all()
        admin = next((u for u in existing if u.identifier == "admin_user"), None)
        salespeople = [u for u in existing if not admin or u.id != admin.id]
        if len(salespeople) < 3:
            seller_vals = []
            for nm in ["Ava Bennett", "Marcus Cole", "Priya Nair", "Diego Ramirez"]:
                first, last = nm.split()
                vals = {"name": nm, "email": f"{first.lower()}.{last.lower()}@demo.crm"}
                if company:
                    vals["default_company"] = company.id
                if internal:
                    vals["groups"] = [["link", internal.id]]
                seller_vals.append(vals)
            salespeople = list(salespeople) + list(await User.create(seller_vals))
        salesperson_ids = [u.id for u in salespeople]

        # Put the admin (and the sellers who own these deals) onto a real sales team, with the
        # admin leading it. Without this the person who created the DB belongs to NO team, so
        # their My Team pipeline, team-scoped lead routing, and the team defaulted onto a new
        # lead from its owner all come up empty on first login — even though the demo ships teams.
        # Reuse the first seeded team (top up its membership) or create one if none shipped.
        SalesTeam = get_model("SalesTeam")
        team = await SalesTeam.filter().order_by("id ASC").first()
        if team is None:
            team_vals = {"name": "Sales"}
            if company:
                team_vals["company"] = company.id
            team = (await SalesTeam.create(team_vals))[0]
        member_ids = list(dict.fromkeys(([admin.id] if admin else []) + salesperson_ids))
        team_updates = {"members": [["link", mid] for mid in member_ids]}
        if admin:
            team_updates["team_leader"] = admin.id
        await team.update(**team_updates)

        # The company currency for the deals (an opportunity should always carry one, or its
        # amount can't format with a symbol). Fall back to the first active currency.
        Currency = get_model("Currency")
        currency_id = company.currency_id if company else None
        if not currency_id:
            fallback_currency = await Currency.filter(active=True).order_by("id ASC").first()
            currency_id = fallback_currency.id if fallback_currency else None

        # (days from today, type, title); None = deliberately no next step (a deal to schedule).
        slots = [
            (-3, "activity_call", "Follow up on the proposal"),
            (0, "activity_call", "Call to move the deal forward"),
            (5, "activity_meeting", "Discovery / needs-analysis meeting"),
            (None, None, None),
        ]
        open_stages = {"crm_stage_new", "crm_stage_qualified", "crm_stage_proposal", "crm_stage_negotiation"}
        opps = [l for l in leads if l.type == "Opportunity"]
        open_leads = [l for l in opps if l.stage and l.stage.identifier in open_stages]

        # Owner + next-step plan. The admin (whoever created the DB) gets a HERO slice — one
        # open deal in each activity state — so their My Focus lands populated with the full
        # overdue / today / scheduled / no-next-step mix on first login. The rest of the deals
        # spread across the sales team.
        owner_of = {}
        slot_of = {}
        hero = open_leads[:4] if admin else []
        for i, lead in enumerate(hero):
            owner_of[lead.id] = admin.id
            slot_of[lead.id] = slots[i]
        for i, lead in enumerate(open_leads[len(hero):]):
            owner_of[lead.id] = salesperson_ids[i % len(salesperson_ids)]
            slot_of[lead.id] = slots[i % len(slots)]
        for i, lead in enumerate([l for l in opps if l.id not in owner_of]):
            owner_of[lead.id] = salesperson_ids[i % len(salesperson_ids)]

        # Apply owner (unless the deal already has one) + currency.
        for lead in opps:
            vals = {}
            if not lead.user_id:
                vals["user"] = owner_of[lead.id]
            if currency_id and not lead.currency_id:
                vals["currency"] = currency_id
            if vals:
                await lead.update(**vals)

        # Create the planned next-step activities, assigned to each deal's owner.
        types = {
            t.identifier: t
            for t in await ActivityType.filter(
                identifier__in=["activity_call", "activity_meeting", "activity_to_do"]
            ).all()
        }
        activity_vals = []
        for lead in open_leads:
            offset, type_id, title = slot_of.get(lead.id, (None, None, None))
            if offset is None or type_id not in types:
                continue
            activity_vals.append(
                {
                    "name": title,
                    "activity_type": types[type_id].id,
                    "deadline": (now + timedelta(days=offset)).date(),
                    "model": "CrmLead",
                    "record": lead.id,
                    "assigned_to": lead.user_id or owner_of[lead.id],
                }
            )
        if activity_vals:
            await Activity.create(activity_vals)
        await set_param("crm_demo_activities_seeded", "true")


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
