# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationCRM(Model):
    """
    CRM Configuration - extends base Configuration to add CRM-specific settings.

    - Simple settings (booleans, integers): stored in Params (global)
    - Complex settings (M2O, M2M): stored in CompanyConfig (company_scoped=True)
    """

    __inherit__ = "Configuration"

    # `crm_use_leads` gates the Leads menu via `visible_setting: Q(crm_use_leads=True)`,
    # and menu visibility is evaluated against Params — so this ONE flag must stay a
    # global Param (no company_scoped). Every other CRM setting below is read only from
    # Python via CompanyConfig.get_value(...)/get_values_batch(...), so it is
    # company_scoped=True — otherwise it saves to Params but reads back as None and the
    # feature silently never activates.
    crm_use_leads = Boolean(
        default=False,
        description="Use Leads",
        hint="Enable the Leads menu for qualifying contacts before converting to opportunities",
        groups=["sales_manager_group"],
    )
    crm_auto_assign = Boolean(
        default=False, description="Auto-assign Leads", hint="Automatically assign new leads to sales team members",
        company_scoped=True, groups=["sales_manager_group"],
    )
    crm_lost_reason_required = Boolean(
        default=False, description="Require Lost Reason", hint="Require a reason when marking leads as lost",
        company_scoped=True, groups=["sales_manager_group"],
    )

    # CRM Defaults - stored in CompanyConfig (per-company)
    crm_default_stage = ManyToOne(
        "CrmStage",
        related_name="config_default_stage",
        description="Default Lead Stage",
        hint="Default stage for new leads",
        company_scoped=True, groups=["sales_manager_group"],
        on_delete="SET NULL",
    )
    crm_default_tags = ManyToMany(
        "CrmTag",
        through="FkConfigCrmTag",
        related_name="config_default_tags",
        description="Default Tags",
        hint="Default tags to apply to new leads",
        company_scoped=True, groups=["sales_manager_group"],
    )

    # Lead Scoring Weights - company_scoped (read via CompanyConfig.get_values_batch)
    crm_score_weight_engagement = Integer(
        default=25, description="Engagement Weight", hint="Weight for engagement factors (meetings, activity)",
        company_scoped=True, groups=["sales_manager_group"],
    )
    crm_score_weight_quality = Integer(
        default=25, description="Quality Weight", hint="Weight for data quality (email, phone, contact)",
        company_scoped=True, groups=["sales_manager_group"],
    )
    crm_score_weight_readiness = Integer(
        default=25, description="Readiness Weight", hint="Weight for sales readiness (probability)",
        company_scoped=True, groups=["sales_manager_group"],
    )
    crm_score_weight_priority = Integer(default=25, description="Priority Weight", hint="Weight for priority level", company_scoped=True, groups=["sales_manager_group"])

    # Lead Score Category Thresholds - company_scoped (read via CompanyConfig.get_values_batch)
    crm_score_threshold_hot = Integer(default=75, description="Hot Threshold", hint="Minimum score for Hot category", company_scoped=True, groups=["sales_manager_group"])
    crm_score_threshold_warm = Integer(default=50, description="Warm Threshold", hint="Minimum score for Warm category", company_scoped=True, groups=["sales_manager_group"])
    crm_score_threshold_cold = Integer(default=25, description="Cold Threshold", hint="Minimum score for Cold category", company_scoped=True, groups=["sales_manager_group"])


    async def action_save(self):
        """Saving new scoring weights or thresholds rescores the company's deals.

        The score is stored (it sorts, groups and filters), and the settings are not among
        its dependencies — a field cannot depend on a row of another table — so without
        this a changed weight applied only to deals touched afterwards, and the pipeline
        showed scores computed under two different rules side by side.
        """
        Configuration = get_model("Configuration")
        company_id = self._config_company_id()
        keys = _SCORE_KEYS
        before = {key: await Configuration.get_config(key, company_id) for key in keys}
        result = await super().action_save()
        after = {key: await Configuration.get_config(key, company_id) for key in keys}
        if before != after:
            await self._rescore_leads(company_id)
        return result

    async def _rescore_leads(cls, company_id):
        """Recompute the stored score and category of every deal the saved settings apply
        to: `company_id`'s, or — saved with no company in force, i.e. as the shared value
        every company falls back to — every company's."""
        CrmLead = get_model("CrmLead")
        with elevate(), as_company(company_id):
            query = CrmLead.filter(company=company_id) if company_id else CrmLead.filter()
            leads = await query.include_archived().all()
            for start in range(0, len(leads), 500):
                await CrmLead.recompute(leads[start:start + 500], "lead_score", "lead_score_category")


_SCORE_KEYS = (
    "crm_score_weight_engagement",
    "crm_score_weight_quality",
    "crm_score_weight_readiness",
    "crm_score_weight_priority",
    "crm_score_threshold_hot",
    "crm_score_threshold_warm",
    "crm_score_threshold_cold",
)


class FkConfigCrmTag(Model):
    """
    Junction table for Configuration <-> CrmTag M2M.

    Note: This is transient - no actual database table is created.
    The M2M relationship is stored as a JSON array of IDs in CompanyConfig.
    This model exists only to satisfy the ORM's M2M field requirements.
    """

    _transient = True
    configuration = ManyToOne("Configuration", related_name="fk_config_crm_tags", on_delete="CASCADE")
    tag = ManyToOne("CrmTag", related_name="fk_tag_config_links", on_delete="CASCADE")
