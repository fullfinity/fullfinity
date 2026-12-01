# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

from ._constants import ACCESS_MODES


class ConfigurationSurveys(Model):
    """Survey defaults, added to the base Configuration form.

    Scalar toggles/selections are stored globally in ``Params``; the certificate
    template is ``company_scoped`` and stored per-company in ``CompanyConfig``. New
    certification surveys inherit it as their default certificate.
    """

    __inherit__ = "Configuration"

    surveys_default_access_mode = Selection(
        choices=ACCESS_MODES, default="Anyone with the link",
        description="Default Access Mode",
        hint="Access mode applied to a newly created survey.",
        groups=["survey_manager_group"],
    )
    surveys_store_respondent_ip = Boolean(
        default=False,
        description="Store Respondent IP",
        hint="Record the IP of non-anonymous respondents. Anonymous surveys never store it.",
        groups=["survey_manager_group"],
    )
    surveys_default_certificate = ManyToOne(
        "ReportAction", company_scoped=True, groups=["survey_manager_group"], on_delete="SET NULL",
        related_name="default_for_config_surveys",
        description="Default Certificate Template",
        hint="New certification surveys start with this certificate template (editable per survey).",
        # Blank RESOLVES to the certificate the module ships in templates/, by its stable
        # identifier — never "the first ReportAction", which would grab an unrelated report.
        default=lambda self: self._resolve_shipped_report("survey_certificate_report"),
        # The same constraint the resolution above respects, made visible in the picker:
        # a certificate renders against a survey response.
        filter="Q(model__model='SurveyResponse')",
    )
