# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ProductConfigurator(Model):
    """Answer the question a configurable product asks: which one?

    A product that comes in several forms (T-Shirt: Colour, Size, Gift-wrap, Engraving)
    cannot be ordered by naming it — someone has to choose. Picking it on an order line
    opens this, one group of visible options per attribute, and ``action_add`` funnels the
    chosen values through ``Product.get_or_create_variant`` (which finds or materializes
    the variant for the Always/Dynamic choices) and hands the answers back to the line.

    It is a SCRATCHPAD, and only that. It holds a half-made selection — the state that has
    nowhere to live on a line, because a partial combination has no variant — and returns
    the finished one. It writes no line and saves nothing: the row that opened it merges
    the answers and derives everything else through its own computes, so a
    configured line is built exactly like one picked straight from the grid. Computing
    those derivations here instead is what shipped lines with no UoM, no taxes and no cost.

    Opened by ``SaleOrderLine.on_product_template_change`` when a picked product still has
    a question outstanding, and by a line's "Edit Configuration" row action, which hands
    over the answers the row on screen currently holds (``default_values`` /
    ``default_custom_values`` / ``default_quantity``) so the groups open on them. They come
    from the ROW, never from the stored line: the line being edited may not be saved yet
    (a line just added to a quote, or to a confirmed order), and a saved one may carry
    edits the database has not seen.
    """

    _transient = True
    _verbose_name = "Configure Product"

    # Pricing context — the list, customer and date the preview prices against, and the
    # currency it is shown in. Carried HERE, handed over by the row that opens the drawer,
    # rather than reached through the order: a quotation that has never been saved has no
    # order to reach, and that is the first line of every new quote. Reaching through it
    # priced that line off the list price and showed it with no currency and no rounding.
    # Not required — a caller with nothing to offer still gets a list-price preview.
    pricelist = ManyToOne(
        "Pricelist",
        related_name="product_configurators",
        description="Pricelist",
        on_delete="SET NULL",
    )
    contact = ManyToOne(
        "Contact",
        related_name="product_configurators",
        description="Customer",
        on_delete="SET NULL",
    )
    date = Date(description="Date")
    product = ManyToOne(
        "Product",
        related_name="configurators",
        required=True,
        description="Product",
        on_delete="CASCADE",
        hint="The configurable product to build",
    )
    config_lines = OneToMany(
        "ProductConfiguratorLine",
        related_name="configurator",
        description="Attributes",
        clone=True,
    )
    quantity = Float(default=1.0, required=True, description="Quantity", precision="uom__rounding", suffix_field="uom")
    unit_price = Monetary(
        default=0.0,
        description="Unit Price",
        calculate="compute_unit_price",
        store=False,
        currency_field="currency",
    )
    # The currency the preview is in: the pricelist's — exactly as SaleOrder.currency is, so
    # it is the currency the line will be priced in — else the company's, which is what the
    # list price the preview falls back to is held in.
    currency = ManyToOne(
        "Currency",
        related_name="product_configurators",
        description="Currency",
        calculate="compute_currency",
        store=False,
        on_delete="SET NULL",
    )

    @Model.calculate("pricelist", "pricelist__currency")
    async def compute_currency(self):
        company_currency = None
        for rec in self:
            if rec.pricelist and rec.pricelist.currency:
                rec.currency = rec.pricelist.currency
            else:
                if company_currency is None:
                    company_currency = await get_user_company_currency(rec)
                rec.currency = company_currency
    # Unit the quantities on this record are measured in — derived from the product so
    # an amount is never shown as a bare number in a unit the reader has to guess.
    uom = ManyToOne(
        "UoM",
        related_name="product_configurators",
        description="Unit of Measure",
        related_field="product__uom",
        store=False,
        on_delete="SET NULL",
    )

    # What is being configured, shown rather than asked for — the product is settled before
    # this opens (it is what was picked on the line), so a picker here would be a second
    # place to change it and a second thing to keep in step with the row.
    image = File(
        related_field="product__image",
        store=False,
        public=True,
        description="Image",
    )
    # Its NAME as plain text. Rendering the relation itself readonly draws a link into the
    # record — correct on a form where the reader might want to go there, wrong at the top
    # of a drawer whose whole subject is that product: it reads as somewhere to click
    # instead of as a heading, and takes a field caption and an info dot with it.
    product_name = Char(
        related_field="product__name",
        store=False,
        description="Product",
    )
    product_description = Text(
        related_field="product__sale_description",
        store=False,
        description="Description",
    )

    # Everything the selection surface needs to draw itself, recomputed on every change.
    # It exists because a grid of dropdowns cannot answer the two questions that matter
    # while configuring: how does this attribute WANT to be shown (a colour wants swatches,
    # a two-way choice wants pills), and which options are still REACHABLE. Availability in
    # particular has to be decided here — the product's configuration rules own that answer,
    # and a second implementation in the client is one that can disagree.
    selection_schema = JSON(
        default={},
        store=False,
        calculate="compute_selection_schema",
        description="Selection Schema",
    )
    # Whether every question has an answer. Gates the submit button, so an incomplete
    # configuration is refused before the round trip rather than by a UserError after it.
    # NOT a substitute for the checks in action_add — those stay, because the client is
    # not where correctness lives.
    is_complete = Boolean(
        default=False,
        store=False,
        calculate="compute_is_complete",
        description="Ready",
    )

    async def _chosen_by_line(self):
        """The current selection as attribute-line id -> chosen value id, plus the row each
        line is answered by. Shared by the schema and the completeness check so the two
        cannot read the selection differently.

        A row identifies its attribute line by `attribute_line` when it has one, and by its
        POSITION when it does not — the rows are built one per configurable attribute line,
        in that order, so position carries the same information. The fallback matters
        because a row that has been out to the client and back may return carrying only the
        answer: serialization is path-aware, so whether `attribute_line` survives depends on
        the view asking for it. Keying solely on the relation meant a stripped row could not
        be attributed, every group reported nothing selected, and the surface refused to
        write — the whole feature silently dead, with the answers sitting right there in the
        payload.
        """
        await self.fetch_related("config_lines", "product")
        ordered_lines = (
            await self.product.get_configurable_attribute_lines() if self.product else []
        )
        chosen = {}
        rows = {}
        for index, line in enumerate(self.config_lines or []):
            await line.fetch_related("attribute_line", "value")
            if line.attribute_line:
                line_id = line.attribute_line.id
            elif index < len(ordered_lines):
                line_id = ordered_lines[index].id
            else:
                continue
            rows[line_id] = (index, line)
            if line.value:
                chosen[line_id] = line.value.id
        return chosen, rows

    @Model.calculate("product", "config_lines", "config_lines__value", "config_lines__custom_value")
    async def compute_selection_schema(self):
        """One entry per attribute: its label, how it wants to be shown, its options with
        swatch/custom flags and reachability, and which one is currently chosen."""
        for rec in self:
            if not rec.product:
                rec.selection_schema = {"groups": []}
                continue

            chosen, rows = await rec._chosen_by_line()
            available = await rec.product.available_values(chosen)

            groups = []
            for line in await rec.product.get_configurable_attribute_lines():
                await line.fetch_related("attribute", "value_ids")
                index, row = rows.get(line.id, (None, None))
                reachable = set(available.get(line.id) or [])
                groups.append(
                    {
                        # Which row of config_lines this group's answer is written into —
                        # the surface reads from here but writes through the ordinary
                        # relational field, so pricing and validation are untouched.
                        "rowIndex": index,
                        "lineId": line.id,
                        "name": line.attribute.name if line.attribute else "",
                        "displayType": (line.attribute.display_type if line.attribute else None) or "Radio",
                        "selected": chosen.get(line.id),
                        "customText": row.custom_value if row else None,
                        "values": [
                            {
                                "id": value.id,
                                "name": value.name,
                                "htmlColor": value.html_color or "",
                                "isCustom": bool(value.is_custom),
                                "available": value.id in reachable,
                                # What picking this option adds. Master data, not a
                                # pricelist output — so it is what the option COSTS, not
                                # necessarily what the line's price moves by once a
                                # quantity break or a currency is in play. The one figure
                                # that is authoritative stays the Unit Price below, which
                                # is computed the way the saved line is.
                                "priceExtra": value.price_extra,
                            }
                            for value in (line.value_ids or [])
                        ],
                    }
                )
            rec.selection_schema = {"groups": groups}

    @Model.calculate("product", "config_lines", "config_lines__value", "config_lines__custom_value")
    async def compute_is_complete(self):
        """Every attribute answered, and every custom option given its text."""
        for rec in self:
            if not rec.product:
                rec.is_complete = False
                continue
            chosen, rows = await rec._chosen_by_line()
            lines = await rec.product.get_configurable_attribute_lines()
            complete = True
            for line in lines:
                if line.id not in chosen:
                    complete = False
                    break
                _, row = rows.get(line.id, (None, None))
                if row is not None:
                    await row.fetch_related("value")
                    if row.value and row.value.is_custom and not (row.custom_value or "").strip():
                        complete = False
                        break
            rec.is_complete = complete and bool(lines)

    @Model.calculate("product", "quantity", "config_lines", "config_lines__value")
    async def compute_unit_price(self):
        """Live preview of the price the line will carry — the same formula the save uses.

        It used to approximate: template base price plus every chosen surcharge. The save
        computed something else entirely (variant list price, pricelist-adjusted, plus every
        surcharge again), so the number the user watched while choosing was not the number
        they got — and both were wrong in different directions. Both now call
        ``_configured_price``; there is one formula.
        """
        for rec in self:
            if not rec.product:
                rec.unit_price = 0.0
                continue
            values = []
            for cl in rec.config_lines or []:
                await cl.fetch_related("value")
                if cl.value:
                    values.append(cl.value)
            # find_variant, never get_or_create_variant: the preview re-runs on every click
            # and must not materialize a variant for a combination the user is only browsing.
            variant, variant_values, no_variant_values = await rec.product.find_variant(values)
            rec.unit_price = await rec._configured_price(
                variant, variant_values, no_variant_values, rec.quantity or 1.0
            )

    async def _configured_price(self, variant, variant_values, no_variant_values, quantity):
        """THE unit price of a configured product. One implementation, two callers.

        ``base`` is the price of the variant-defining combination, and it ALREADY contains
        those values' surcharges — ``ProductVariant.get_sale_price`` sums them into the list
        price, and a pricelist rule derives from that same list price. So only the Never-mode
        values may be added on top. Adding every chosen value here counted the variant-defining
        ones twice: base 20 + Red 5 (variant-defining) + Gift 3 (Never) saved as 33, not 28.

        Quantity is passed through because the pricelist prices on it — a quantity break is
        part of the answer, so a preview computed at qty 1 would misreport a line of 50.
        """
        await self.fetch_related("product", "pricelist", "contact")
        pricelist = self.pricelist

        # The combination's list price, computed from the chosen values rather than read off
        # a row — so the answer does not depend on whether that row happens to exist yet.
        list_price = await self.product.list_price_for_combination(variant_values)

        if variant is None:
            # A Dynamic combination nobody has ordered has no row, and the preview must not
            # create one. Price a stand-in carrying the product: it holds no id, so a
            # variant-targeted rule cannot match it — correct, since a rule cannot target a
            # variant that does not exist — while product, category and all-products rules
            # apply exactly as they will once it is materialized. Its own values are not
            # readable (fetch_related returns nothing for an unsaved record), which is why
            # the list price is passed in rather than derived from it.
            variant = await get_model("ProductVariant").new({"product": self.product})

        if pricelist:
            base = await pricelist.get_product_price(
                variant,
                quantity=quantity or 1.0,
                as_of_date=self.date,
                contact=self.contact,
                list_price=list_price,
            )
        else:
            base = list_price

        return (base or 0.0) + sum(v.price_extra for v in no_variant_values)

    async def _default_get(cls, context: dict = None) -> dict:
        """Seed the grid: one row per configurable attribute line of the product.

        ``default_product`` names the product. Adding a line stops there — every row opens
        blank. Editing one also passes the answers it holds: ``default_values`` (the ids of
        every chosen value, variant-defining and line-carried alike), ``default_custom_values``
        (``{value_id: text}``) and ``default_quantity``; each row opens on whichever of
        those values belongs to it."""
        defaults = await super()._default_get(context or {})
        context = context or {}

        product = None
        product_id = context.get("default_product")
        if product_id:
            product = await get_model("Product").filter(id=product_id).first()

        preselect = {}  # attribute_line_id -> value_id
        custom = {str(k): v for k, v in (context.get("default_custom_values") or {}).items()}
        if context.get("default_quantity"):
            defaults["quantity"] = context["default_quantity"]
        chosen = set(context.get("default_values") or [])
        if product is not None and chosen:
            for cl_line in await product.get_configurable_attribute_lines():
                for v in cl_line.value_ids or []:
                    if v.id in chosen:
                        preselect[cl_line.id] = v.id
                        break

        if product is not None:
            defaults["product"] = product.id
            defaults["config_lines"] = await cls._build_config_lines(product, preselect=preselect, custom=custom)

        return defaults

    async def _build_config_lines(cls, product, preselect=None, custom=None):
        """Construct the in-memory grid rows for a product's configurable attributes."""
        preselect = preselect or {}
        custom = custom or {}
        ConfigLine = get_model("ProductConfiguratorLine")
        AttributeValue = get_model("ProductAttributeValue")
        rows = []
        for line in await product.get_configurable_attribute_lines():
            value_id = preselect.get(line.id)
            # Relations are seeded with the RECORD, never its id: an id hydrates into an
            # {id}-only stub with no name, and this row exists only in the payload the
            # wizard opens with — the Attribute/Choice cells would render the raw number.
            row_data = {
                "attribute": line.attribute,
                "attribute_line": line,
            }
            if value_id:
                row_data["value"] = await AttributeValue.filter(id=value_id).first() or value_id
                if str(value_id) in custom:
                    row_data["custom_value"] = custom[str(value_id)]
            rows.append(await ConfigLine.new(row_data, init_mode=False, _skip_defaults=True))
        return rows

    @Model.ui_effect("product")
    async def on_product_change(self):
        """Rebuild the attribute grid when the chosen product CHANGES.

        Deliberately a no-op when the grid already belongs to the product on screen. This
        effect fires on the way in as well as on a real edit — materializing the wizard
        runs the effects of every field its defaults set, and `product` is one of them — so
        rebuilding unconditionally threw away the very rows `_default_get` had just
        pre-selected from the line being reconfigured. The drawer then opened with every
        question blank and the buyer had to answer all of them again, including the ones
        they were not changing. Nothing raised: a freshly built grid is a perfectly valid
        grid, just not the one that was asked for.
        """
        if not self.product:
            self.config_lines = []
            return
        await self.fetch_related("product", "config_lines")

        # Same attribute lines as the product asks about? Then this IS that product's grid,
        # answers and all. Keyed on the attribute LINES rather than a flag, so it stays true
        # for a grid arriving from anywhere — seeded defaults, a round trip, a later edit.
        wanted = {line.id for line in await self.product.get_configurable_attribute_lines()}
        existing = set()
        for row in self.config_lines or []:
            await row.fetch_related("attribute_line")
            if row.attribute_line:
                existing.add(row.attribute_line.id)
        if existing and existing == wanted:
            return

        self.config_lines = await self._build_config_lines(self.product)

    async def action_add(self):
        """Resolve the chosen values to a variant and hand the answers back to the line.

        It does NOT write a line. The buyer is part-way through typing one — the row is on
        screen, unsaved, alongside whatever else they have edited — and creating a second
        line server-side meant the document had to be saved first and reloaded afterwards,
        which threw those edits away. The client writes these values into the row that
        opened the drawer, and they are saved with the order like anything else typed into
        it.

        Only the ANSWERS are returned: which variant, which line-borne options, and the
        text typed for them. Everything derivable from those — description, unit of
        measure, taxes, cost, price, the option surcharge — is left to the line's own
        derivation (its editable computes), so a configured line derives exactly like one picked straight
        from the grid. Computing them here instead is what shipped lines with no UoM, no
        taxes and no cost snapshot.
        """
        if not self.product:
            raise UserError("Select a product to configure.")
        await self.fetch_related("config_lines")

        values = []
        custom = {}
        for cl in self.config_lines or []:
            await cl.fetch_related("value", "value__attribute", "attribute")
            if not cl.value:
                attr_name = cl.attribute.name if cl.attribute else "attribute"
                raise UserError(t("Choose a value for {attribute}.", attribute=attr_name))
            values.append(cl.value)
            if cl.value.is_custom:
                if not (cl.custom_value or "").strip():
                    raise UserError(
                        t("Enter a value for {attribute}.", attribute=cl.attribute.name if cl.attribute else "")
                    )
                custom[str(cl.value.id)] = cl.custom_value.strip()

        variant, _variant_values, no_variant_values = await self.product.get_or_create_variant(values)

        # Relations go back NAMED, not as bare ids. These land in form cells the user is
        # looking at, and a cell handed an id renders the number — the same reason a default
        # on a relation returns the record rather than its id. The shapes match what
        # `serialize` produces for the same fields, so the row merges them by exactly the
        # path a ui_effect's response takes.
        await variant.get_display_name()
        await self.product.get_display_name()
        return {
            "type": "close",
            "values": {
                "product": {
                    "id": self.product.id,
                    "display_name": self.product.display_name or self.product.name,
                },
                "product_variant": {
                    "id": variant.id,
                    "display_name": variant.display_name or variant.name,
                },
                "quantity": self.quantity or 1.0,
                "custom_values": custom,
                "no_variant_values": [
                    {"id": v.id, "name": v.name, "display_name": v.name, "command": "link"}
                    for v in no_variant_values
                ],
            },
        }


class ProductConfiguratorLine(Model):
    """One attribute row of the configurator grid — an in-memory carrier, never saved."""

    _transient = True
    _verbose_name = "Configurator Attribute"

    configurator = ManyToOne(
        "ProductConfigurator",
        related_name="config_lines",
        description="Configurator",
        on_delete="CASCADE",
    )
    attribute = ManyToOne(
        "ProductAttribute",
        related_name="configurator_lines",
        description="Attribute",
        on_delete="CASCADE",
    )
    attribute_line = ManyToOne(
        "ProductTemplateAttributeLine",
        related_name="configurator_lines",
        description="Attribute Line",
        on_delete="CASCADE",
    )
    value = ManyToOne(
        "ProductAttributeValue",
        related_name="configurator_lines",
        description="Value",
        on_delete="CASCADE",
    )
    custom_value = Char(max_length=255, description="Custom Value")
    # Related mirrors of the chosen value — drive the custom-text visibility and the
    # per-row surcharge display without a ui_effect.
    is_custom = Boolean(
        related_field="value__is_custom",
        store=False,
        description="Custom",
    )
    price_extra = Monetary(
        related_field="value__price_extra",
        store=False,
        description="Extra",
        currency_field="currency",
    )
    create_variant = Selection(
        choices=["Always", "Dynamic", "Never"],
        related_field="attribute_line__create_variant",
        store=False,
        description="Variant Creation",
    )
    currency = ManyToOne(
        "Currency",
        related_name="configurator_lines_currency",
        description="Currency",
        # The surcharge is the attribute value's own figure, so it is in the VALUE's currency —
        # not the order's. Labelling it with the order's put a pound sign on a dollar amount.
        # Before an option is chosen there is no surcharge yet; the company's currency stands in.
        calculate="compute_currency",
        store=False,
        on_delete="SET NULL",
    )

    @Model.calculate("value", "value__currency")
    async def compute_currency(self):
        company_currency = None
        for rec in self:
            if rec.value and rec.value.currency:
                rec.currency = rec.value.currency
            else:
                if company_currency is None:
                    company_currency = await get_user_company_currency(rec)
                rec.currency = company_currency
