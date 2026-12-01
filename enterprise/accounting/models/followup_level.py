# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class FollowUpLevel(Model):
    """
    Configurable follow-up/dunning level.
    Each level defines when and how to remind customers about overdue payments.
    Levels are ordered by sequence — the system escalates through them
    based on the number of days past due.
    """

    _verbose_name = "Follow-Up Level"

    name = Char(
        max_length=255,
        required=True,
        description="Level Name",
        translate=True,
    )
    sequence = Integer(
        required=True,
        default=1,
        description="Sequence",
    )
    delay_days = Integer(
        required=True,
        default=7,
        description="Days After Due Date",
    )
    description = Text(
        description="Internal Notes",
    )
    email_template = ManyToOne(
        "EmailTemplate",
        related_name="followup_levels",
        description="Email Template",
        on_delete="SET NULL",
        # A reminder is rendered against the contact's follow-up standing — the overdue
        # total and the worst overdue age come off that record. The shipped
        # `followup_default_template` is written against it; a template aimed at anything
        # else resolves none of those placeholders.
        filter="Q(model__model='FollowUpStatus')",
    )
    send_email = Boolean(
        default=True,
        description="Auto Send Email",
    )
    create_activity = Boolean(
        default=False,
        description="Create Activity",
    )
    activity_type = ManyToOne(
        "ActivityType",
        related_name="followup_levels",
        description="Activity Type",
        on_delete="SET NULL",
    )
    activity_summary = Char(
        max_length=255,
        description="Activity Summary",
    )
    join_invoices = Boolean(
        default=True,
        description="Include All Overdue Invoices",
        hint="On: the reminder lists every overdue invoice. Off: only the invoices overdue long enough to have reached this level.",
    )
    company = ManyToOne(
        "Company",
        related_name="followup_levels",
        required=True,
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
    )
    active = Boolean(
        default=True,
        description="Active",
    )
