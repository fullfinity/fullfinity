from fullfinity.engine.base import *
from fullfinity.engine.core.models.action_builder import get_action
from datetime import date, datetime, timedelta


class CrmLead(Model):
    _verbose_name = "Lead"
    _collaborate = True
    _track = True
    _collaborate_contact = ["contact", "email_from"]  # ManyToOne or Char email field

    name = Char(description="Name", max_length=200, required=True)
    active = Boolean(default=True)
    date_action_last = Datetime()
    activity_status = Selection(
        choices=["None", "Planned", "Today", "Overdue"],
        default="None",
        description="Activity Status",
    )

    # Stage change tracking
    date_stage_changed = Datetime(
        description="Stage Changed Date",
        hint="Date when the stage was last changed",
    )
    email_from = Char(max_length=255, description="Email")
    website = Char(max_length=255, description="Website")
    job_position = Char(max_length=255, description="Job Position")
    team = ManyToOne(
        "SalesTeam",
        related_name="leads",
        description="Team",
        on_delete="SET NULL",
    )

    email_cc = Char(description="Email", max_length=200)
    description = Text(description="Description")
    contact_name = Char(max_length=255, description="Contact Name")

    contact = ManyToOne(
        "Contact",
        related_name="opportunities",
        description="Customer",
        on_delete="CASCADE",
    )
    type = Selection(
        choices=[
            "Lead",
            "Opportunity",
        ],
        default="Lead",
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
        on_delete="CASCADE",
    )
    date_closed = Date(description="Expected Closing")

    user = ManyToOne(
        "User",
        related_name="opportunities",
        description="Salesperson",
        on_delete="SET NULL",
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

    opportunity_amount = Monetary(default=0, currency_field="currency")
    probability = Float()
    phone = Char(
        max_length=50,
    )
    mobile = Char(
        max_length=50,
    )
    company = ManyToOne(
        "Company",
        related_name="opportunities",
        default=lambda self: get_user_company(self),
        description="Company",
        on_delete="CASCADE",
    )
    street = Char(max_length=255, description="Street")
    street2 = Char(max_length=255, description="Street 2")
    zip = Char(max_length=50, description="Zip")
    city = Char(max_length=255, description="City")
    state = ManyToOne(
        "CountryState",
        related_name="opportunities",
        description="State",
        on_delete="SET NULL",
    )
    country = ManyToOne(
        "Country",
        related_name="opportunities",
        description="Country",
        on_delete="SET NULL",
    )
    date_deadline = Datetime(
        description="Deadline",
    )

    company_name = Char(
        max_length=255,
        description="Company Name",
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
    )
    contact_type = Selection(
        choices=["New Customer", "Existing Customer"],
        default="New Customer",
        max_length=50,
        description="Lead Type",
    )
    currency = ManyToOne(
        "Currency",
        related_name="opportunities",
        default=lambda self: self.get_company_currency(),
        description="Currency",
        on_delete="SET NULL",
    )

    meetings = OneToMany(
        related_model="Meeting",
        related_name="lead",
        description="Meetings",
    )
    meetings_count = Integer(description="Meetings Count", calculate="get_meetings_count", store=False)

    # Computed fields for analytics
    expected_revenue = Monetary(
        description="Expected Revenue",
        hint="Weighted revenue based on probability",
        calculate="compute_expected_revenue",
        store=True,
        currency_field="currency",
    )
    days_in_stage = Integer(
        description="Days in Stage",
        calculate="compute_days_in_stage",
        store=False,
    )
    days_since_last_activity = Integer(
        description="Days Since Last Activity",
        calculate="compute_days_since_last_activity",
        store=False,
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
        store=True,
    )

    @Model.calculate("opportunity_amount", "probability")
    async def compute_expected_revenue(self):
        """Compute weighted revenue: probability × amount / 100"""
        for record in self:
            amount = record.opportunity_amount or 0
            prob = record.probability or 0
            record.expected_revenue = (amount * prob) / 100

    async def compute_days_in_stage(self):
        """Compute days since stage was last changed"""
        if self.date_stage_changed:
            stage_date = self.date_stage_changed
            if isinstance(stage_date, datetime):
                stage_date = stage_date.date()
            delta = date.today() - stage_date
            self.days_in_stage = delta.days
        else:
            # Fall back to created_date if no stage change recorded
            if self.created_date:
                created = self.created_date
                if isinstance(created, datetime):
                    created = created.date()
                delta = date.today() - created
                self.days_in_stage = delta.days
            else:
                self.days_in_stage = 0

    async def compute_days_since_last_activity(self):
        """Compute days since last activity on this lead"""
        if self.date_action_last:
            last_activity = self.date_action_last
            if isinstance(last_activity, datetime):
                last_activity = last_activity.date()
            delta = date.today() - last_activity
            self.days_since_last_activity = delta.days
        else:
            self.days_since_last_activity = None

    @Model.calculate(
        "opportunity_amount",
        "probability",
        "priority",
        "meetings_count",
        "days_since_last_activity",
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
        # Get scoring weights from company config (batch query for performance)
        env = env_ctx.get()
        company_ids = env.active_company_ids
        company_id = company_ids[0] if company_ids else None
        CompanyConfig = get_model("CompanyConfig")

        # Get all weights in a single batch query
        config_keys = [
            "crm_score_weight_engagement",
            "crm_score_weight_quality",
            "crm_score_weight_readiness",
            "crm_score_weight_priority",
        ]
        config_values = await CompanyConfig.get_values_batch(config_keys, company_id)

        engagement_weight = config_values.get("crm_score_weight_engagement") or 25
        quality_weight = config_values.get("crm_score_weight_quality") or 25
        readiness_weight = config_values.get("crm_score_weight_readiness") or 25
        priority_weight = config_values.get("crm_score_weight_priority") or 25

        for record in self:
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
        meetings = self.meetings_count or 0
        score += min(meetings * 20, 50)

        # Recent activity (up to 50 points - inverse of days since last activity)
        days = self.days_since_last_activity
        if days is None or days <= 1:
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
        prob = self.probability or 0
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
        env = env_ctx.get()
        company_ids = env.active_company_ids
        company_id = company_ids[0] if company_ids else None
        CompanyConfig = get_model("CompanyConfig")

        # Get all thresholds in a single batch query
        config_keys = [
            "crm_score_threshold_hot",
            "crm_score_threshold_warm",
            "crm_score_threshold_cold",
        ]
        config_values = await CompanyConfig.get_values_batch(config_keys, company_id)

        hot_threshold = config_values.get("crm_score_threshold_hot") or 75
        warm_threshold = config_values.get("crm_score_threshold_warm") or 50
        cold_threshold = config_values.get("crm_score_threshold_cold") or 25

        for record in self:
            score = record.lead_score or 0
            if score >= hot_threshold:
                record.lead_score_category = "Hot"
            elif score >= warm_threshold:
                record.lead_score_category = "Warm"
            elif score >= cold_threshold:
                record.lead_score_category = "Cold"
            else:
                record.lead_score_category = "Fresh"

    async def get_default_stage(self):
        first_stage = await get_model("CrmStage").filter().order_by("sequence ASC").first()
        return first_stage

    async def _default_get(cls, context=None):
        """
        Override default_get to handle auto-assignment when crm_auto_assign is enabled.
        """
        defaults = await super()._default_get(context)

        # Check if auto-assignment is enabled
        env = env_ctx.get()
        company_ids = env.active_company_ids
        company_id = company_ids[0] if company_ids else None
        CompanyConfig = get_model("CompanyConfig")
        auto_assign = await CompanyConfig.get_value("crm_auto_assign", company_id)

        if auto_assign and not defaults.get("user"):
            # Get user's default team or first available team
            user = env.user
            if user:
                # Try to get user's teams
                await user.fetch_related("in_sales_teams")
                teams = user.in_sales_teams
                team = teams[0] if teams else None

                if not team:
                    # Fall back to first team with members
                    SalesTeam = get_model("SalesTeam")
                    team = await SalesTeam.filter().prefetch_related("members").first()

                if team:
                    # Use round-robin to get next member
                    next_user = await team.get_next_member_round_robin()
                    if next_user:
                        defaults["user"] = next_user.id
                        defaults["team"] = team.id

        return defaults

    @Model.ui_effect("stage")
    async def on_stage_change(self):
        """Update probability based on stage's default probability and track stage change"""
        if self.stage:
            await self.fetch_related("stage")
            if self.stage and self.stage.probability is not None:
                self.probability = self.stage.probability
            # Track when stage changed
            self.date_stage_changed = datetime.now()

    @Model.ui_effect("contact")
    async def on_contact_change(self):
        """Populate address and contact fields from selected contact"""
        if self.contact:
            await self.fetch_related("contact", "contact__state", "contact__country")
            contact = self.contact
            self.contact_name = contact.name
            self.email_from = contact.email
            self.phone = contact.phone
            self.website = contact.website
            self.job_position = contact.job_position
            self.street = contact.street
            self.street2 = contact.street2
            self.city = contact.city
            self.zip = contact.zip
            self.state = contact.state
            self.country = contact.country

    async def get_company_currency(self):
        user_obj = (
            await get_model("User")
            .filter(id=env_ctx.get().user_id)
            .prefetch_related("default_company", "default_company__currency")
            .first()
        )
        if user_obj:
            return user_obj.default_company.currency

    async def get_meetings_count(self):
        """Get count of meetings using efficient COUNT query instead of fetching all records."""
        if self.id:
            Meeting = get_model("Meeting")
            self.meetings_count = await Meeting.filter(lead__id__eq=self.id).count()
        else:
            self.meetings_count = 0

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

    async def action_mark_won(self):
        """Mark the opportunity as Won"""
        won_stage = await get_model("CrmStage").filter(is_won=True).first()
        if won_stage:
            self.stage = won_stage
            self.probability = 100
            self.active = True
            self.date_stage_changed = datetime.now()
            await self.save()

    async def merge_leads(self, other_lead_ids):
        """Merge other leads into this one.

        Reassigns the other leads' chatter messages, activities and followers to
        this lead, fills any blank fields on this lead from them (first non-empty
        wins), then archives the merged leads. Returns this (surviving) lead.
        """
        CrmLead = get_model("CrmLead")
        Activity = get_model("Activity")
        Message = get_model("Message")
        Followers = get_model("Followers")

        others = [o for o in await CrmLead.filter(id__in=list(other_lead_ids)).all() if o.id != self.id]
        if not others:
            return self

        for other in others:
            # Activity is keyed (model, record); Message/Followers (model, document).
            await Activity.filter(model="CrmLead", record=other.id).update(record=self.id)
            await Message.filter(model="CrmLead", document=other.id).update(document=self.id)
            await Followers.filter(model="CrmLead", document=other.id).update(document=self.id)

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
        for field in fill_fields:
            if not self._data.get(field):
                for other in others:
                    val = other._data.get(field)
                    if val:
                        vals[field] = val
                        break
        if vals:
            await self.update(**vals)

        for other in others:
            await other.update(active=False)
        return self

    async def apply_activity_plan(self, plan):
        """Create activities on this lead from an activity plan's steps.

        Each step's activity is due `delay_days` from today and assigned to the
        lead's salesperson. Returns the created Activity records.
        """
        Activity = get_model("Activity")
        await plan.fetch_related("lines", "lines__activity_type")

        # Activities require an assignee: the lead's salesperson, else the current user.
        env = env_ctx.get()
        await self.fetch_related("user")
        assignee = self.user or (env.user if env else None)
        if not assignee:
            raise UserError("Assign a salesperson to the lead before applying an activity plan.")

        created = []
        for line in plan.lines or []:
            due = date.today() + timedelta(days=line.delay_days or 0)
            title = line.summary or (line.activity_type.name if line.activity_type else "Activity")
            activity = await Activity.create(
                name=title,
                activity_type=line.activity_type,
                model="CrmLead",
                record=self.id,
                deadline=due,
                assigned_to=assignee,
            )
            created.append(activity)
        return created

    async def action_mark_lost(self, context=None):
        """
        Mark the opportunity as Lost.
        If crm_lost_reason_required is enabled and no reason is set,
        opens a wizard to collect the reason.
        Context can contain 'lost_reason_id' to set the reason.
        """
        # Check if lost reason is required
        env = env_ctx.get()
        company_ids = env.active_company_ids
        company_id = company_ids[0] if company_ids else None
        CompanyConfig = get_model("CompanyConfig")
        lost_reason_required = await CompanyConfig.get_value("crm_lost_reason_required", company_id)

        # Get lost_reason from context if provided
        ctx = context or self._ctx or {}
        lost_reason_id = ctx.get("lost_reason_id")

        if lost_reason_id:
            self.lost_reason = lost_reason_id

        # If lost reason is required but not set, open wizard to collect it
        if lost_reason_required and not self.lost_reason and not lost_reason_id:
            return {
                "type": "wizard",
                "model": "MarkLostWizard",
                "title": "Mark as Lost",
                "ctx": {
                    "active_model": "CrmLead",
                    "active_ids": [self.id],
                },
            }

        lost_stage = await get_model("CrmStage").filter(is_lost=True).first()
        if lost_stage:
            self.stage = lost_stage
            self.probability = 0
            self.active = False
            self.date_stage_changed = datetime.now()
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
            raise UserError("This record is already an Opportunity.")

        ctx = context or self._ctx or {}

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

        return {"success": True, "message": "Lead converted to Opportunity successfully."}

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
    name = Char(max_length=50, required=True)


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
        ctx = self._ctx
        active_ids = ctx.get("active_ids", [])

        if not active_ids:
            raise UserError("No lead selected.")

        CrmLead = get_model("CrmLead")
        lost_stage = await get_model("CrmStage").filter(is_lost=True).first()

        if not lost_stage:
            raise UserError("No lost stage configured. Please create a stage with 'is_lost' enabled.")

        for lead_id in active_ids:
            lead = await CrmLead.filter(id=lead_id).first()
            if lead:
                lead.lost_reason = self.lost_reason
                lead.stage = lost_stage
                lead.probability = 0
                lead.active = False
                lead.date_stage_changed = datetime.now()
                await lead.save()

        return {"type": "close", "reload": True, "notify": "Lead(s) marked as lost."}


class CrmSource(Model):
    _verbose_name = "Crm Source"
    name = Char(max_length=50, required=True)


class CrmCampaign(Model):
    _verbose_name = "Crm Campaign"
    name = Char(max_length=50, required=True)


class CrmTag(Model):
    _verbose_name = "Crm Tag"
    name = Char(max_length=50, required=True)
    color = Integer(default=0, description="Tag Color")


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
