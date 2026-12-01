# SPDX-License-Identifier: Apache-2.0
"""Data migrations for the ecommerce module, run once per database by the change ledger."""

import logging

logger = logging.getLogger("fullfinity")


async def recount_review_helpful_votes(env):
    """Re-derive ``ProductReview.helpful_count`` from the votes now backing it.

    The public "helpful" endpoint used to bump a counter and record nothing, so the same
    visitor could run a review up as far as they cared to click. The count is now derived
    from ``ProductReviewVote`` rows, one per shopper — which means every value stored before
    that has no votes behind it and cannot be reconstructed: those clicks were never
    attributed to anyone. Re-deriving zeroes them, and that is the honest number.

    Left alone they would linger as fabricated totals until somebody voted for real, at
    which point the count would visibly *drop* to 1.

    Raw SQL rather than the ORM: one statement over the whole table, and there is no
    per-record logic to run.
    """
    review = env.model_registry.get("ProductReview")
    vote = env.model_registry.get("ProductReviewVote")
    if not review or not vote:
        return  # module not installed in this database

    review_table = review["_table_name"]
    vote_table = vote["_table_name"]
    await env.conn.execute(
        f"""
        UPDATE {review_table} AS r
        SET helpful_count = c.votes
        FROM (
            SELECT r2.id AS id,
                   (SELECT COUNT(*) FROM {vote_table} v WHERE v.review_id = r2.id) AS votes
            FROM {review_table} r2
        ) AS c
        WHERE r.id = c.id AND COALESCE(r.helpful_count, 0) <> c.votes
        """
    )


async def restale_catalog_prices_for_list_price(env):
    """Flag every catalogue-price row for recomputation, so it picks up ``list_price_min``.

    That column is new. The additive migration created it and backfilled the declared default
    (0.0) into every existing row, which is a *plausible* number rather than a missing one:
    read literally it says the product's undiscounted price is zero, and the card would
    conclude nothing was discounted and quietly draw no strikethrough. Every row predating the
    column is therefore evidence about nothing and has to be recomputed.

    Marking them stale is the whole repair, and it takes effect on the next page view rather
    than the next cron pass: the reader treats a stale row as absent, computes the price live,
    and writes the row back on the way past. So the first shopper to load a page sees the
    correct pair, and the index heals behind them.

    Raw SQL rather than the ORM: one statement over the whole table, no per-record logic.
    """
    catalog_price = env.model_registry.get("CatalogPrice")
    if not catalog_price:
        return  # module not installed in this database

    await env.conn.execute(
        f"UPDATE {catalog_price['_table_name']} SET stale = TRUE WHERE stale = FALSE"
    )


# The sections this split introduces, as they were defined when it shipped.
#
# Spelled out here rather than read from WebsiteSectionTemplate, for two reasons. The ledger
# replays BEFORE a module's data/ folder is imported, so on the very upgrade that ships them
# those template rows do not exist yet — reading them raised "Template not found" and rolled
# the whole upgrade back. And a migration should describe the world at the moment it was
# written, not follow a definition that has since moved on.
#
# Nothing is lost by not having the template: a section stores its identifier and its settings,
# and the template is resolved at RENDER time. That is the same indirection that lets a theme
# override a section, and it is why these rows are complete as they stand.
_SPLIT_SECTIONS = {
    "ecommerce_product_description": {
        "name": "Product Description",
        "settings_data": {"show_title": True, "title": "Description"},
    },
    "ecommerce_product_reviews": {
        "name": "Product Reviews",
        "settings_data": {"title": "Customer Reviews", "show_form": True},
    },
    "ecommerce_product_related": {
        "name": "Related Products",
        "settings_data": {"title": "You May Also Like", "limit": 4, "columns": 4},
    },
    "ecommerce_product_recently_viewed": {
        "name": "Recently Viewed",
        "settings_data": {"title": "Recently Viewed", "limit": 4},
    },
}


async def split_product_page_sections(env):
    """Turn each store's single Product Details block into a stack of real sections.

    The product page used to be one locked section carrying the description, the reviews and
    the recently-viewed strip, with checkboxes to hide them. A checkbox standing in for "is
    this on the page" is the thing a section already is — so the block is now the product's
    core alone, and the rest are ordinary sections that can be reordered, removed, or built
    around. Related Products is new, and appears here too: it is the reason the split was
    worth doing, and it fills itself from the same-category fallback.

    The old checkboxes decide what this seeds, so a store that had turned reviews off does not
    get them back. Sections the merchant had already placed below the core are pushed down to
    keep their order relative to it — they were arranged around a block, and they stay
    arranged around it.

    Idempotent: a page that already carries the new sections is left alone, so replay (or a
    store created after this shipped) is a no-op.
    """
    WebsitePageSection = env.model_cache.get("WebsitePageSection")
    if WebsitePageSection is None:
        return  # module not installed in this database

    cores = await WebsitePageSection.filter(template_identifier="ecommerce_product_details").all()
    if not cores:
        return

    migrated = 0
    for core in cores:
        page_id = core.page_id
        if not page_id:
            continue

        settings = core.settings_data or {}
        # Absent means "on": these defaulted to true, and a page saved before the checkbox
        # existed simply has no key for it.
        wants_description_and_reviews = settings.get("show_reviews", True)
        wants_recently_viewed = settings.get("show_recently_viewed", True)

        seeding = []
        if wants_description_and_reviews:
            seeding.append("ecommerce_product_description")
            seeding.append("ecommerce_product_reviews")
        seeding.append("ecommerce_product_related")
        if wants_recently_viewed:
            seeding.append("ecommerce_product_recently_viewed")

        existing = await WebsitePageSection.filter(
            page__id__eq=page_id, template_identifier__in=seeding
        ).all()
        if existing:
            continue  # already split — replay, or a store created after this shipped

        # Make room: everything the merchant put below the core moves down by as many slots
        # as we are about to insert, so their arrangement around it survives.
        base_order = core.order or 1
        below = await WebsitePageSection.filter(page__id__eq=page_id, order__gt=base_order).all()
        for section in below:
            await section.update(order=(section.order or 0) + len(seeding))

        for offset, identifier in enumerate(seeding, start=1):
            spec = _SPLIT_SECTIONS[identifier]
            await WebsitePageSection.create(
                name=spec["name"],
                template_identifier=identifier,
                category="Ecommerce",
                settings_data=spec["settings_data"],
                order=base_order + offset,
                page=page_id,
                locked=False,
            )

        # The two checkboxes are gone from the core's schema; drop the stored values so the
        # settings panel doesn't keep round-tripping settings nothing reads.
        stripped = {k: v for k, v in settings.items() if k not in ("show_reviews", "show_recently_viewed")}
        if stripped != settings:
            await core.update(settings_data=stripped)

        migrated += 1

    if migrated:
        logger.info(
            "Split %d product page(s) into separate description / reviews / related / "
            "recently-viewed sections.",
            migrated,
        )

