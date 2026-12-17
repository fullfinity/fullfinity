# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Amazon marketplace integration — the four flows on top of the Integration base.

`AmazonIntegration` extends the shared `Integration` record (one "Amazon" row, per-
company credentials via `company_scoped`) with the Selling Partner API flows:

  * import_orders     — pull Amazon orders in as draft sales orders (confirm is a
                        deliberate step unless the seller opts into auto-confirm)
  * push_inventory    — push warehouse-available stock to merchant-fulfilled listings
  * publish_variant / publish_listings — put a local product up as an Amazon listing
  * import_listings   — pull the seller's existing Amazon listings onto local products

Design rule followed throughout: the MECHANICS are automatic (fetch, match, compute
quantity, refresh tokens); the DECISIONS are explicit and visible (the price shown on
the product, publishing is a button, confirming an order is a click unless auto-confirm
is turned on). Nothing silently commits stock or overwrites a price.

The SP-API wire protocol lives in `_sp_api.py`; this module owns credentials, ORM
mapping, and orchestration only.
"""

from datetime import datetime, timedelta, timezone

from fullfinity.engine.base import *
from fullfinity.engine.utils import money_is_zero
from fullfinity.engine.context import env_ctx

from ._sp_api import (
    AmazonSPAPIError,
    MARKETPLACE_IDS,
    SPAPIClient,
    round_price,
)

_MODULE = "integration_amazon"

# How far back the very first order import reaches when there's no cursor yet.
_FIRST_IMPORT_DAYS = 30
# The incremental cursor lives in the KV store (per company); keep it well beyond the
# sync cadence so a normal run always finds it, but let it lapse eventually (a lapse
# just re-imports the last window, which is idempotent via the order mapping).
_CURSOR_TTL_S = 60 * 60 * 24 * 45

# Amazon order statuses we don't want to import as sellable orders.
_SKIP_ORDER_STATUSES = {"PENDING", "PENDING_AVAILABILITY", "CANCELLED", "UNFULFILLABLE"}


def self_explaining_error(exc) -> str:
    """What a seller is told when a sync stops: Amazon's own reason, our own UserError text,
    or — for anything unexpected — where to look, never a Python exception."""
    if isinstance(exc, AmazonSPAPIError):
        return t("Amazon: {reason}", reason=exc.amazon_reason)
    if isinstance(exc, UserError):
        return str(exc)
    return t("The Amazon sync stopped unexpectedly. The server log has the details.")


class AmazonIntegration(Model):
    _verbose_name = "Amazon Integration"
    __inherit__ = "Integration"

    # --- credentials & connection (per-company) --------------------------------
    amazon_marketplace = Selection(
        choices=list(MARKETPLACE_IDS.keys()),
        description="Marketplace",
        company_scoped=True,
        hint="The Amazon marketplace you sell in. Sets the region automatically.",
    )
    amazon_seller_id = Char(
        max_length=100,
        description="Seller ID",
        company_scoped=True,
        hint="Your Amazon Merchant/Seller token (Seller Central → Settings → Account Info).",
    )
    amazon_lwa_client_id = Char(
        max_length=255,
        description="Login-with-Amazon Client ID",
        company_scoped=True,
    )
    amazon_lwa_client_secret = Encrypted(
        description="Login-with-Amazon Client Secret",
        company_scoped=True,
    )
    amazon_refresh_token = Encrypted(
        description="Refresh Token",
        company_scoped=True,
        hint="The long-lived token from authorizing the app for your seller account.",
    )

    # --- selling configuration (per-company; visible & overridable, not hidden) --
    amazon_warehouse = ManyToOne(
        "Warehouse",
        related_name="amazon_integrations",
        description="Amazon ships from",
        on_delete="SET NULL",
        company_scoped=True,
        hint="Available stock in this warehouse is what Amazon buyers see. "
        "Leave blank to use your main warehouse.",
    )
    amazon_pricelist = ManyToOne(
        "Pricelist",
        related_name="amazon_integrations",
        description="Price list",
        on_delete="SET NULL",
        company_scoped=True,
        hint="Default price for new listings. Leave blank to use the product's sale price. "
        "You can still override the price per product.",
    )
    amazon_safety_stock = Integer(
        default=0,
        description="Safety stock",
        company_scoped=True,
        hint="Hold this many units back from Amazon — stock is never pushed below it.",
    )
    amazon_auto_confirm = Boolean(
        default=False,
        description="Auto-confirm Amazon orders",
        company_scoped=True,
        hint="Off by default: imported orders wait as drafts for review before stock is "
        "committed. Turn on to confirm them automatically as they arrive.",
    )
    amazon_sync_stock = Boolean(
        default=True,
        description="Keep stock in sync",
        company_scoped=True,
        hint="Push available stock to your merchant-fulfilled Amazon listings on each sync.",
    )

    amazon_sync_error = Text(
        description="Last sync problem",
        company_scoped=True,
        readonly=True,
        hint="Why the last automatic sync did not complete. Cleared by the next one that does.",
    )

    # --- guards ----------------------------------------------------------------

    async def _is_amazon(self) -> bool:
        await self.fetch_related("module")
        return bool(self.module) and self.module.identifier == _MODULE

    def _amazon_configured(self) -> bool:
        return bool(
            self.amazon_lwa_client_id
            and self.amazon_lwa_client_secret
            and self.amazon_refresh_token
            and self.amazon_seller_id
            and self.amazon_marketplace
        )

    async def _get_client(self) -> SPAPIClient:
        """Build an SP-API client from this company's credentials. Raises a clear
        UserError when the connection isn't fully configured yet."""
        if not self._amazon_configured():
            raise UserError(
                t(
                    "Amazon isn't fully connected yet. Add your marketplace, Seller ID, and "
                    "Login-with-Amazon credentials in Integrations → Amazon."
                )
            )
        # Amazon has no test environment: every call is to the seller's real account (stock
        # levels, listings). A copy of the database must not reach it at all.
        await self.refuse_unless_live()
        env = env_ctx.get()
        return SPAPIClient(
            client_id=self.amazon_lwa_client_id,
            client_secret=self.amazon_lwa_client_secret,
            refresh_token=self.amazon_refresh_token,
            marketplace_id=MARKETPLACE_IDS.get(self.amazon_marketplace),
            seller_id=self.amazon_seller_id,
            marketplace_name=self.amazon_marketplace,
            token_cache=env.valstore(_MODULE),
        )

    async def enable_integration(self):
        """Validate the connection with a live token fetch before enabling, so a
        misconfigured account fails here (with Amazon's reason) rather than silently
        on the next cron run."""
        if await self._is_amazon():
            client = await self._get_client()
            try:
                await client.access_token()
            except AmazonSPAPIError as exc:
                raise UserError(
                    t("Couldn't connect to Amazon: {reason}", reason=exc.amazon_reason)
                )
        await super().enable_integration()

    # --- cron entry ------------------------------------------------------------

    async def sync_amazon(cls):
        """Recurring sync (named by the manifest's `cron_sync_method`; the base
        `cron_sync_all` calls it on the model class). Runs the automatic half of the
        integration — importing orders and pushing stock — for every company that has
        Amazon enabled and configured. Publishing is never automatic: that's a
        deliberate per-product decision.
        """
        base = await get_model("Integration").filter(identifier=_MODULE).first()
        if not base:
            return
        Company = get_model("Company")
        env = env_ctx.get()
        companies = await Company.filter(active=True).all()
        for company in companies:
            # `as_company` is the whole scoping verb: it sets the SELECTION (so this
            # company's company_scoped enabled flag + credentials load) AND the acting
            # company. Assigning `active_company_ids` by hand did only the first, leaving
            # `env.company_id` — which `_active_company_id()` below reads to pick the
            # warehouse — pointing at whoever ran the job, so a scheduler running as a
            # user imported every company's orders into that user's own warehouse.
            #
            # Each company's pass is one unit under its own savepoint. Catching the exception
            # alone did not isolate it: an import that failed half-way left a half-made order
            # in the job's transaction to commit with everything else, and a database error
            # poisoned the transaction for every company after it — so one broken account
            # stopped every company's orders arriving. Rolled back, a failed pass is simply
            # retried by the next run (the import re-reads its window and is idempotent through
            # the order mapping), and `last_synced_date` stays where it was for that company.
            #
            # Not raised at the end: a cron that raises rolls back its whole transaction, so
            # the healthy companies' orders would be discarded on every run for as long as one
            # company's credentials are broken.
            with as_company(company.id):
                integration = await get_model("Integration").filter(identifier=_MODULE).first()
                if not integration.enabled or not integration._amazon_configured():
                    continue
                try:
                    async with savepoint():
                        with elevate():
                            await integration.import_orders()
                            if integration.amazon_sync_stock:
                                await integration.push_inventory()
                        # "" and not None: writing None to a company_scoped field currently
                        # nulls EVERY company's value, wiping the other companies' errors.
                        await integration.update(
                            last_synced_date=datetime.now(timezone.utc), amazon_sync_error=""
                        )
                except Exception as exc:
                    logger.exception(
                        "%s: Amazon sync failed for company %s", env.db_name, company.id
                    )
                    # Said on the integration itself — a log line nobody reads is how a
                    # seller's orders stop arriving unnoticed.
                    with elevate():
                        await integration.update(amazon_sync_error=self_explaining_error(exc))

    async def sync_now(self):
        """The Integration form's 'Sync Now' button. For Amazon, sync also (re)publishes
        flagged products and refreshes listing status, so a manual sync is a full pass."""
        if await self._is_amazon():
            try:
                with elevate():
                    await self.import_orders()
                    await self.publish_listings()
                    if self.amazon_sync_stock:
                        await self.push_inventory()
            except AmazonSPAPIError as exc:
                raise UserError(self_explaining_error(exc))
            await self.update(last_synced_date=datetime.now(timezone.utc), amazon_sync_error="")
            return
        # Hand back what the next provider reports: Sync Now is one chain across every
        # installed provider, and a link that drops the result silences all the ones after it.
        return await super().sync_now()

    # =====================================================================
    # Flow 1 — import orders
    # =====================================================================

    async def import_orders(self) -> int:
        """Pull new/updated Amazon orders and materialise them as draft sales orders.

        Incremental on a per-company cursor (lastUpdatedAfter) so status changes are
        re-seen; the very first run reaches back `_FIRST_IMPORT_DAYS`. Orders are
        idempotent — an Amazon order id already mapped to a sales order is updated in
        place, never duplicated. Returns the number of orders touched.
        """
        env = env_ctx.get()
        store = env.valstore(_MODULE)
        company_id = self._active_company_id()
        cursor_key = f"orders_cursor:{company_id}"

        client = await self._get_client()
        last_cursor = await store.get(cursor_key)
        window_start = datetime.now(timezone.utc)

        window = (
            {"last_updated_after": last_cursor}
            if last_cursor
            else {"created_after": (window_start - timedelta(days=_FIRST_IMPORT_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")}
        )

        touched = 0
        token = None
        cutoff = None
        while True:
            payload = await client.search_orders(pagination_token=token, **window)
            cutoff = cutoff or payload.get("lastUpdatedBefore") or payload.get("createdBefore")
            for order in payload.get("orders") or []:
                if await self._upsert_order(client, order):
                    touched += 1
            token = (payload.get("pagination") or {}).get("nextToken")
            if not token:
                break

        # Advance to the cut-off Amazon actually applied (it trails "now" by a couple of
        # minutes); a small overlap on the next run is harmless because upsert is idempotent.
        next_cursor = cutoff or (window_start - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        await store.set(cursor_key, next_cursor, ttl=_CURSOR_TTL_S)
        return touched

    async def _upsert_order(self, client, order) -> bool:
        """Create or reconcile one Amazon order. Returns True if a local order was
        created or changed."""
        Mapper = get_model("IntegrationMapper")
        SaleOrder = get_model("SaleOrder")

        amazon_order_id = order.get("orderId")
        if not amazon_order_id:
            return False
        status = (order.get("fulfillment") or {}).get("fulfillmentStatus")

        existing = await Mapper.filter(
            integration=self, model="SaleOrder", remote_id=amazon_order_id
        ).first()
        if existing:
            # Already imported — only reconcile a cancellation (the one status change with
            # a local consequence). Everything else on Amazon's side is informational.
            if status == "CANCELLED":
                so = await SaleOrder.filter(id=int(existing.local_id)).first()
                if so and so.state not in ("Cancelled", "Done"):
                    await so.update(state="Cancelled")
                    return True
            return False

        if status in _SKIP_ORDER_STATUSES:
            # Not yet a real, fulfillable order (or already dead) — skip; a later status
            # change will bring it in on the next incremental pull.
            return False

        if "orderItems" not in order:
            order = await client.get_order(amazon_order_id)
        items = order.get("orderItems") or []
        currency_code = self._order_currency(order)
        pricelist = await self._resolve_pricelist(currency_code)
        inclusive = await self._prices_include_tax(order, currency_code)

        lines = []
        shipping_total = 0.0
        for item in items:
            product = item.get("product") or {}
            qty = float(item.get("quantityOrdered") or 0)
            if qty <= 0:
                continue
            title = product.get("title") or product.get("sellerSku") or t("Amazon item")
            variant = await self._resolve_variant_by_sku(product.get("sellerSku"), title)
            amounts = self._item_amounts(item, qty, inclusive)
            shipping_total += amounts["shipping"]
            line = {
                "product_variant": variant.id,
                "description": title,
                "quantity": qty,
                "unit_price": amounts["unit_net"],
            }
            if amounts["facilitator"]:
                # Amazon collected and remits this tax itself (marketplace facilitator), so it
                # is not the seller's to charge or declare.
                line["taxes"] = [["clear"]]
            lines.append((line, amounts))
        if not lines:
            return False
        if shipping_total:
            shipping = await self._shipping_variant()
            lines.append(({
                "product_variant": shipping.id,
                "description": t("Amazon shipping"),
                "quantity": 1.0,
                "unit_price": round(shipping_total, 4),
                "is_shipping_line": True,
                "taxes": [["clear"]],
            }, None))

        contact, delivery = await self._resolve_contacts(order)
        vals = {
            "contact": contact.id,
            "pricelist": pricelist.id,
            "origin": t("Amazon {order_id}", order_id=amazon_order_id),
            "lines": [["create", line] for line, _ in lines],
        }
        if delivery:
            vals["delivery_address"] = delivery.id
        order_rec = (await SaleOrder.create(**vals))[0]
        await self._apply_inclusive_prices(order_rec, [amounts for _, amounts in lines])

        await Mapper.create(
            integration=self,
            model="SaleOrder",
            local_id=str(order_rec.id),
            remote_id=amazon_order_id,
        )

        # Confirming commits stock + creates a delivery — a real consequence, so it is a
        # deliberate step. Only auto-confirm when the seller opted in.
        if self.amazon_auto_confirm:
            await order_rec.action_confirm()
        return True

    # --- money ---------------------------------------------------------------------

    @staticmethod
    def _money(value) -> float:
        try:
            return float((value or {}).get("amount") or 0)
        except (TypeError, ValueError):
            return 0.0

    def _order_currency(self, order) -> str:
        grand = (order.get("proceeds") or {}).get("grandTotal") or {}
        if grand.get("currencyCode"):
            return grand["currencyCode"]
        for item in order.get("orderItems") or []:
            for money in ((item.get("product") or {}).get("price") or {}).get("unitPrice"), \
                    (item.get("proceeds") or {}).get("proceedsTotal"):
                if money and money.get("currencyCode"):
                    return money["currencyCode"]
        return self._marketplace_currency()

    async def _prices_include_tax(self, order, currency_code) -> bool:
        """Whether this order's ITEM amounts already contain the tax Amazon reports.

        Read from the order where it can tell: when the order's proceeds add up WITHOUT the
        TAX category, TAX was already inside the item amounts. Otherwise the marketplace
        decides — every marketplace we connect displays tax-inclusive prices except the US
        and Canada.
        """
        proceeds = order.get("proceeds") or {}
        breakdowns = proceeds.get("breakdowns") or []
        tax = sum(self._money(b.get("subtotal")) for b in breakdowns if b.get("type") == "TAX")
        grand = proceeds.get("grandTotal")
        if tax and grand:
            # "Adds up" in the order currency's own step — a fixed cent is wrong for a
            # zero-decimal (JPY) or three-decimal marketplace currency.
            currency = await get_model("Currency").filter(name=currency_code).include_archived().first()
            total = self._money(grand)
            everything = sum(self._money(b.get("subtotal")) for b in breakdowns)
            if money_is_zero(total - everything, currency):
                return False
            if money_is_zero(total - (everything - tax), currency):
                return True
        name = self.amazon_marketplace or ""
        return not ("United States" in name or "Canada" in name)

    def _item_amounts(self, item, qty, inclusive) -> dict:
        """One item's net unit price (tax excluded), gross unit price, buyer-paid shipping
        (net), and whether Amazon remitted its tax as marketplace facilitator."""
        sub = {"ITEM": 0.0, "SHIPPING": 0.0, "DISCOUNT": 0.0}
        item_tax = shipping_tax = 0.0
        breakdowns = (item.get("proceeds") or {}).get("breakdowns") or []
        for b in breakdowns:
            kind = b.get("type")
            if kind in sub:
                sub[kind] += self._money(b.get("subtotal"))
            elif kind == "TAX":
                for d in b.get("detailedBreakdowns") or []:
                    if d.get("subtype") == "ITEM":
                        item_tax += self._money(d.get("value"))
                    elif d.get("subtype") == "SHIPPING":
                        shipping_tax += self._money(d.get("value"))
        if not breakdowns:
            # No proceeds released (e.g. the role or the order state withholds them): the
            # listed unit price is the best record of what the buyer pays.
            sub["ITEM"] = self._money(((item.get("product") or {}).get("price") or {}).get("unitPrice")) * qty
        # A discount reduces the item; Amazon's sign convention is not relied on.
        gross_line = sub["ITEM"] - abs(sub["DISCOUNT"])
        net_line = gross_line - item_tax if inclusive else gross_line
        shipping = sub["SHIPPING"] - shipping_tax if inclusive else sub["SHIPPING"]
        collections = (item.get("tax") or {}).get("taxCollections") or []
        facilitator = any((c.get("model") or "").upper() == "MARKETPLACE_FACILITATOR" for c in collections)
        return {
            "unit_net": round(net_line / qty, 4) if qty else net_line,
            "unit_gross": round((net_line + item_tax) / qty, 4) if qty else net_line + item_tax,
            "shipping": shipping,
            "facilitator": facilitator,
        }

    async def _apply_inclusive_prices(self, order_rec, amounts_per_line):
        """A line priced with a tax that is computed INCLUSIVE of the unit price must carry
        the gross price, or the tax is taken out of an already-net amount and the order
        totals less than the buyer paid."""
        await order_rec.fetch_related("lines", "lines__taxes")
        product_lines = [line for line in order_rec.lines if not line.is_shipping_line]
        for line, amounts in zip(product_lines, [a for a in amounts_per_line if a]):
            if any(tax.computation_method == "Inclusive" for tax in (line.taxes or [])):
                await line.update(unit_price=amounts["unit_gross"])

    async def _resolve_pricelist(self, currency_code=None):
        """The price list an Amazon order is booked on — it sets the order's currency, so it
        must be in the currency Amazon charged. The configured Amazon price list when it
        matches, else the company's default when it matches, else any active price list in
        that currency. None of them: the order cannot be booked correctly, and saying so beats
        recording euros as dollars."""
        await self.fetch_related("amazon_pricelist", "amazon_pricelist__currency")
        candidates = []
        if self.amazon_pricelist:
            candidates.append(self.amazon_pricelist)
        default = await get_model("SaleOrder").get_default_pricelist()
        if default:
            candidates.append(default)
        if currency_code is None:
            return candidates[0] if candidates else None
        for pricelist in candidates:
            await pricelist.fetch_related("currency")
            if pricelist.currency and pricelist.currency.name == currency_code:
                return pricelist
        match = await get_model("Pricelist").filter(currency__name=currency_code, active=True).first()
        if match:
            return match
        raise UserError(t(
            "Amazon orders are charged in {currency}, but no active price list uses {currency}. "
            "Add one (and set it as the Amazon price list) to import them.",
            currency=currency_code,
        ))

    async def _shipping_variant(self):
        """The service product shipping charges are booked against — one per database,
        found again by its mapping rather than by name."""
        Mapper = get_model("IntegrationMapper")
        mapped = await Mapper.filter(integration=self, model="Product", remote_id="amazon_shipping").first()
        if mapped:
            variant = await get_model("ProductVariant").filter(id=int(mapped.local_id)).first()
            if variant:
                return variant
        product = (await get_model("Product").create(
            name=t("Amazon shipping"), supply_type="Services", sale_allowed=True, track_inventory=False,
        ))[0]
        await product.fetch_related("variants")
        variant = product.variants[0]
        await Mapper.create(integration=self, model="Product", local_id=str(variant.id), remote_id="amazon_shipping")
        return variant

    # --- buyer ----------------------------------------------------------------------

    async def _resolve_contacts(self, order):
        """The customer and ship-to address for an order.

        Amazon releases buyer and recipient details only to applications holding its
        restricted PII roles. With them, the buyer is keyed on the (anonymised, stable) buyer
        email and the order gets its real delivery address. Without them, orders book against
        one shared "Amazon Customer" — Amazon has withheld who and where, so nothing is
        invented."""
        Mapper = get_model("IntegrationMapper")
        Contact = get_model("Contact")

        buyer = order.get("buyer") or {}
        address = (order.get("recipient") or {}).get("deliveryAddress") or {}
        email = buyer.get("buyerEmail")
        name = buyer.get("buyerName") or address.get("name")

        key = email or "amazon_marketplace_buyer"
        contact = None
        mapped = await Mapper.filter(integration=self, model="Contact", remote_id=key).first()
        if mapped:
            contact = await Contact.filter(id=int(mapped.local_id)).first()
        if not contact:
            contact = (await Contact.create(
                name=(name if email else None) or t("Amazon Customer"),
                email=email or None,
                is_customer=True,
            ))[0]
            await Mapper.create(integration=self, model="Contact", local_id=str(contact.id), remote_id=key)

        delivery = None
        if address.get("addressLine1"):
            country = None
            # Amazon names the country by ISO alpha-2 ("US") and the region by its own code ("WA")
            # or, in some marketplaces, its name. `Country.code` holds alpha-3 and a state's code
            # is ISO 3166-2 ("US-WA"), so both are looked up the way they are stored.
            if address.get("countryCode"):
                country = await get_model("Country").by_alpha_2(address["countryCode"])
            state = None
            region = (address.get("stateOrRegion") or "").strip()
            if country and region:
                state = await get_model("CountryState").filter(
                    Q(country=country.id)
                    & (Q(code__in=[region.upper(), f"{country.iso_alpha_2()}-{region.upper()}"])
                       | Q(name__iexact=region))
                ).first()
            street2 = ", ".join(p for p in (address.get("addressLine2"), address.get("addressLine3")) if p)
            delivery = (await Contact.create(
                parent=contact.id,
                name=address.get("name") or contact.name,
                street=address.get("addressLine1"),
                street2=street2 or None,
                city=address.get("city") or address.get("municipality"),
                zip=address.get("postalCode"),
                state=state.id if state else None,
                country=country.id if country else None,
                phone=address.get("phone"),
                is_shipping=True,
                saved=False,
            ))[0]
        return contact, delivery

    async def _resolve_variant_by_sku(self, sku, title):
        """Map an Amazon SellerSKU to a local product variant (by SKU / default_code).
        When the SKU is unknown locally, create a lightweight product so the order line
        is real and the product surfaces for the seller to complete later."""
        ProductVariant = get_model("ProductVariant")
        if sku:
            variant = await ProductVariant.filter(default_code=sku).first()
            if variant:
                return variant
        # Unknown SKU — create a product (auto-creates its default variant). Marked
        # sellable so it behaves like any other catalogue item.
        created = await ProductVariant.create(
            name=title,
            default_code=sku or None,
            sale_allowed=True,
        )
        return created[0]

    # =====================================================================
    # Flow 2 — push inventory (merchant-fulfilled only)
    # =====================================================================

    async def push_inventory(self, variants=None) -> int:
        """Push warehouse-available stock to published, merchant-fulfilled listings.

        FBA listings are Amazon-managed and skipped (we never push a quantity Amazon
        owns). Quantity is the available stock in the configured warehouse, minus the
        safety-stock buffer. Returns the number of listings pushed.
        """
        client = await self._get_client()
        ProductVariant = get_model("ProductVariant")
        warehouse = await self._resolve_warehouse()

        if variants is None:
            variants = await ProductVariant.filter(
                amazon_publish=True, amazon_state="Listed"
            ).all()

        pushed = 0
        for variant in variants:
            if variant.amazon_fulfillment == "FBA":
                continue
            sku = variant.default_code
            if not sku:
                continue
            qty = await self._warehouse_available(variant, warehouse)
            product_type = variant.amazon_product_type or "PRODUCT"
            try:
                await client.set_fbm_quantity(sku, product_type=product_type, quantity=qty)
                await variant.update(
                    amazon_synced_qty=qty,
                    amazon_last_synced=datetime.now(timezone.utc),
                    amazon_issue="",
                )
                pushed += 1
            except AmazonSPAPIError as exc:
                await variant.update(amazon_state="Error", amazon_issue=exc.amazon_reason)
        return pushed

    async def _warehouse_available(self, variant, warehouse) -> int:
        """Available (on-hand minus reservations) for a variant within one warehouse,
        less the safety-stock buffer. Amazon quantities are integral."""
        StockLevel = get_model("StockLevel")
        StockReservation = get_model("StockReservation")

        on_hand = (
            await StockLevel.physical(
                product_variant=variant, location__warehouse=warehouse
            ).sum("quantity")
            or 0
        )
        active_states = ["Reserved", "Partially Consumed"]
        reserved = (
            await StockReservation.filter(
                product_variant=variant,
                stock_level__location__warehouse=warehouse,
                state__in=active_states,
            ).sum("quantity")
            or 0
        )
        consumed = (
            await StockReservation.filter(
                product_variant=variant,
                stock_level__location__warehouse=warehouse,
                state__in=active_states,
            ).sum("quantity_consumed")
            or 0
        )
        available = on_hand - (reserved - consumed) - (self.amazon_safety_stock)
        return int(max(0, available))

    async def _resolve_warehouse(self):
        """The warehouse Amazon ships from: the configured one, else the company's
        main warehouse."""
        await self.fetch_related("amazon_warehouse")
        if self.amazon_warehouse:
            return self.amazon_warehouse
        wh = await get_model("Warehouse").main_for_company(self._active_company_id())
        if not wh:
            raise UserError(
                t("No warehouse is set up to sell from on Amazon. Create a warehouse first.")
            )
        return wh

    # =====================================================================
    # Flow 3 — publish listings
    # =====================================================================

    async def publish_listings(self, variants=None) -> int:
        """Publish every flagged product that isn't cleanly listed yet. Called by the
        manual Sync; individual products are published from their own form button."""
        ProductVariant = get_model("ProductVariant")
        if variants is None:
            variants = await ProductVariant.filter(
                amazon_publish=True,
                amazon_state__in=["Not Listed", "Error", "Needs ID"],
            ).all()
        count = 0
        for variant in variants:
            await self.publish_variant(variant)
            count += 1
        return count

    async def publish_variant(self, variant) -> None:
        """Publish (create or replace) one product as an Amazon listing.

        Resolves the identifier in order barcode → manual ASIN → clear error, so a
        product that can't be matched lands in 'Needs an ID' with an actionable message
        instead of failing silently. Amazon's own rejection reasons are stored verbatim
        on the variant for the 'Needs attention' view.
        """
        client = await self._get_client()
        sku = variant.default_code
        if not sku:
            await variant.update(
                amazon_state="Error",
                amazon_issue=t("This product has no SKU (internal reference). Add one to list it on Amazon."),
            )
            return
        if not variant.barcode and not variant.amazon_asin:
            await variant.update(
                amazon_state="Needs ID",
                amazon_issue=t(
                    "No barcode and no ASIN. Add an ASIN to match an existing Amazon page, "
                    "or a UPC/EAN barcode to create a new one."
                ),
            )
            return

        try:
            price = await self._resolve_price(variant)
        except UserError as exc:
            await variant.update(amazon_state="Error", amazon_issue=str(exc))
            return
        product_type = await self._resolve_product_type(client, variant)
        attributes = self._build_listing_attributes(variant, price, product_type)

        try:
            result = await client.put_listings_item(
                sku, product_type=product_type, attributes=attributes
            )
        except AmazonSPAPIError as exc:
            await variant.update(
                amazon_state="Error", amazon_issue=exc.amazon_reason, amazon_product_type=product_type
            )
            return

        status = (result.get("status") or "").upper()
        errors = [i for i in (result.get("issues") or []) if i.get("severity") == "ERROR"]
        if errors:
            await variant.update(
                amazon_state="Error",
                amazon_issue=errors[0].get("message") or t("Amazon rejected the listing."),
                amazon_product_type=product_type,
            )
            return

        # ACCEPTED (or accepted-with-warnings): the listing is live/queued. Pull the
        # assigned ASIN + fulfillment channel back so the product reflects reality.
        await variant.update(
            amazon_state="Listed",
            amazon_issue="",
            amazon_publish=True,
            amazon_product_type=product_type,
        )
        await self._refresh_listing_state(client, variant, sku)

    async def _refresh_listing_state(self, client, variant, sku) -> None:
        """Read the seller's own listing back and store its ASIN + fulfillment channel
        so the product shows the real, Amazon-side state."""
        try:
            listing = await client.get_listings_item(sku)
        except AmazonSPAPIError:
            return
        if not listing:
            return
        summaries = listing.get("summaries") or []
        asin = summaries[0].get("asin") if summaries else None
        fulfillment = self._detect_fulfillment(listing)
        vals = {}
        if asin and asin != variant.amazon_asin:
            vals["amazon_asin"] = asin
        if fulfillment and fulfillment != variant.amazon_fulfillment:
            vals["amazon_fulfillment"] = fulfillment
        if vals:
            await variant.update(**vals)

    @staticmethod
    def _detect_fulfillment(listing) -> str:
        """FBM when the seller controls fulfillment availability; FBA when Amazon does.
        Amazon reports FBA availability with the AMAZON channel code."""
        fa = listing.get("fulfillmentAvailability") or []
        for entry in fa:
            code = (entry.get("fulfillmentChannelCode") or "").upper()
            if code in ("AMAZON", "AMAZON_NA", "AFN"):
                return "FBA"
        return "FBM"

    async def _resolve_price(self, variant) -> float:
        """Price to list at: the product's Amazon override if set, else the configured
        price list, else the product's sale price. The override is a visible field on
        the product — the seller's explicit pricing decision."""
        if variant.amazon_price:
            return float(variant.amazon_price)
        # A listing is priced in the marketplace's currency, so the price list must be too.
        pricelist = await self._resolve_pricelist(self._marketplace_currency())
        if pricelist:
            price = await pricelist.get_product_price(variant, quantity=1.0)
            if price:
                return float(price)
        return float(await variant.get_sale_price() or 0.0)

    async def _resolve_product_type(self, client, variant) -> str:
        """A valid Amazon product type is required to publish. Reuse a previously
        resolved one; else search the marketplace's product-type definitions by the
        product name; else fall back to the generic PRODUCT type (Amazon will report
        any missing required attributes as listing issues, which surface as 'needs
        attention')."""
        if variant.amazon_product_type:
            return variant.amazon_product_type
        try:
            result = await client.search_product_types(keywords=variant.name)
            types = result.get("productTypes") or []
            if types:
                return types[0].get("name") or "PRODUCT"
        except AmazonSPAPIError:
            pass
        return "PRODUCT"

    def _build_listing_attributes(self, variant, price, product_type) -> dict:
        """Assemble the SP-API listing attribute map: condition, price, availability,
        title, and the product identifier (barcode as UPC/EAN, or the seller-supplied
        ASIN to match an existing catalogue item).

        This is the common, product-type-agnostic core. Amazon validates it against the
        specific product type's schema and returns any missing required attributes as
        listing issues — which we surface on the product rather than guessing every
        category's bespoke requirements here.
        """
        marketplace_id = MARKETPLACE_IDS.get(self.amazon_marketplace)
        currency = self._marketplace_currency()

        language_tag = self._marketplace_language_tag()
        attributes = {
            "condition_type": [{"value": "new_new", "marketplace_id": marketplace_id}],
            # item_name requires a language_tag (e.g. en_US) — Amazon rejects the listing
            # on most product types without it.
            "item_name": [
                {"value": variant.name, "language_tag": language_tag, "marketplace_id": marketplace_id}
            ],
            "purchasable_offer": [
                {
                    "marketplace_id": marketplace_id,
                    "currency": currency,
                    "our_price": [{"schedule": [{"value_with_tax": round_price(price, currency)}]}],
                }
            ],
            "fulfillment_availability": [
                {"fulfillment_channel_code": "DEFAULT", "quantity": 0}
            ],
        }
        if variant.amazon_asin:
            # Match an existing catalogue item directly.
            attributes["merchant_suggested_asin"] = [
                {"value": variant.amazon_asin, "marketplace_id": marketplace_id}
            ]
        elif variant.barcode:
            attributes["externally_assigned_product_identifier"] = [
                {"type": self._barcode_type(variant.barcode), "value": variant.barcode,
                 "marketplace_id": marketplace_id}
            ]
        return attributes

    @staticmethod
    def _barcode_type(barcode) -> str:
        """Infer the GTIN type from the barcode length (12=UPC, 13=EAN, 14=GTIN)."""
        digits = "".join(ch for ch in str(barcode) if ch.isdigit())
        return {12: "upc", 13: "ean", 14: "gtin"}.get(len(digits), "ean")

    def _marketplace_currency(self) -> str:
        """The listing currency for the seller's marketplace (Amazon prices are in the
        marketplace's own currency)."""
        name = self.amazon_marketplace or ""
        if "United States" in name:
            return "USD"
        if "Canada" in name:
            return "CAD"
        if "Mexico" in name:
            return "MXN"
        if "United Kingdom" in name:
            return "GBP"
        if "Japan" in name:
            return "JPY"
        if "Australia" in name:
            return "AUD"
        if "India" in name:
            return "INR"
        if "United Arab Emirates" in name:
            return "AED"
        # Every euro-zone marketplace (DE/FR/IT/ES/NL) lists in EUR.
        return "EUR"

    def _marketplace_language_tag(self) -> str:
        """The primary listing language tag for the seller's marketplace (required on
        localized listing attributes like item_name)."""
        name = self.amazon_marketplace or ""
        for key, tag in (
            ("United States", "en_US"),
            ("Canada", "en_CA"),
            ("Mexico", "es_MX"),
            ("United Kingdom", "en_GB"),
            ("Germany", "de_DE"),
            ("France", "fr_FR"),
            ("Italy", "it_IT"),
            ("Spain", "es_ES"),
            ("Netherlands", "nl_NL"),
            ("Australia", "en_AU"),
            ("Japan", "ja_JP"),
            ("India", "en_IN"),
            ("United Arab Emirates", "en_AE"),
        ):
            if key in name:
                return tag
        return "en_US"

    # =====================================================================
    # Flow 4 — import existing listings
    # =====================================================================

    async def import_listings(self) -> int:
        """Pull the seller's existing Amazon listings onto local products.

        Uses the Merchant Listings report (the SP-API's supported way to enumerate a
        seller's own listings): request the report, wait for it to finish, download the
        tab-separated document, and match each row's SKU to a local product (creating a
        draft product when the SKU is new). Returns the number of listings imported.
        """
        client = await self._get_client()
        rows = await client.fetch_merchant_listings()
        imported = 0
        for row in rows:
            sku = row.get("seller-sku") or row.get("sku")
            if not sku:
                continue
            variant = await self._resolve_variant_by_sku(sku, row.get("item-name") or sku)
            asin = row.get("asin1") or row.get("asin")
            # The report's fulfillment column has documented per-locale spelling variance.
            channel = (row.get("fulfillment-channel") or row.get("fulfilment-channel") or "").upper()
            fulfillment = "FBA" if channel and channel not in ("DEFAULT", "MFN") else "FBM"
            vals = {
                "amazon_publish": True,
                "amazon_state": "Listed",
                "amazon_fulfillment": fulfillment,
            }
            if asin:
                vals["amazon_asin"] = asin
            await variant.update(**vals)
            imported += 1
        return imported

    # --- misc ------------------------------------------------------------------

    @staticmethod
    def _active_company_id():
        """The company being acted for. `env.company_id` already falls back to the single
        explicitly-scoped selection in user-less contexts (the sync cron runs under
        `as_company`), so preferring `active_company_ids[0]` only ever meant picking an
        arbitrary ticked company — which selected another company's warehouse."""
        return env_ctx.get().company_id
