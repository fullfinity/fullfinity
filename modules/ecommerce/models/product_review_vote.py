# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.Q import Q


class ProductReviewVote(Model):
    """One shopper's "helpful" vote on one review.

    The vote is a record rather than a counter bump because "was this helpful" is a
    question about a *person*, and a bare counter cannot answer it: the endpoint that only
    incremented let the same visitor click as many times as they liked, and the button
    came back enabled on every reload. Storing the voter is what makes the vote idempotent
    and what lets the page render the button already spent.

    A shopper is identified by their account when signed in, and by the shared guest
    session cookie otherwise — the same identity the cart and wishlist use. Both are held
    on the vote so a guest who later signs in has their vote claimed rather than doubled.
    """

    _verbose_name = "Review Helpful Vote"
    _name_field = "review"
    # Two pairs, not one: a guest vote has no contact and an account vote has no session,
    # so neither column alone can carry the constraint. Postgres treats NULLs as distinct,
    # which is exactly what makes the pair that doesn't apply sit out.
    _unique_together = [("review", "contact"), ("review", "session_id")]

    review = ManyToOne(
        "ProductReview",
        related_name="helpful_votes",
        required=True,
        description="Review",
        on_delete="CASCADE",
    )
    contact = ManyToOne(
        "Contact",
        related_name="review_helpful_votes",
        description="Voter",
        on_delete="CASCADE",
    )
    session_id = Char(
        max_length=100,
        description="Session",
        index=True,
    )

    async def voted_review_ids(cls, review_ids, contact=None, session_id=None):
        """Which of *review_ids* this shopper has already found helpful.

        One query for the whole page — the product page renders ten review cards and each
        one needs to know whether its button is spent.
        """
        identity = cls._identity_condition(contact, session_id)
        if identity is None or not review_ids:
            return set()
        votes = await cls.filter(Q(review__in=list(review_ids)) & identity).all()
        return {vote.review_id for vote in votes}

    async def register(cls, review_id, contact=None, session_id=None):
        """Record this shopper's vote on *review_id*. Returns ``(vote, created)``.

        Idempotent: voting again returns the vote already held, so a double-submit, a
        replayed request or a reloaded page all leave the count where it was.
        """
        identity = cls._identity_condition(contact, session_id)
        if identity is None:
            return None, False

        existing = await cls.filter(Q(review=review_id) & identity).first()
        if existing:
            # A guest who signed in since voting: claim the vote for the account instead of
            # letting them cast a second one under their new identity.
            if contact and not existing.contact_id:
                await existing.update(contact=contact.id)
            return existing, False

        vals = {"review": review_id}
        if contact:
            vals["contact"] = contact.id
        if session_id:
            vals["session_id"] = session_id
        return (await cls.create(**vals))[0], True

    def _identity_condition(cls, contact, session_id):
        """The Q matching this shopper's votes, or None when they can't be identified.

        An account and a guest session are both accepted, and a signed-in shopper matches
        on either — that is what stops a vote cast as a guest from being cast again once
        they log in.
        """
        conditions = []
        if contact:
            conditions.append(Q(contact=contact.id))
        if session_id:
            conditions.append(Q(session_id=session_id))
        if not conditions:
            return None
        identity = conditions[0]
        for condition in conditions[1:]:
            identity = identity | condition
        return identity
