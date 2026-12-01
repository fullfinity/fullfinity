# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class IntegrationKind(Model):
    """What kind of provider an integration is — the question code asks when it chooses
    between interchangeable providers ("which enabled integrations take payments?").

    Deliberately separate from `Integration.integration_category`. The category is the
    catalogue shelf a person browses; a kind is a contract some code relies on. They used to
    be one field, so renaming a shelf silently stopped every payment, carrier or bank-feed
    lookup that keyed on its text — and an integration that is both (a payment provider that
    also ships) could only sit in one.

    The vocabulary is closed and owned by code: a kind is added only in the same change as
    the code that looks providers of it up, seeded here by identifier
    (`integrations/data/integration_kinds.yaml`). A module declares the kinds it provides in
    its manifest (`provides: [payments]`) and the integration registry links them; nobody
    edits them by hand. `check --only integrations` refuses a first-party manifest naming a
    kind that is not shipped.
    """

    _verbose_name = "Integration Kind"

    code = Char(
        max_length=50,
        required=True,
        unique=True,
        description="Code",
        hint="The stable handle code and manifests use (`provides: [payments]`).",
    )
    name = Char(max_length=100, required=True, description="Name", translate=True)

    async def update(cls, records, **vals):
        """Refuse re-keying a kind. Its `code` is what every `providers("payments")` and
        manifest `provides:` matches on, so a changed code silently stops those lookups
        finding their providers. Its name stays writable — enabling a language fills in
        the name's translation. An idempotent re-import of the seed row passes."""
        if "code" in vals:
            for record in records:
                if record.code and vals["code"] != record.code:
                    raise ValidationError(t("An integration kind's code cannot be changed."))
        return await super().update(records, **vals)
