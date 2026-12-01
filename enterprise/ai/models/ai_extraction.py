# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class AiExtraction(Model):
    """One document read, and what came of it.

    Reading forty documents takes minutes and can fail partway — a restart, a rate
    limit, a page that isn't a bill at all. Without a row per document you cannot tell
    which of the forty produced a draft, and the user is left comparing an inbox to a
    list of drafts by hand. This is the record that makes a batch reportable.

    It deliberately does NOT track review progress. Whether the draft was corrected and
    posted is the draft's own state, and duplicating it here would just create two
    answers to the same question.
    """

    _verbose_name = "Document Reading"
    # `state` is the outcome of one read (Extracted/Failed), written once when the row is
    # created — not a workflow with a state to freeze in. Nothing locks.
    _controlled_edits = []
    _name_field = "attachment"

    attachment = ManyToOne(
        "Attachment",
        related_name="ai_extractions",
        required=True,
        on_delete="CASCADE",
        description="Document",
    )
    # The draft is addressed the way Attachment addresses its own owner — model name plus
    # id — because the target model varies by document type and a real FK cannot.
    target_model = Char(max_length=255, description="Creates", hint="Which kind of record this document becomes")
    record = Integer(nullable=True, description="Draft", hint="The draft record created from this document")
    state = Selection(
        choices=["Extracted", "Failed"],
        default="Extracted",
        description="Result",
    )
    error = Text(description="Reason", hint="Why this document could not be read")
    usage = JSON(description="Token Usage")
    user = ManyToOne(
        "User",
        related_name="ai_extractions",
        on_delete="SET NULL",
        description="Read By",
        default=lambda self: env_ctx.get().user_id,
    )
    # A document belongs to the company that read it.
    company = ManyToOne(
        "Company",
        related_name="ai_extractions",
        on_delete="RESTRICT",
        description="Company",
        default=lambda self: get_user_company(self),
    )
