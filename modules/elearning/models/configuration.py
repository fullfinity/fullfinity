# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationElearning(Model):
    """eLearning defaults, added to the base Configuration form.

    Scalar toggles are stored globally in ``Params``; the relational certificate
    default is ``company_scoped`` (per-company in ``CompanyConfig``).
    """

    __inherit__ = "Configuration"

    elearning_allow_self_enroll = Boolean(
        default=True, description="Allow Self-Enrollment",
        hint="Let logged-in learners enroll themselves in courses that permit it.",
        groups=["elearning_manager_group"],
    )
    elearning_enable_discussion = Boolean(
        default=True, description="Lesson Discussion",
        hint="Let learners ask questions and comment on lessons.",
        groups=["elearning_manager_group"],
    )
    elearning_moderate_comments = Boolean(
        default=False, description="Moderate Discussion",
        hint="Hold new lesson comments as Pending until a manager approves them.",
        groups=["elearning_manager_group"],
    )
    elearning_default_certificate = ManyToOne(
        "ReportAction", company_scoped=True, groups=["elearning_manager_group"], on_delete="SET NULL",
        related_name="default_for_config_elearning",
        description="Default Certificate Template",
        # Blank RESOLVES to the certificate the module ships in templates/, by its stable
        # identifier — never "the first ReportAction", which would grab an unrelated report.
        default=lambda self: self._resolve_shipped_report("course_certificate_report"),
        # The same constraint the resolution above respects, made visible in the picker:
        # a certificate renders against an enrolment.
        filter="Q(model__model='Enrollment')",
    )
