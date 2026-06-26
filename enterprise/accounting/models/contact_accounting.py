from fullfinity.engine.base import *


class ContactAccounting(Model):
    """
    Extends Contact with accounting-specific follow-up fields.
    """

    __inherit__ = "Contact"

    followup_responsible = ManyToOne(
        "User",
        related_name="followup_contacts",
        description="Follow-Up Responsible",
        hint="Person responsible for payment follow-ups for this customer",
        on_delete="SET NULL",
    )
