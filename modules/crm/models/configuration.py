from fullfinity.engine.base import *


class ConfigurationCRM(Model):
    """
    CRM Configuration - extends base Configuration to add CRM-specific settings.

    - Simple settings (booleans, integers): stored in Params (global)
    - Complex settings (M2O, M2M): stored in CompanyConfig (company_scoped=True)
    """

    __inherit__ = "Configuration"

    # CRM Feature Flags - stored in Params (global)
    crm_use_leads = Boolean(
        default=False,
        description="Use Leads",
        hint="Enable the Leads menu for qualifying contacts before converting to opportunities",
    )
    crm_auto_assign = Boolean(
        default=False, description="Auto-assign Leads", hint="Automatically assign new leads to sales team members"
    )
    crm_lost_reason_required = Boolean(
        default=False, description="Require Lost Reason", hint="Require a reason when marking leads as lost"
    )

    # CRM Defaults - stored in CompanyConfig (per-company)
    crm_default_stage = ManyToOne(
        "CrmStage",
        related_name="config_default_stage",
        description="Default Lead Stage",
        hint="Default stage for new leads",
        company_scoped=True,
        on_delete="SET NULL",
    )
    crm_default_tags = ManyToMany(
        "CrmTag",
        through="FkConfigCrmTag",
        related_name="config_default_tags",
        description="Default Tags",
        hint="Default tags to apply to new leads",
        company_scoped=True,
    )

    # Lead Scoring Weights - stored in Params (global)
    crm_score_weight_engagement = Integer(
        default=25, description="Engagement Weight", hint="Weight for engagement factors (meetings, activity)"
    )
    crm_score_weight_quality = Integer(
        default=25, description="Quality Weight", hint="Weight for data quality (email, phone, contact)"
    )
    crm_score_weight_readiness = Integer(
        default=25, description="Readiness Weight", hint="Weight for sales readiness (probability)"
    )
    crm_score_weight_priority = Integer(default=25, description="Priority Weight", hint="Weight for priority level")

    # Lead Score Category Thresholds - stored in Params (global)
    crm_score_threshold_hot = Integer(default=75, description="Hot Threshold", hint="Minimum score for Hot category")
    crm_score_threshold_warm = Integer(default=50, description="Warm Threshold", hint="Minimum score for Warm category")
    crm_score_threshold_cold = Integer(default=25, description="Cold Threshold", hint="Minimum score for Cold category")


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
