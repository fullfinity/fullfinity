# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class RentalRateRevision(Model):
    """A rate change on a running rental line, from a given moment on.

    A long hire is often re-priced while it runs — a new price list in January, a discount
    agreed after the third month. The line's Rental Price is always the CURRENT rate; each
    revision records the one it replaced and when the new one took effect, so a billing period
    the change falls inside is charged at the old rate up to that moment and the new one after
    it. Only rentals billed by the period are revised this way (a whole-rental price is agreed
    once), and never before what has already been invoiced.
    """

    _verbose_name = "Rental Rate Change"
    _name_field = "rental_line"
    _order_by = ["effective_from ASC", "id ASC"]
    # Recorded by the Change Rate action, which checks it against what has been invoiced; a
    # revision is history, corrected by another revision, never edited.
    _controlled_edits = []

    rental_line = ManyToOne(
        "RentalOrderLine",
        related_name="rate_revisions",
        required=True,
        description="Rental Line",
        on_delete="CASCADE",
    )
    order = ManyToOne(
        "RentalOrder",
        related_name="rate_revisions",
        description="Rental Order",
        related_field="rental_line__order",
        on_delete="CASCADE",
    )
    effective_from = Datetime(required=True, description="Effective From")
    unit_price = Monetary(
        required=True,
        description="New Rate",
        currency_field="currency",
        hint="Price for one unit for one billing period, from the effective date on.",
    )
    previous_price = Monetary(
        description="Previous Rate",
        currency_field="currency",
    )
    note = Text(description="Reason")
    user = ManyToOne(
        "User",
        related_name="rental_rate_revisions",
        description="Changed By",
        on_delete="SET NULL",
        default=lambda self: get_current_user(self),
    )
    currency = ManyToOne(
        "Currency",
        related_name="rental_rate_revisions",
        description="Currency",
        related_field="rental_line__order__currency",
        store=False,
        on_delete="SET NULL",
    )
    company = ManyToOne(
        "Company",
        related_name="rental_rate_revisions",
        description="Company",
        related_field="rental_line__order__company",
        store=False,
        on_delete="SET NULL",
    )

    @staticmethod
    def rate_at(revisions, base_price, at):
        """The rate in force at ``at``: the latest revision that has taken effect, else the
        rate the first revision replaced, else ``base_price`` (a line never revised)."""
        if not revisions:
            return base_price
        ordered = sorted(revisions, key=lambda r: (r.effective_from, r.id or 0))
        if at < ordered[0].effective_from:
            return ordered[0].previous_price
        rate = ordered[0].unit_price
        for revision in ordered:
            if revision.effective_from <= at:
                rate = revision.unit_price
        return rate
