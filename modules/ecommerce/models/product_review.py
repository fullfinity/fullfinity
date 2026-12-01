# SPDX-License-Identifier: Apache-2.0
from datetime import datetime

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class ProductReview(Model):
    """Customer product reviews and ratings."""

    _verbose_name = "Product Review"
    _name_field = "title"
    _order_by = ["created_date DESC"]

    # A published review is a customer's words, live on the storefront. Editing the rating or
    # the text of one puts words in their mouth — so while it is published, only the moderation
    # decision and the shop's own reply stay open. Take it down first (Unpublish) and the whole
    # record is editable again, which is also the path to deleting one: the freeze refuses a
    # delete too, so a live review can't vanish from the store without that decision being made.
    _controlled_edits = [
        {
            "rows": False,
            "id": "published",
            "condition": "Q(state__eq='Published')",
            "exclusions": ["state", "published_date", "admin_reply", "admin_reply_date"],
            "message": "This review is live on your store. Unpublish it to make changes.",
        },
    ]

    product = ManyToOne(
        "Product",
        related_name="reviews",
        required=True,
        description="Product",
        on_delete="CASCADE",
    )
    contact = ManyToOne(
        "Contact",
        related_name="product_reviews",
        description="Reviewer",
        on_delete="SET NULL",
        filter="Q(is_customer=True) & Q(entity_type__neq='Address')",
    )
    author_name = Char(
        max_length=255,
        required=True,
        description="Author Name",
    )
    author_email = Char(
        max_length=255,
        description="Author Email",
    )

    # Review content
    rating = Integer(
        description="Rating",
        required=True,
        hint="Rating from 1 to 5",
    )
    title = Char(
        max_length=255,
        description="Review Title",
    )
    body = Text(
        description="Review Text",
        required=True,
    )

    # Moderation
    state = Selection(
        choices=["Pending", "Published", "Rejected"],
        default="Pending",
        description="Status",
    )

    # Admin reply
    admin_reply = Text(
        description="Admin Reply",
    )
    admin_reply_date = Datetime(
        description="Reply Date",
    )

    # Helpfulness — the count is derived from the votes, never typed. It used to be a bare
    # counter the public endpoint incremented, which is why the same visitor could run it up.
    helpful_count = Integer(
        default=0,
        description="Helpful Votes",
        aggregate=Count("helpful_votes"),
        store=True,
        readonly=True,
    )

    # Verified purchase
    verified_purchase = Boolean(
        default=False,
        description="Verified Purchase",
    )

    # Timestamps
    published_date = Datetime(
        description="Published On",
    )

    # Website scope
    website = ManyToOne(
        "Website",
        related_name="product_reviews",
        description="Website",
        on_delete="CASCADE",
    )

    company = ManyToOne(
        "Company",
        related_name="product_reviews",
        description="Company",
        on_delete="CASCADE",
    )

    async def create(cls, records):
        for record in records:
            # DERIVED: the reply's date is when it was written; nobody types it.
            if record.get("admin_reply") and not record.get("admin_reply_date"):
                record["admin_reply_date"] = utc_now()
        return await super().create(records)

    async def update(cls, records, **vals):
        # The reply's date follows the reply: stamped when one is written or changed, cleared
        # with it. It was a bare field nothing ever set, so it stayed blank on every review.
        if "admin_reply" in vals and "admin_reply_date" not in vals:
            changed = [r for r in records if (r.admin_reply or "") != (vals["admin_reply"] or "")]
            if changed:
                stamp = utc_now() if vals["admin_reply"] else None
                await super().update(changed, admin_reply_date=stamp)
        return await super().update(records, **vals)

    @Model.validate("rating")
    def validate_rating(self):
        if not self.rating or self.rating < 1 or self.rating > 5:
            raise ValidationError("Rating must be between 1 and 5.")

    # Moderation is a decision a shop revisits, not a one-way door: a review published in
    # haste has to come down, and one rejected in haste has to go up. So every state reaches
    # every other, and each verb is named for what the shopper sees change.
    async def action_publish(self):
        """Put the review live on the storefront. Pending or Rejected → Published."""
        if self.state == "Published":
            raise UserError(t("This review is already published."))
        await self.update(state="Published", published_date=utc_now())

    async def action_unpublish(self):
        """Take a live review off the storefront, back into the moderation queue.

        Back to Pending rather than Rejected — taking a review down to look at it again is
        not the same decision as refusing it, and the queue is where an undecided one belongs.
        """
        if self.state != "Published":
            raise UserError(t("Only a published review can be unpublished."))
        await self.update(state="Pending", published_date=None)

    async def action_reject(self):
        """Refuse the review — it stays off the storefront. Pending or Published → Rejected."""
        if self.state == "Rejected":
            raise UserError(t("This review is already rejected."))
        await self.update(state="Rejected", published_date=None)
