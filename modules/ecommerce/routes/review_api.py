# SPDX-License-Identifier: Apache-2.0
"""
Review API - REST endpoints for product reviews.
Public read, user-authenticated write.
"""

from fastapi import Request
from fastapi.responses import JSONResponse

from fullfinity.engine.base import env_ctx, elevate, get_model, t
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.utils import bounded_int

from ._storefront import sign_in_url


class EcommerceReviewController(Controller):
    """Product review API."""

    __inherit__ = "web"

    @route("/shop/api/reviews/{product_id:int}", methods=["GET"], auth="public")
    async def reviews_get(self, request: Request, product_id: int):
        """Get published reviews for a product."""
        with elevate():
            ProductReview = get_model("ProductReview")
            ProductReviewVote = get_model("ProductReviewVote")

            page = bounded_int(request.query_params.get("page"), default=1)
            limit = bounded_int(request.query_params.get("limit"), default=10, maximum=100)

            reviews = await (
                ProductReview.filter(
                    product=product_id,
                    state="Published",
                )
                .order_by("created_date DESC")
                .limit(limit)
                .offset((page - 1) * limit)
                .all()
            )

            total = await ProductReview.filter(
                product=product_id,
                state="Published",
            ).count()

            # Which of these the caller has already found helpful, so a client can draw the
            # button spent instead of offering a vote the endpoint will decline to count.
            contact = await self._signed_in_contact()
            voted = await ProductReviewVote.voted_review_ids(
                [r.id for r in reviews],
                contact=contact,
                session_id=request.cookies.get("cart_session"),
            )

            result = []
            for r in reviews:
                result.append(
                    {
                        "id": r.id,
                        "author_name": r.author_name,
                        "rating": r.rating,
                        "title": r.title or "",
                        "body": r.body or "",
                        "verified_purchase": r.verified_purchase,
                        "helpful_count": r.helpful_count,
                        "helpful_voted": r.id in voted,
                        "admin_reply": r.admin_reply or "",
                        "created_date": r.created_date.isoformat() if r.created_date else "",
                    }
                )

            return JSONResponse(
                content={
                    "reviews": result,
                    "total": total,
                    "page": page,
                }
            )

    @route("/shop/api/reviews", methods=["POST"], auth="user")
    async def review_submit(self, request: Request):
        """Submit a new product review."""
        body = await request.json()
        product_id = body.get("product_id")
        rating = body.get("rating")
        title = body.get("title", "")
        review_body = body.get("body", "")

        if not product_id or not rating or not review_body:
            return JSONResponse(
                content={"error": t("Please give a rating and write your review.")},
                status_code=400,
            )

        try:
            rating = int(rating)
            product_id = int(product_id)
        except (TypeError, ValueError):
            rating = 0
        if not (1 <= rating <= 5):
            return JSONResponse(
                content={"error": t("Rating must be between 1 and 5.")},
                status_code=400,
            )

        with elevate():
            env = env_ctx.get()
            Product = get_model("Product")
            ProductReview = get_model("ProductReview")
            SaleOrderLine = get_model("SaleOrderLine")

            # Only a product the shop actually lists can be reviewed — the same conditions
            # the catalogue shows it under. Otherwise any product id (an unpublished
            # launch, an internal part) collects storefront reviews, and with moderation
            # off they go live on a page nobody was meant to see.
            product = await Product.filter(
                id=product_id, active=True, website_published=True, sale_allowed=True
            ).first()
            if product is None:
                return JSONResponse(
                    content={"error": t("This product cannot be reviewed.")},
                    status_code=404,
                )

            # A review is attributed to its author, so it needs a real one. The route is
            # already `auth="user"` (the shared guest is refused before it gets here);
            # resolving through `_signed_in_contact()` keeps the author fields honest
            # rather than falling back to the guest user's name.
            contact = await self._signed_in_contact()

            # One voice per customer per product: a second review would count their rating
            # twice in the average. A REJECTED review does not hold the slot — the shop
            # declined it, and the customer may write one the shop can publish.
            if contact and await ProductReview.filter(
                product=product.id,
                contact=contact.id,
                state__in=["Pending", "Published"],
            ).exists():
                return JSONResponse(
                    content={"error": t("You have already reviewed this product.")},
                    status_code=409,
                )

            website = await self._get_website_for_request(request)

            # Check for verified purchase: a confirmed order of this customer carrying a
            # line for any variant of this product. One query — walking the orders and
            # their lines in Python needs every hop prefetched and scales with history.
            verified = False
            if contact:
                verified = bool(
                    await SaleOrderLine.filter(
                        order__contact=contact.id,
                        order__state__in=["Confirmed", "Done"],
                        product_variant__product=product_id,
                    ).first()
                )

            # Determine initial state based on moderation setting
            initial_state = "Pending"
            if website and not website.review_moderation:
                initial_state = "Published"

            review = await ProductReview.create(
                product=product_id,
                contact=contact.id if contact else None,
                author_name=contact.name if contact else (env.user.name if env.user else "Anonymous"),
                author_email=contact.email if contact else (env.user.email if env.user else ""),
                rating=int(rating),
                title=title,
                body=review_body,
                state=initial_state,
                verified_purchase=verified,
                website=website.id if website else None,
                company=website.company_id if website else None,
            )

            return JSONResponse(
                content={
                    "success": True,
                    "moderated": initial_state == "Pending",
                    "message": t("Review submitted for moderation")
                    if initial_state == "Pending"
                    else t("Review published"),
                }
            )

    @route("/shop/api/reviews/{review_id:int}/helpful", methods=["POST"], auth="public")
    async def review_helpful(self, request: Request, review_id: int):
        """Mark a review as helpful — once per signed-in customer.

        The vote is stored against the voter's contact, so clicking again returns the count
        unchanged rather than raising it. Anonymous votes are refused: the only thing an
        anonymous visitor can be keyed by is a cookie they choose to send, so clearing it (or
        simply not sending one, which minted a fresh session per request) cast another vote
        every time — "once per shopper" was once per request. A count shown to buyers as
        social proof has to be something a script cannot pump.
        """
        with elevate():
            ProductReview = get_model("ProductReview")
            ProductReviewVote = get_model("ProductReviewVote")

            review = await ProductReview.filter(id=review_id, state="Published").first()
            if not review:
                return JSONResponse(content={"error": "Review not found"}, status_code=404)

            contact = await self._signed_in_contact()
            if contact is None:
                return JSONResponse(
                    content={
                        "error": t("Please sign in to mark a review as helpful."),
                        "sign_in_url": sign_in_url("/shop"),
                    },
                    status_code=401,
                )

            _vote, created = await ProductReviewVote.register(review.id, contact=contact)

            # helpful_count is calculated from the votes, so re-read it rather than
            # arithmetic on the value we loaded before the write.
            review = await ProductReview.filter(id=review_id).first()
            response = JSONResponse(
                content={
                    "success": True,
                    "count": review.helpful_count,
                    "counted": created,
                    "voted": True,
                }
            )
            return response
