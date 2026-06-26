"""
Review API - REST endpoints for product reviews.
Public read, user-authenticated write.
"""

from fastapi import Request
from fastapi.responses import JSONResponse

from fullfinity.engine.base import env_ctx, elevate, get_model
from fullfinity.engine.controller import Controller, route


class EcommerceReviewController(Controller):
    """Product review API."""

    __inherit__ = "web"

    @route("/shop/api/reviews/{product_id:int}", methods=["GET"], auth="public")
    async def reviews_get(self, request: Request, product_id: int):
        """Get published reviews for a product."""
        with elevate():
            env = env_ctx.get()
            ProductReview = get_model("ProductReview")

            page = int(request.query_params.get("page", 1))
            limit = int(request.query_params.get("limit", 10))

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
                        "helpful_count": r.helpful_count or 0,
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
                content={"error": "product_id, rating, and body are required"},
                status_code=400,
            )

        if not (1 <= int(rating) <= 5):
            return JSONResponse(
                content={"error": "Rating must be between 1 and 5"},
                status_code=400,
            )

        with elevate():
            env = env_ctx.get()
            ProductReview = get_model("ProductReview")
            SaleOrder = get_model("SaleOrder")

            user = env.user
            contact = user.contact if user else None

            website = await self._get_website_for_request(request)

            # Check for verified purchase
            verified = False
            if contact:
                # Check if this customer has a confirmed order with this product
                orders = (
                    await SaleOrder.filter(
                        contact=contact.id,
                        state__in=["Confirmed", "Done"],
                    )
                    .prefetch_related("lines")
                    .all()
                )

                for order in orders:
                    for line in order.lines or []:
                        variant = line.product_variant
                        if variant:
                            # Check if variant belongs to this product
                            if variant.product and variant.product.id == product_id:
                                verified = True
                                break
                    if verified:
                        break

            # Determine initial state based on moderation setting
            initial_state = "Pending"
            if website and not website.review_moderation:
                initial_state = "Published"

            review = await ProductReview.create(
                product=product_id,
                contact=contact.id if contact else None,
                author_name=contact.name if contact else (user.name if user else "Anonymous"),
                author_email=contact.email if contact else (user.email if user else ""),
                rating=int(rating),
                title=title,
                body=review_body,
                state=initial_state,
                verified_purchase=verified,
                website=website.id if website else None,
                company=website.company.id if website and website.company else None,
            )

            return JSONResponse(
                content={
                    "success": True,
                    "moderated": initial_state == "Pending",
                    "message": "Review submitted for moderation" if initial_state == "Pending" else "Review published",
                }
            )

    @route("/shop/api/reviews/{review_id:int}/helpful", methods=["POST"], auth="public")
    async def review_helpful(self, request: Request, review_id: int):
        """Mark a review as helpful."""
        with elevate():
            env = env_ctx.get()
            ProductReview = get_model("ProductReview")

            review = await ProductReview.filter(id=review_id, state="Published").first()
            if not review:
                return JSONResponse(content={"error": "Review not found"}, status_code=404)

            await review.update(helpful_count=(review.helpful_count or 0) + 1)
            return JSONResponse(content={"success": True, "count": review.helpful_count + 1})
