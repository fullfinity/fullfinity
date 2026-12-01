# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.utils import get_current_user_group_identifiers
from datetime import datetime
import html


# The scoring settings, read together per company (see CrmLead._score_settings).
_SCORE_WEIGHT_KEYS = (
    "crm_score_weight_engagement",
    "crm_score_weight_quality",
    "crm_score_weight_readiness",
    "crm_score_weight_priority",
)
_SCORE_THRESHOLD_KEYS = (
    "crm_score_threshold_hot",
    "crm_score_threshold_warm",
    "crm_score_threshold_cold",
)


class CrmLead(Model):
    _verbose_name = "Lead"
    _collaborate = True
    _track = True
    _follow_fields = ["user", "contact"]  # the salesperson and the customer follow the lead
    _order_by = ["sequence ASC", "id DESC"]

    # Where the card sits in its lane. The board writes it on drop (the resequence
    # endpoint renumbers the lane 1..N in the order it shows), so a dropped card stays where
    # it was put instead of snapping back to creation order on the next read. A new record's
    # 0 sorts above every placed one: what was just created is at the top until someone
    # moves it. Not tracked: a drop renumbers every card below it, and twenty "Position
    # changed" lines in twenty change logs would record one gesture as twenty events.
    sequence = Integer(default=0, description="Position", readonly=True, track=False)
    name = Char(description="Name", max_length=200, required=True)
    active = Boolean(default=True)
    # System-maintained by activity/stage logic — not user-editable.
    date_action_last = Datetime(readonly=True)
    # Where the next step stands (Overdue / Today / Planned / none) is not stored here: it is
    # the engine-injected `next_activity_date` read against today, so it cannot go stale
    # overnight the way a stored label did. Group it with `next_activity_date:due`.

    # Stage change tracking — stamped when the stage changes, not user-editable.
    # Stamped by `update` whenever the stage actually MOVES — on the form, a board drag, the
    # API. An event's time, not a value derived from the stage: a compute would re-stamp it
    # on every write that re-sends the same stage (a form save, an import row).
    date_stage_changed = Datetime(
        description="Stage Changed Date",
        hint="Date when the stage was last changed",
        readonly=True,
    )
    # The customer's details are copied from the linked contact (compute_from_contact) and
    # typed by hand for a new customer who has no contact yet.
    email_from = Char(
        max_length=255, description="Email",
        calculate="compute_from_contact", store=True, readonly=False,
        searchable=True,
    )
    website = Char(url=True,
        max_length=255, description="Website",
        calculate="compute_from_contact", store=True, readonly=False,
    )
    job_position = Char(
        max_length=255, description="Job Position",
        calculate="compute_from_contact", store=True, readonly=False,
    )
    team = ManyToOne(
        "SalesTeam",
        related_name="leads",
        description="Team",
        on_delete="SET NULL",
        # Settled as a default so the stage default (declared after it) lands on this
        # team's own board; follows the salesperson afterwards (compute_team).
        default=lambda self: self._default_team(),
        calculate="compute_team",
        store=True,
        readonly=False,
    )

    email_cc = Char(description="Email", max_length=200)
    description = Text(description="Description")
    contact_name = Char(
        max_length=255, description="Contact Name",
        calculate="compute_from_contact", store=True, readonly=False,
        searchable=True,
    )

    contact = ManyToOne(
        "Contact",
        related_name="opportunities",
        description="Customer",
        on_delete="CASCADE",
        searchable=True,
    )
    type = Selection(
        choices=[
            "Lead",
            "Opportunity",
        ],
        # A record raised without saying what it is (a website enquiry, an import, the API)
        # lands where somebody will see it: the Leads list exists only while Use Leads is on,
        # so with it off the record is an Opportunity and goes straight onto the pipeline.
        # The Leads and Pipeline actions name their own type through the context.
        default=lambda self: self._default_type(),
        max_length=50,
        description="Type",
    )

    priority = Selection(
        choices=[
            "Very Low",
            "Low",
            "Medium",
            "High",
        ],
        default="Very Low",
        max_length=50,
        description="Priority",
    )
    stage = ManyToOne(
        "CrmStage",
        related_name="opportunities",
        description="Stage",
        default=lambda self: self.get_default_stage(),
        # A stage is workflow vocabulary, not the owner of the leads in it: deleting one
        # must never take the pipeline with it. Refused while leads remain — move them, or
        # archive the stage.
        on_delete="RESTRICT",
    )
    date_closed = Date(description="Expected Closing")

    user = ManyToOne(
        "User",
        related_name="opportunities",
        description="Salesperson",
        on_delete="SET NULL",
        default=lambda self: self._default_salesperson(),
        filter="Q(groups__identifier='core_internal')",
    )
    referred = Char(max_length=255)

    source = ManyToOne(
        "CrmSource",
        related_name="opportunities",
        description="Source",
        on_delete="SET NULL",
    )

    campaign = ManyToOne(
        "CrmCampaign",
        related_name="opportunities",
        description="Campaign",
        on_delete="SET NULL",
    )

    opportunity_amount = Monetary(
        default=0,
        description="Amount",
        hint="The deal's full value, before weighting by probability",
        currency_field="currency",
    )
    probability = Float(calculate="compute_probability", store=True, readonly=False)
    phone = Char(
        max_length=50,
        phone=True,
        calculate="compute_from_contact",
        store=True,
        readonly=False,
    )
    mobile = Char(
        max_length=50,
        phone=True,
    )
    company = ManyToOne(
        "Company",
        related_name="opportunities",
        default=lambda self: get_user_company(self),
        description="Company",
        on_delete="CASCADE",
        required=True,
    )
    street = Char(
        max_length=255, description="Street",
        calculate="compute_from_contact", store=True, readonly=False,
    )
    street2 = Char(
        max_length=255, description="Street 2",
        calculate="compute_from_contact", store=True, readonly=False,
    )
    zip = Char(
        max_length=50, description="Zip",
        calculate="compute_from_contact", store=True, readonly=False,
    )
    city = Char(
        max_length=255, description="City",
        calculate="compute_from_contact", store=True, readonly=False,
    )
    state = ManyToOne(
        "CountryState",
        related_name="opportunities",
        description="State",
        on_delete="SET NULL",
        calculate="compute_from_contact",
        store=True,
        readonly=False,
    )
    country = ManyToOne(
        "Country",
        related_name="opportunities",
        description="Country",
        on_delete="SET NULL",
        calculate="compute_from_contact",
        store=True,
        readonly=False,
    )
    date_deadline = Datetime(
        description="Deadline",
    )

    company_name = Char(
        max_length=255,
        description="Company Name",
        searchable=True,
    )

    # Who the lead is FOR, in one column. A lead carries a typed company name before anyone
    # links a record, and a linked contact after — so a list showing either one alone is blank
    # for half the pipeline. Stored, so it sorts, groups and searches like an ordinary column;
    # a computed-on-read field would have to resolve a relation per row to fill a list.
    customer_name = Char(
        max_length=255,
        description="Customer",
        calculate="compute_customer_name",
        store=True,
    )

    lost_reason = ManyToOne(
        "LostReason",
        related_name="opportunities",
        description="Lost Reason",
        on_delete="SET NULL",
    )

    tags = ManyToMany(
        "CrmTag",
        related_name="opportunities",
        through="FkCrmleadTag",
        description="Tags",
        default=lambda self: self._default_tag_commands(),
    )
    # A colour someone PUT on this lead, drawn as the pipeline card's cover band and set
    # from the card's own menu. Deliberately not derived from anything: a derived colour
    # already has an honest home (the next-step state is written in the card's activity
    # row, in words and in its own colour), and painting the same fact twice in two colour
    # languages is how the board ended up with a green band beside orange "today" text.
    cover_color = Char(max_length=7, description="Cover Color")
    contact_type = Selection(
        choices=["New Customer", "Existing Customer"],
        default="New Customer",
        max_length=50,
        description="Lead Type",
    )
    currency = ManyToOne(
        "Currency",
        related_name="opportunities",
        default=lambda self: get_user_company_currency(self),
        description="Currency",
        on_delete="SET NULL",
    )

    meetings = OneToMany(
        related_model="Meeting",
        related_name="lead",
        description="Meetings",
    )
    # Counted BY THE DATABASE — one grouped row per lead, no child rows fetched. It was a
    # per-record COUNT compute, which the lead-score compute then re-ran for the whole page
    # once per record: a 966-lead recompute issued ~933k COUNT queries and looked hung.
    meetings_count = Integer(
        default=0,
        description="Meetings Count",
        aggregate=Count("meetings"),
        store=False,
    )

    # Computed fields for analytics
    expected_revenue = Monetary(
        description="Weighted Revenue",
        hint="The deal's amount weighted by probability",
        calculate="compute_expected_revenue",
        store=True,
        currency_field="currency",
    )
    days_in_stage = Integer(
        description="Days in Stage",
        calculate="compute_days_in_stage",
        store=False,
    )
    # Blank is a fact here — nothing has been done on the lead yet — and it is not 0
    # ("worked today"), which is what an ordinary Integer would read it as.
    days_since_last_activity = Integer(
        description="Days Since Last Activity",
        calculate="compute_days_since_last_activity",
        store=False,
        nullable=True,
    )
    # Lead Scoring fields
    lead_score = Integer(
        default=0,
        description="Lead Score",
        hint="Computed score (0-100) based on engagement, quality, and readiness",
        calculate="compute_lead_score",
        store=True,
    )
    lead_score_category = Selection(
        choices=["Hot", "Warm", "Cold", "Fresh"],
        default="Fresh",
        max_length=20,
        description="Score Category",
        hint="Automatic categorization based on lead score",
        calculate="compute_lead_score_category",
        track=True,
        store=True,
    )

    @Model.calculate("company_name", "contact", "contact__name")
    async def compute_customer_name(self):
        """The typed company name wins, then the linked contact's display name.

        The two are mutually exclusive by design — switching a lead between New and Existing
        clears whichever one no longer applies — so the order only decides what a lead that
        somehow holds both shows, and there the hand-typed name is what the salesperson wrote.

        `contact__name` is a dependency as well as `contact`: depending on the relation alone
        recomputes when the LINK changes but not when the contact is RENAMED, which would leave
        every lead naming that customer showing the old label until something else touched it.
        """
        for record in self:
            if record.company_name:
                record.customer_name = record.company_name
            elif record.contact:
                # display_name is derived ("{Company}, {Contact}"), so ask for it rather than
                # reading a field that a freshly hydrated record has not filled in yet.
                await record.contact.get_display_name()
                record.customer_name = record.contact.display_name
            else:
                record.customer_name = None

    # What the lead takes from what it is linked to. Editable computes: derived on every path
    # (the form, the API, an import, the website) when the caller says nothing, kept when
    # somebody types a value, derived again when the link itself changes.

    @Model.calculate("contact")
    async def compute_from_contact(self):
        """The linked customer's details. A lead with no contact (a new customer) keeps
        whatever was typed — switching to New Customer clears them on the form."""
        await self.fetch_related("contact", "contact__state", "contact__country")
        for record in self:
            contact = record.contact
            if not contact:
                record.contact_name = record.contact_name
                record.email_from = record.email_from
                record.phone = record.phone
                record.website = record.website
                record.job_position = record.job_position
                record.street = record.street
                record.street2 = record.street2
                record.city = record.city
                record.zip = record.zip
                record.state = record.state
                record.country = record.country
                continue
            record.contact_name = contact.name
            record.email_from = contact.email
            record.phone = contact.phone
            record.website = contact.website
            record.job_position = contact.job_position
            record.street = contact.street
            record.street2 = contact.street2
            record.city = contact.city
            record.zip = contact.zip
            record.state = contact.state
            record.country = contact.country

    @Model.calculate("stage")
    async def compute_probability(self):
        """Entering a stage takes its probability — on a board drag and an API write as much
        as on the form. A probability somebody gives with the move (won is 100, lost is 0),
        or types afterwards, is theirs."""
        await self.fetch_related("stage")
        for record in self:
            record.probability = record.stage.probability if record.stage else record.probability

    @Model.calculate("user")
    async def compute_team(self):
        """The salesperson's team, when the lead has none. A team somebody chose stands when
        the salesperson changes — a rep can work a lead for another team."""
        SalesTeam = get_model("SalesTeam")
        await self.fetch_related("user", "user__in_sales_teams")
        by_user = {}
        for record in self:
            if record.team or not record.user:
                record.team = record.team
                continue
            if record.user.id not in by_user:
                by_user[record.user.id] = await SalesTeam.resolve_default(record.user)
            record.team = by_user[record.user.id]

    @Model.calculate("opportunity_amount", "probability")
    async def compute_expected_revenue(self):
        """Compute weighted revenue: probability × amount / 100"""
        for record in self:
            amount = record.opportunity_amount
            prob = record.probability
            record.expected_revenue = (amount * prob) / 100

    async def compute_days_in_stage(self):
        """Days since the stage last changed.

        Counted from UTC, because that is what the stamp holds: `date_stage_changed` and
        `created_date` are naive UTC (see the `utc_now()` writes below), and `date.today()`
        is the server's LOCAL date. Differencing the two is wrong by a day for every hour
        the two calendars disagree — east of UTC, every lead read between local midnight
        and the offset showed a day it had not spent in the stage.
        """
        for record in self:
            if record.date_stage_changed:
                stage_date = record.date_stage_changed
                if isinstance(stage_date, datetime):
                    stage_date = stage_date.date()
                delta = utc_now().date() - stage_date
                record.days_in_stage = delta.days
            else:
                # Fall back to created_date if no stage change recorded
                if record.created_date:
                    created = record.created_date
                    if isinstance(created, datetime):
                        created = created.date()
                    delta = utc_now().date() - created
                    record.days_in_stage = delta.days
                else:
                    record.days_in_stage = 0

    async def compute_days_since_last_activity(self):
        """Days since the last activity — counted from UTC, as `compute_days_in_stage` is."""
        for record in self:
            if record.date_action_last:
                last_activity = record.date_action_last
                if isinstance(last_activity, datetime):
                    last_activity = last_activity.date()
                delta = utc_now().date() - last_activity
                record.days_since_last_activity = delta.days
            else:
                record.days_since_last_activity = None

    @Model.calculate(
        "opportunity_amount",
        "probability",
        "priority",
        "meetings_count",
        "date_action_last",
        "email_from",
        "phone",
        "contact",
    )
    async def compute_lead_score(self):
        """
        Compute lead score (0-100) based on weighted factors:
        - Engagement: meetings, recent activity
        - Quality: data completeness (email, phone, contact)
        - Readiness: probability from stage
        - Priority: manual priority setting
        """
        # Each lead is scored by its OWN company's weights. A weight is a number like any
        # other: 0 switches its factor off, and only a weight nobody set takes the declared
        # default (read through get_config, which answers with it).
        weights_by_company = {}
        for company_id in {record.company_id for record in self}:
            weights_by_company[company_id] = await self._score_settings(_SCORE_WEIGHT_KEYS, company_id)

        # The sync sub-score helpers read store=False computed fields (meetings_count,
        # days_since_last_activity) and the contact relation directly. On a record that
        # wasn't loaded with those hydrated — e.g. the partial opportunity fetched inside
        # the quotation wizard — accessing an un-hydrated computed field returns a lazy
        # accessor that raises on use (RelationshipError). Hydrate them here so scoring is
        # safe from any caller.
        #
        # Hydrated ONCE for the whole recordset, never inside the loop: both calls resolve
        # against the record's PAGE, so a per-record call re-does the work for every row on
        # the page — quadratic, and a 966-lead recompute never appeared to finish.
        await self.hydrate_calculated_fields(
            only_fields={"meetings_count", "days_since_last_activity"}
        )

        for record in self:
            weights = weights_by_company[record.company_id]
            engagement_weight = weights["crm_score_weight_engagement"]
            quality_weight = weights["crm_score_weight_quality"]
            readiness_weight = weights["crm_score_weight_readiness"]
            priority_weight = weights["crm_score_weight_priority"]
            # Calculate sub-scores (0-100 each)
            engagement_score = record._calculate_engagement_score()
            quality_score = record._calculate_quality_score()
            readiness_score = record._calculate_readiness_score()
            priority_score = record._calculate_priority_score()

            # Weighted average
            total_weight = engagement_weight + quality_weight + readiness_weight + priority_weight
            if total_weight > 0:
                record.lead_score = int(
                    (
                        engagement_score * engagement_weight
                        + quality_score * quality_weight
                        + readiness_score * readiness_weight
                        + priority_score * priority_weight
                    )
                    / total_weight
                )
            else:
                record.lead_score = 0

    def _calculate_engagement_score(self):
        """Score based on meetings and recent activity (0-100)"""
        score = 0

        # Meetings boost (up to 50 points)
        meetings = self.meetings_count
        score += min(meetings * 20, 50)

        # Recent activity (up to 50 points - inverse of days since last activity). A lead
        # nobody has acted on yet has been quiet since it was created — it does not score
        # as freshly worked forever.
        days = self.days_since_last_activity
        if days is None:
            created = self.created_date
            if isinstance(created, datetime):
                created = created.date()
            days = (utc_now().date() - created).days if created else 0
        if days <= 1:
            score += 50
        elif days <= 7:
            score += 35
        elif days <= 14:
            score += 20
        elif days <= 30:
            score += 10

        return min(score, 100)

    def _calculate_quality_score(self):
        """Score based on data completeness (0-100)"""
        score = 0

        if self.email_from:
            score += 25
        if self.phone:
            score += 25
        if self.contact:
            score += 25
        if self.opportunity_amount and self.opportunity_amount > 0:
            score += 25

        return score

    def _calculate_readiness_score(self):
        """Score based on probability (0-100)"""
        prob = self.probability
        return min(int(prob), 100)

    def _calculate_priority_score(self):
        """Score based on priority selection (0-100)"""
        priority_map = {
            "Very Low": 10,
            "Low": 30,
            "Medium": 60,
            "High": 100,
        }
        return priority_map.get(self.priority, 0)

    @Model.calculate("lead_score")
    async def compute_lead_score_category(self):
        """Categorize lead based on score thresholds"""
        thresholds_by_company = {}
        for company_id in {record.company_id for record in self}:
            thresholds_by_company[company_id] = await self._score_settings(_SCORE_THRESHOLD_KEYS, company_id)

        for record in self:
            thresholds = thresholds_by_company[record.company_id]
            hot_threshold = thresholds["crm_score_threshold_hot"]
            warm_threshold = thresholds["crm_score_threshold_warm"]
            cold_threshold = thresholds["crm_score_threshold_cold"]
            score = record.lead_score
            if score >= hot_threshold:
                record.lead_score_category = "Hot"
            elif score >= warm_threshold:
                record.lead_score_category = "Warm"
            elif score >= cold_threshold:
                record.lead_score_category = "Cold"
            else:
                record.lead_score_category = "Fresh"

    async def _score_settings(cls, keys, company_id):
        """The scoring settings `keys` for one company, as get_config answers them: the
        stored value, else the field's declared default. Never `or <default>` — a stored 0
        is a deliberate answer (the factor is switched off), not a blank."""
        Configuration = get_model("Configuration")
        return {key: await Configuration.get_config(key, company_id) or 0 for key in keys}

    async def _default_type(self):
        """Lead while the Leads list is in use (Use Leads), otherwise Opportunity."""
        if await get_model("Configuration").get_config("crm_use_leads"):
            return "Lead"
        return "Opportunity"

    async def _default_tag_commands(self):
        """The configured Default Tags, linked onto every new lead and opportunity."""
        env = env_ctx.get()
        tag_ids = await get_model("Configuration").get_config("crm_default_tags", env.company_id)
        if not tag_ids:
            return []
        # A tag deleted since it was configured is skipped, not linked to nothing.
        existing = [tag.id for tag in await get_model("CrmTag").filter(id__in=list(tag_ids)).all()]
        return [["link", existing]] if existing else []

    async def get_default_stage(self):
        """The configured Default Stage when it belongs to the lead's pipeline, else the
        opening stage of the lead's own team.

        `team` is declared before `stage`, and defaults are applied in declaration order and
        written to the record as they go, so the team is settled here — given, round-robined
        in `create`, or defaulted. A configured stage is honoured only where the lead's board
        shows it (a shared stage, or one of this team's): another team's stage would put the
        lead in a column its own pipeline does not have."""
        env = env_ctx.get()
        CrmStage = get_model("CrmStage")
        configured_id = await get_model("Configuration").get_config("crm_default_stage", env.company_id)
        if configured_id:
            configured = await CrmStage.filter(id=configured_id).first()
            if configured and configured.team_id in (None, self.team_id):
                return configured
        return await CrmStage.resolve_for_team(self.team_id)

    async def _auto_assign_enabled(self):
        """Whether round-robin owns the salesperson/team instead of the creating user."""
        env = env_ctx.get()
        CompanyConfig = get_model("CompanyConfig")
        return await CompanyConfig.get_value("crm_auto_assign", env.company_id)

    def _creator_is_salesperson(self):
        """Whether the current user may own a lead they create.

        The right is the sales one, not merely `core_internal`: the default user
        template grants internal to everyone with a login, so testing for it would
        drop leads on any employee who happens to submit a form. `sales_user_group`
        is implied by sales manager and admin, so one check covers all three.

        A lead raised by anyone else — a website visitor, a backfill running with no
        real user — is deliberately left unowned here and gets its owner from the
        creating module (see the website bridge) or from auto-assign.
        """
        return "sales_user_group" in get_current_user_group_identifiers()

    async def _default_salesperson(self):
        """The creating user owns the lead they raise — unless auto-assign is on.

        With auto-assign enabled the salesperson is deliberately left blank so create()
        can hand the lead to the next member of the team: it only assigns leads that
        arrive *without* a user, so pre-filling here would make every form-created lead
        skip the round-robin and quietly defeat the setting.
        """
        if not self._creator_is_salesperson():
            return None
        if await self._auto_assign_enabled():
            return None
        return await get_current_user(self)

    async def _default_team(self):
        """The team of the lead's salesperson — the one given, else the one the lead will
        default to (`_default_salesperson`). The same tie `compute_team` draws."""
        user = self.user if self.user else await self._default_salesperson()
        if not user:
            return None
        return await get_model("SalesTeam").resolve_default(user)

    async def create(cls, records):
        """Auto-assign salesperson + team via round-robin when `crm_auto_assign` is on.

        Any lead created without a salesperson gets the next member (round-robin) of the
        relevant team: an explicitly-set team on the record → the creating user's first
        team → the first team with members. Done in create() rather than _default_get so
        the round-robin cursor advances only when a lead is *actually created* (not every
        time the new-lead form is opened) and every creation path is covered (form,
        import, API).
        """
        env = env_ctx.get()
        company_id = env.company_id  # current (default) company for its config
        CompanyConfig = get_model("CompanyConfig")
        auto_assign = await CompanyConfig.get_value("crm_auto_assign", company_id)

        if auto_assign:
            for vals in records:
                if vals.get("user"):
                    continue

                team_val = vals.get("team")
                explicit_team_id = team_val.id if isinstance(team_val, Model) else team_val
                team = await cls._resolve_auto_assign_team(env, explicit_team_id)
                if team:
                    next_user = await team.get_next_member_round_robin()
                    if next_user:
                        vals["user"] = next_user.id
                        if not vals.get("team"):
                            vals["team"] = team.id

        return await super().create(records)

    async def update(cls, records, **vals):
        """Stamp `date_stage_changed` on the leads whose stage this write MOVES — every path
        that moves a lead (the form, a board drag, Mark Won/Lost, the API) comes through
        here. A write that re-sends the stage a lead already has stamps nothing."""
        if "stage" not in vals or "date_stage_changed" in vals:
            return await super().update(records, **vals)
        new_stage = vals["stage"]
        if isinstance(new_stage, Model):
            new_stage_id = new_stage.id
        elif isinstance(new_stage, dict):
            new_stage_id = new_stage.get("id")
        else:
            new_stage_id = new_stage
        moved = [record for record in records if record.stage_id != new_stage_id]
        if moved and len(moved) == len(records):
            return await super().update(records, date_stage_changed=utc_now(), **vals)
        result = await super().update(records, **vals)
        if moved:
            await super().update(moved, date_stage_changed=utc_now())
        return result

    async def _resolve_auto_assign_team(cls, env, explicit_team_id):
        """Pick the team to round-robin a salesperson from, in priority order:

        1. the record's explicit team (respect it even if empty — an empty team just
           yields no round-robin pick),
        2. the creating user's first team that has members,
        3. the first team overall that has members.

        A team with no members can't seed an assignment, so empty teams are skipped in
        (2)/(3). Skipping them is the fix for auto-assign silently doing nothing: the old
        code grabbed the first team by id — often a memberless team — and gave up when
        round-robin returned None instead of moving on to a team that actually has reps.
        """
        SalesTeam = get_model("SalesTeam")
        if explicit_team_id:
            return await SalesTeam.filter(id=explicit_team_id).first()
        if env.user:
            await env.user.fetch_related("in_sales_teams")
            for team in (env.user.in_sales_teams or []):
                await team.fetch_related("members")
                if team.members:
                    return team
        for team in await SalesTeam.filter().order_by("id ASC").prefetch_related("members").all():
            if team.members:
                return team
        return None

    @Model.ui_effect("contact_type")
    async def on_contact_type_change(self):
        """Clear the fields that belong to the other customer mode when switching.

        Existing → New: drop the linked customer and the contact/address details that
        were mirrored from it, so the user types a fresh customer into empty fields.
        New → Existing: drop the free-text company name, since the customer will now
        come from the picked contact (its details follow it — compute_from_contact).
        """
        if self.contact_type == "New Customer":
            self.contact = None
            self.contact_name = None
            self.job_position = None
            self.email_from = None
            self.phone = None
            self.website = None
            self.street = None
            self.street2 = None
            self.city = None
            self.zip = None
            self.state = None
            self.country = None
        else:  # Existing Customer
            self.company_name = None

    async def action_lead_meetings(self):
        if self.id:
            query = f"Q(lead__id__in = {[self.id]})"
            context = {
                "default_lead": self.id,
            }
            action_id = await get_model("WindowAction").filter(identifier="meeting_action").first()
            if action_id:
                action = await get_action(action_id.id, global_filter=query, ctx=context)
                return action

    async def action_delete_lead(self):
        """Throw the lead away, from the card's own menu.

        Clicking a card opens it, so being rid of one needs a door of its own — otherwise
        the only route is to open the record and find Delete there. Distinct from Mark Lost,
        which KEEPS the lead (archived, with a reason) because a lost deal is history worth
        reporting on; this is for the ones that were never real. The button asks first.
        """
        name = self.name
        await self.delete()
        return {
            "type": "notify",
            "color": "green",
            "message": t("“{name}” has been deleted.", name=name),
        }

    async def action_mark_won(self):
        """Mark the opportunity as Won — in its team's Won stage, which must exist."""
        won_stage = await get_model("CrmStage").resolve_for_team(self.team_id, is_won=True)
        if not won_stage:
            raise UserError(t("No Won stage is available to this lead's team. Open the pipeline stages and mark one as Won."))
        await self._record_win(won_stage)

    async def _record_win(self, won_stage):
        """Record the opportunity as won. With `won_stage` it moves there; with None (a
        team whose pipeline has no Won stage, when the win comes from elsewhere — a
        confirmed order) it keeps its stage and the win is its probability."""
        if won_stage:
            self.stage = won_stage
        self.probability = 100
        self.active = True
        await self.save()

    async def merge_leads(self, other_lead_ids):
        """Merge other leads into this one.

        Reassigns the other leads' collaboration messages, activities and followers to
        this lead, fills any blank fields on this lead from them (first non-empty
        wins), then archives the merged leads. Returns this (surviving) lead.
        """
        CrmLead = get_model("CrmLead")
        Activity = get_model("Activity")
        Message = get_model("Message")

        others = [o for o in await CrmLead.filter(id__in=list(other_lead_ids)).all() if o.id != self.id]
        if not others:
            return self

        await self.fetch_related("followers")
        survivor_follower_ids = {c.id for c in (self.followers or [])}
        for other in others:
            # Activity is keyed (model, record); Message (model, document).
            # Elevated because this re-keys the whole thread onto the surviving lead — the
            # activities and messages belong to whoever scheduled or wrote them, and an
            # activity is only editable by its own assignee. Merging leads is a decision
            # about the DOCUMENT, and it must not depend on who happens to own each row
            # hanging off it; the merge itself is already gated by write access on the lead.
            with elevate():
                await Activity.filter(model="CrmLead", record=other.id).update(record=self.id)
                # The conversation moves; the change log stays on the lead it describes —
                # those entries record changes the survivor never had, and a change log is
                # kept as written (Message.update refuses to re-point one).
                await Message.filter(
                    Q(model="CrmLead") & Q(document=other.id) & Q(message_type__neq="Tracking")
                ).update(document=self.id)
            # Carry the merged lead's followers onto the survivor (the navigable M2M).
            await other.fetch_related("followers")
            new_ids = {c.id for c in (other.followers or [])} - survivor_follower_ids
            if new_ids:
                await self.update(followers=[["link", cid] for cid in new_ids])
                survivor_follower_ids |= new_ids

        # Fill blanks on the survivor from the merged leads (dict access avoids
        # dynamic getattr; these are all loaded scalar fields).
        fill_fields = [
            "email_from",
            "phone",
            "mobile",
            "contact_name",
            "company_name",
            "job_position",
            "website",
            "street",
            "street2",
            "zip",
            "city",
        ]
        vals = {}
        # `mapped` reads a field named by a VARIABLE, which plain attribute access
        # cannot. Every field above is a scalar, so it resolves without a query.
        for field in fill_fields:
            if not await self.mapped(field):
                for other in others:
                    val = await other.mapped(field)
                    if val:
                        vals[field] = val
                        break
        if vals:
            await self.update(**vals)

        for other in others:
            await other.update(active=False)
        return self

    async def action_launch_activity_plan(cls, records):
        """Open the launcher to schedule an activity plan on these leads.

        Declared over the recordset, so a toolbar click hands over every ticked row in one
        call (and the form button its one lead); the wizard schedules the plan on all of them.
        """
        return {
            "type": "wizard",
            "model": "ActivityPlanLaunchWizard",
            "title": t("Launch Activity Plan"),
            "ctx": {
                "active_model": "CrmLead",
                "active_ids": [lead.id for lead in records],
            },
        }

    async def apply_activity_plan(cls, records, plan, start_date=None):
        """Schedule every step of `plan` on each of these leads, in one write.

        Each step's activity is due `delay_days` after `start_date` (today when omitted),
        carries the step's summary (else its type's name) and notes, and is assigned by
        the step's own rule — see `ActivityPlanLine._assignee_for`. Returns the created
        Activity records.
        """
        await plan.fetch_related("lines", "lines__activity_type", "lines__user")
        steps = list(plan.lines or [])
        if not steps:
            raise UserError(
                t("The plan “{plan}” has no steps yet. Add its activities before launching it.", plan=plan.name)
            )

        env = env_ctx.get()
        launching_user = env.user if env else None
        start = start_date or await company_today()
        # Re-read the selection with each lead's salesperson in one query.
        leads = await cls.filter(id__in=[lead.id for lead in records]).prefetch_related("user").all()

        vals_list = []
        for lead in leads:
            for step in steps:
                assignee = step._assignee_for(lead.user, launching_user)
                if not assignee:
                    raise UserError(
                        t("Assign a salesperson to “{lead}” before launching an activity plan on it.", lead=lead.name)
                    )
                vals_list.append(
                    {
                        "name": step.summary or step.activity_type.name,
                        "description": step.note,
                        "activity_type": step.activity_type,
                        "model": "CrmLead",
                        "record": lead.id,
                        "deadline": step._due_date(start),
                        "assigned_to": assignee,
                    }
                )
        return await get_model("Activity").create(vals_list)

    async def action_mark_lost(self, context=None):
        """
        Mark the opportunity as Lost.
        If crm_lost_reason_required is enabled and no reason is set,
        opens a wizard to collect the reason.
        Context can contain 'lost_reason_id' to set the reason.
        """
        # Check if lost reason is required
        env = env_ctx.get()
        company_id = env.company_id  # current (default) company for its config
        CompanyConfig = get_model("CompanyConfig")
        lost_reason_required = await CompanyConfig.get_value("crm_lost_reason_required", company_id)

        # Get lost_reason from context if provided
        ctx = context or self.ctx
        lost_reason_id = ctx.get("lost_reason_id")

        if lost_reason_id:
            self.lost_reason = lost_reason_id

        # If lost reason is required but not set, open wizard to collect it
        if lost_reason_required and not self.lost_reason and not lost_reason_id:
            return {
                "type": "wizard",
                "model": "MarkLostWizard",
                "title": t("Mark as Lost"),
                "ctx": {
                    "active_model": "CrmLead",
                    "active_ids": [self.id],
                },
            }

        lost_stage = await get_model("CrmStage").resolve_for_team(self.team_id, is_lost=True)
        if not lost_stage:
            raise UserError(t("No Lost stage is available to this lead's team. Open the pipeline stages and mark one as Lost."))
        self.stage = lost_stage
        self.probability = 0
        self.active = False
        await self.save()

    async def action_convert_to_opportunity(self, context=None):
        """
        Convert a Lead to an Opportunity.
        Context can contain:
        - 'user_id': Salesperson to assign
        - 'team_id': Sales team to assign
        - 'create_contact': If True, create a Contact from lead data
        """
        if self.type == "Opportunity":
            raise UserError(t("This record is already an Opportunity."))

        ctx = context or self.ctx

        # Optionally create contact from lead data
        if ctx.get("create_contact") and not self.contact and self.contact_name:
            Contact = get_model("Contact")
            new_contact = await Contact.create(
                name=self.contact_name,
                email=self.email_from,
                phone=self.phone or self.mobile,
                website=self.website,
                street=self.street,
                street2=self.street2,
                city=self.city,
                zip=self.zip,
                state=self.state.id if self.state else None,
                country=self.country.id if self.country else None,
                is_customer=True,
                company=self.company.id if self.company else None,
            )
            self.contact = new_contact.id
            self.contact_type = "Existing Customer"

        # Assign salesperson/team if provided
        if ctx.get("user_id"):
            self.user = ctx["user_id"]
        if ctx.get("team_id"):
            self.team = ctx["team_id"]

        # Convert to opportunity
        self.type = "Opportunity"
        if not self.stage:
            self.stage = await self.get_default_stage()
        await self.save()

        return {
            "type": "notify",
            "color": "green",
            "message": t("Lead converted to Opportunity successfully."),
        }

    async def check_duplicates(self):
        """
        Check for duplicate leads based on email, phone, or company name.
        Returns a list of potential duplicate records.
        """
        if not self.id:
            return []

        CrmLead = get_model("CrmLead")
        duplicates = []

        # Build OR conditions for potential duplicates
        conditions = []

        if self.email_from:
            email_matches = await CrmLead.filter(email_from=self.email_from, id__neq=self.id).all()
            for match in email_matches:
                duplicates.append(
                    {
                        "id": match.id,
                        "name": match.name,
                        "match_field": "email",
                        "match_value": self.email_from,
                    }
                )

        if self.phone:
            phone_matches = await CrmLead.filter(phone=self.phone, id__neq=self.id).all()
            for match in phone_matches:
                if not any(d["id"] == match.id for d in duplicates):
                    duplicates.append(
                        {
                            "id": match.id,
                            "name": match.name,
                            "match_field": "phone",
                            "match_value": self.phone,
                        }
                    )

        if self.company_name:
            company_matches = await CrmLead.filter(company_name=self.company_name, id__neq=self.id).all()
            for match in company_matches:
                if not any(d["id"] == match.id for d in duplicates):
                    duplicates.append(
                        {
                            "id": match.id,
                            "name": match.name,
                            "match_field": "company",
                            "match_value": self.company_name,
                        }
                    )

        return duplicates

    @Model.validate("email_from", "phone", "contact_name")
    async def warn_duplicates(self):
        """Warn about potential duplicates when saving"""
        if not self.id:
            return  # Skip on create, only check on update

        duplicates = await self.check_duplicates()
        if duplicates:
            # Log warning but don't block save
            import logging

            logger = logging.getLogger(__name__)
            dup_names = ", ".join([d["name"] for d in duplicates[:3]])
            logger.warning(f"Potential duplicates found for lead '{self.name}': {dup_names}")


class LostReason(Model):
    _verbose_name = "Lost Reason"
    name = Char(max_length=50, required=True, translate=True)


class MarkLostWizard(Model):
    """Wizard for marking leads/opportunities as lost with a reason."""

    _transient = True
    _verbose_name = "Mark Lost"

    lost_reason = ManyToOne(
        "LostReason",
        related_name="mark_lost_wizards",
        required=True,
        description="Lost Reason",
        on_delete="CASCADE",
    )
    notes = Text(description="Additional Notes")

    async def action_confirm(self):
        """Apply the lost reason to the lead and mark it as lost."""
        ctx = self.ctx
        active_ids = ctx.get("active_ids", [])

        if not active_ids:
            raise UserError(t("No lead selected."))

        CrmLead = get_model("CrmLead")
        CrmStage = get_model("CrmStage")

        marked = 0
        for lead_id in active_ids:
            lead = await CrmLead.filter(id=lead_id).first()
            if lead:
                # Each lead's own team's Lost stage (or a shared one) — see resolve_for_team.
                lost_stage = await CrmStage.resolve_for_team(lead.team_id, is_lost=True)
                if not lost_stage:
                    raise UserError(
                        t("No Lost stage is available to this lead's team. Open the pipeline stages and mark one as Lost.")
                    )
                lead.lost_reason = self.lost_reason
                lead.stage = lost_stage
                lead.probability = 0
                lead.active = False
                await lead.save()
                await self._log_lost_note(lead)
                marked += 1

        return {
            "type": "close",
            "reload": True,
            "notify": t_plural("Lead marked as lost.", "Leads marked as lost.", count=marked),
        }

    async def _log_lost_note(self, lead):
        """Keep what the user wrote about the loss on the deal's own thread — the wizard is
        transient, so a note left only on it is gone the moment it closes."""
        if not (self.notes or "").strip():
            return
        env = env_ctx.get()
        author = env.user.contact_id if env.user else None
        await self.fetch_related("lost_reason")
        await get_model("Message").create_message(
            body=html.escape(self.notes.strip()).replace("\n", "<br>"),
            subject=t("Marked as lost: {reason}", reason=self.lost_reason.name),
            author=author,
            message_type="Note",
            model="CrmLead",
            document=lead.id,
            contacts=[],
            attachments=[],
        )


class CrmSource(Model):
    _verbose_name = "Crm Source"
    name = Char(max_length=50, required=True)


class CrmCampaign(Model):
    _verbose_name = "Crm Campaign"
    name = Char(max_length=50, required=True)


class CrmTag(Model):
    _verbose_name = "Crm Tag"
    name = Char(max_length=50, required=True)
    color = Char(max_length=7, description="Tag Color", hint="A swatch from the tag palette.")


class FkCrmleadTag(Model):
    crm_lead = ManyToOne(
        "CrmLead",
        related_name="lead_tags",
        description="Lead",
        index=True,
        on_delete="CASCADE",
    )
    crm_tag = ManyToOne(
        "CrmTag",
        related_name="tag_leads",
        description="Tag",
        index=True,
        on_delete="CASCADE",
    )
