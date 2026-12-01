# SPDX-License-Identifier: Apache-2.0
import uuid
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from ._variant_sync import variant_sync_guard


class ProductTag(Model):
    _verbose_name = "Product Tag"
    name = Char(max_length=50, required=True, translate=True)
    color = Char(max_length=7, description="Tag Color", hint="A swatch from the tag palette.")
    active = Boolean(default=True, description="Active")


class Product(Model):
    _verbose_name = "Product Template"
    _track = True
    _collaborate = True

    # Above this many combinations, eager variant generation is skipped: materializing a huge
    # cartesian product synchronously is a slow, lock-holding write with no upside, since the
    # resolver (get_or_create_variant) creates each combination lazily on first order/stock/
    # price reference. The product stays fully sellable without the rows; the variant grid
    # fills in on demand. Generation is a single bulk insert (see _sync_variants), so this cap
    # sits well above any legitimate product — only a pathological combination space defers.
    EAGER_VARIANT_LIMIT = 5000

    name = Char(max_length=255, description="Product Name", required=True, translate=True)
    active = Boolean(default=True, description="Active")
    image = File(description="Image", public=True)
    default_code = Char(max_length=100, description="SKU", required=True, searchable=True)
    barcode = Char(max_length=100, description="Barcode", searchable=True)
    # The product's customs/tax classification — the Harmonized System code, which several
    # countries require on every invoice line (India calls it HSN, and SAC for services).
    # One field for every use: the printed invoice, the e-invoice and customs paperwork all
    # read this, never a country-named copy of it.
    hs_code = Char(
        max_length=16,
        description="HS Code",
        hint="Harmonized System commodity code. India: the HSN code for goods, or SAC for services.",
    )
    category = ManyToOne(
        "ProductCategory",
        related_name="products",
        description="Product Category",
        on_delete="RESTRICT",
        required=True,
        default=lambda self: self._default_category(),
    )
    uom = ManyToOne(
        "UoM",
        related_name="products",
        description="Unit of Measure",
        on_delete="SET NULL",
        default=lambda self: self.get_default_uom(),
    )
    supply_type = Selection(
        choices=["Goods", "Services"],
        default="Goods",
        description="Supply Type",
        hint="Whether selling this is a supply of goods or of services. Tax law treats them "
        "differently — e.g. goods sold to a business in another EU country are an "
        "intra-community supply, services are reverse-charged.",
    )
    track_inventory = Boolean(
        default=True,
        description="Track Inventory",
        hint="Enable to track stock levels for this product",
    )
    allow_negative_stock = Boolean(
        default=False,
        description="Allow Negative Stock",
        hint="Allow stock to go below zero",
    )
    # On by default: these exist to EXCLUDE a product from a channel, and both gate a
    # picker's filter (sale/purchase order lines, quote templates, the shop listing).
    # Off by default, a product you just created is invisible everywhere you'd go to
    # use it, with nothing on screen explaining why.
    sale_allowed = Boolean(default=True, description="Can be Sold")
    purchase_allowed = Boolean(default=True, description="Can be Purchased")
    description = Text(description="Description", translate=True)
    cost_price = Monetary(default=0.0, description="Cost Price", currency_field="currency", company_scoped=True)
    sale_price = Monetary(default=0.0, description="Sale Price", currency_field="currency", company_scoped=True)
    currency = ManyToOne(
        "Currency",
        related_name="products",
        description="Currency",
        on_delete="SET NULL",
        default=lambda self: get_user_company_currency(self),
        company_scoped=True,
    )
    company = ManyToOne(
        "Company",
        related_name="products",
        description="Company",
        on_delete="CASCADE",
        hint="Leave blank to share this product with every company",
    )
    # NO default. A product is master data: a group's companies normally trade with the
    # same products, and a blank company means exactly that — available to all of them.
    #
    # This used to default to the creating user's company, which quietly made every
    # product private to whoever happened to create it. The effect on a
    # multi-company database is that the second company has no products at all and
    # cannot transact, because a document may only reference records of its own company
    # or company-less ones. Restricting a product to one company is still possible — it
    # just has to be meant.
    tags = ManyToMany(
        "ProductTag",
        related_name="products",
        through="FkProductProductTag",
        description="Tags",
    )

    # Variant configuration
    has_variants = Boolean(
        default=False,
        description="Has Variants",
        hint="Enable to create product variants with different attributes (size, color, etc.)",
    )

    # Computed variant count
    variant_count = Integer(
        default=0,
        description="Variants",
        calculate="compute_variant_count",
        store=False,
    )

    # `get_configurable_attribute_lines()` as a stored flag, so a view can gate on it — a
    # picker cannot await a method, and re-deriving it per row would walk every candidate's
    # attribute lines on every render. NOT the same question as `has_variants`: a product
    # whose variant matrix was seeded directly keeps that toggle off while still carrying
    # the attribute lines a buyer has to choose from. Gating the configurator's picker on
    # `has_variants` therefore hid products it handles perfectly well, and on an install
    # where nothing had the toggle on it hid all of them, leaving an empty dropdown.
    configurable = Boolean(
        calculate="compute_configurable",
        store=True,
        description="Configurable",
        hint="Ordering this product requires choosing attribute values first.",
    )

    # Attribute lines (which attributes apply to this product)
    attribute_lines = OneToMany(
        related_model="ProductTemplateAttributeLine",
        related_name="product",
        description="Attributes",
        clone=True,
    )

    # Which combinations of the above can actually be built. Declared explicitly (rather
    # than left as the reverse of the rule's FK) so a duplicated product carries its rules:
    # they are part of what the product IS, and a copy without them is orderable in
    # configurations the original refuses.
    configuration_rules = OneToMany(
        related_model="ProductConfigurationRule",
        related_name="product",
        description="Configuration Rules",
        clone=True,
    )

    # Variants of this product
    variants = OneToMany(
        related_model="ProductVariant",
        related_name="product",
        description="Variants",
        searchable=["default_code", "barcode"],
    )

    @Model.validate("barcode")
    async def validate_barcode_unique(self):
        """A product barcode must be unique — the scan resolver falls back to
        `Product.filter(barcode=…).first()`, so a shared barcode makes the scan ambiguous.
        Enforced in code (module convention — no DB unique constraint); blanks are skipped."""
        code = (self.barcode or "").strip()
        if not code:
            return
        dup = await get_model("Product").filter(barcode=code, id__neq=self.id).first()
        if dup:
            raise ValidationError(
                t(
                    "Barcode '{code}' is already assigned to '[{sku}] {other}'. "
                    "A barcode must be unique.",
                    code=code,
                    sku=dup.default_code,
                    other=dup.name,
                )
            )

    async def get_display_name(self) -> str:
        for record in self:
            record.display_name = f"[{record.default_code}] {record.name}"

    async def get_default_uom(self):
        """Get default UoM - prefer 'Unit' by identifier, fallback to first available."""
        UoM = get_model("UoM")
        # Try to find by identifier first
        uom = await UoM.filter(identifier="uom_unit").first()
        if uom:
            return uom
        # Fallback to first available UoM
        return await UoM.filter().first()

    @Model.ui_effect("track_inventory")
    async def on_track_inventory_change(self):
        """Clear allow_negative_stock when track_inventory is disabled."""
        if not self.track_inventory:
            self.allow_negative_stock = False

    async def compute_variant_count(self):
        """Count the number of active variants for this product."""
        ProductVariant = get_model("ProductVariant")
        for record in self:
            count = await ProductVariant.filter(product=record, active=True).count()
            record.variant_count = count

    @Model.calculate("attribute_lines", "attribute_lines__value_ids")
    async def compute_configurable(self):
        """Store whether ordering this product requires an attribute selection.

        The rule is not restated here — it calls the same helper the configurator reads to
        build its groups, so the flag cannot drift from what the wizard will actually show.
        """
        for record in self:
            record.configurable = bool(await record.get_configurable_attribute_lines())

    async def _default_category(self):
        """First product category — resolved at form-open so a new product shows a
        category immediately instead of blank-until-save."""
        cat = await get_model("ProductCategory").filter().order_by("id ASC").first()
        return cat.id if cat else None

    def _mirrored_variant_fields(cls):
        """Field names that are independent stored columns on BOTH Product and
        ProductVariant — the set the default variant seeds from its template on
        create (and, in reverse, the auto-created template seeds from its first
        variant in ``ProductVariant.create``).

        Computed from field metadata, never hand-listed: a custom field a developer
        adds to both models mirrors automatically with no change here. Deliberately
        excludes:
          - ``related_field`` variant columns (``category``, ``sale_price``, ``name``,
            …) — they already read through to the template, so there is nothing to
            copy;
          - relation collections (OneToMany/ManyToMany) — not single-column values;
          - the primary key and the variant's own ``product`` FK.
        """
        from fullfinity.engine.fields import OneToMany, ManyToMany

        Variant = get_model("ProductVariant")
        product_fields = cls._fields
        names = []
        for fname, vfield in Variant._fields.items():
            if fname in ("id", "product"):
                continue
            if not vfield.store or vfield.related_field:
                continue
            if isinstance(vfield, (OneToMany, ManyToMany)):
                continue
            pfield = product_fields.get(fname)
            if pfield is None or not pfield.store or pfield.related_field:
                continue
            names.append(fname)
        return names

    def _single_variant_sync_pairs(cls):
        """`(variant_field, product_field)` pairs a SINGLE-variant product keeps in
        step between its template and its sole variant, on update in both directions.

        The seed (`_mirrored_variant_fields`) only copies these at create; without an
        ongoing sync they drift the moment either side is edited. Multi-variant products
        are never synced — their per-variant values are meant to be independent.

        Set = the same-named shared columns (default_code/image/weight, …) plus renamed
        pairs the two models spell differently. `cost`↔`cost_price` is the one such pair:
        a variant's `cost` is a genuine per-variant override for multi-variant products,
        but for a single-variant product it should equal the template's cost.

        Excluded:
          - `active` — the archive cascade owns it;
          - `identifier`/`apply_once` — seed-import keys;
          - `barcode` — a uniqueness-validated identifier. Syncing it to the template
            makes the template a second holder of the code; archiving the sole variant
            then leaves that holder live, so the barcode can't be reused (regression
            caught by test_barcode_freed_by_archiving). A barcode is per-record identity,
            not a shared attribute, so it stays variant-scoped.
        """
        exclude = {"active", "identifier", "apply_once", "barcode"}
        renamed = {"cost": "cost_price"}
        Variant = get_model("ProductVariant")
        pairs = [(f, f) for f in cls._mirrored_variant_fields() if f not in exclude]
        for vfield, pfield in renamed.items():
            if vfield in Variant._fields and pfield in cls._fields:
                pairs.append((vfield, pfield))
        return pairs

    async def create(cls, records):
        """
        Override create to automatically create a default variant.
        Every product has at least one variant (even without attributes).
        This ensures consistent handling across sales, purchases, and inventory.
        """
        for rec in records:
            if not rec.get("default_code"):
                rec["default_code"] = f"PROD-{uuid.uuid4().hex[:8].upper()}"
        result = await super().create(records)

        for instance in result:
            # Skip default variant creation if explicitly disabled via context
            if getattr(instance, "_ctx", {}).get("skip_default_variant"):
                continue

            # Create the default variant (no attribute values), seeding every field
            # shared with the template — default_code, barcode, image, and any custom
            # column added to both models — so the single-variant product's variant is
            # a faithful mirror of its template.
            #
            # `_data` rather than a public accessor, deliberately: the field name comes
            # from a variable, so it cannot be written as an attribute; `mapped()` would
            # FETCH every relational mirror field, adding a query per field per product
            # to the variant-generation path; and `getattr` on an unfetched relation
            # yields a proxy whose `hasattr(..., "id")` raises rather than answering.
            # What is wanted is the stored value, with no I/O and no lazy machinery, and
            # that is what `_data` is.
            ProductVariant = get_model("ProductVariant")
            variant_data = {"product": instance}
            for fname in cls._mirrored_variant_fields():
                val = instance._data.get(fname)
                if val is not None:
                    variant_data[fname] = val
            await ProductVariant.create(**variant_data)

        return result

    async def update(cls, records, **vals):
        """
        Override update to cascade archive/unarchive to variants.
        When product template is archived, all variants are archived too.
        """
        result = await super().update(records, **vals)

        # Single-variant link: push shared-field edits down to the sole variant so the
        # template and its one variant never diverge (barcode/default_code/image/weight
        # + cost_price→cost). Multi-variant products are skipped — their variants keep
        # their own values. The guard stops the variant's own update from echoing back.
        if not variant_sync_guard.get():
            pairs = [(vf, pf) for (vf, pf) in cls._single_variant_sync_pairs() if pf in vals]
            if pairs:
                ProductVariant = get_model("ProductVariant")
                for record in records:
                    variants = await ProductVariant.filter(product=record).all()
                    if len(variants) == 1:
                        sync_vals = {vf: vals[pf] for (vf, pf) in pairs}
                        token = variant_sync_guard.set(True)
                        try:
                            await variants[0].update(**sync_vals)
                        finally:
                            variant_sync_guard.reset(token)

        # Handle archive cascade
        if "active" in vals:
            for record in records:
                ProductVariant = get_model("ProductVariant")

                if vals["active"] is False:
                    # Archive all active variants when product is archived
                    variants = await ProductVariant.filter(product=record).all()
                    for variant in variants:
                        if variant.active:
                            await variant.update(active=False)
                else:
                    # Unarchive: reactivate the default variant (or valid attribute variants).
                    # Must use include_archived() since all variants were archived.
                    variants = await ProductVariant.filter(product=record).include_archived().all()
                    if record.has_variants:
                        # Sync variants will reactivate the correct ones
                        await record._sync_variants()
                    else:
                        # Reactivate only the default variant (no attributes)
                        for variant in variants:
                            await variant.fetch_related("attribute_values")
                            if not variant.attribute_values:
                                await variant.update(active=True)
                                break

        return result

    async def _sync_variants(self):
        """
        Synchronize variants with current attribute configuration.
        Called automatically when attribute lines or values change.

        - Creates missing variants for new value combinations
        - Archives variants whose value combinations are no longer valid
        - Reactivates archived variants if their combinations become valid again
        - Handles the default variant (no attributes): archived when attributes exist,
          reactivated when no attributes
        """
        if not self.has_variants:
            return

        await self.fetch_related("attribute_lines")

        ProductVariant = get_model("ProductVariant")
        from itertools import product as cartesian_product

        # Get all existing variants (including archived) so we can reactivate them.
        all_variants = (
            await ProductVariant.filter(product=self).include_archived().prefetch_related("attribute_values").all()
        )

        existing_combos = {}  # combo_set -> variant
        default_variant = None  # The variant with no attribute values

        for v in all_variants:
            combo = frozenset(av.id for av in v.attribute_values)
            if not combo:  # Empty set = default variant
                default_variant = v
            existing_combos[combo] = v

        # Get all attribute values per attribute line (only for auto-create attributes)
        value_sets = []
        if self.attribute_lines:
            for line in self.attribute_lines:
                await line.fetch_related("attribute", "value_ids")

                if line.create_variant != "Always":
                    continue

                if line.value_ids:
                    value_sets.append(list(line.value_ids))

        created_count = 0
        archived_count = 0
        reactivated_count = 0

        if not value_sets:
            # No auto-create attributes - archive all attribute-based variants
            # and reactivate the default variant
            for combo, variant in existing_combos.items():
                if combo:  # Has attributes - archive it
                    if variant.active:
                        await variant.update(active=False)
                        archived_count += 1
                else:  # Default variant - reactivate if archived
                    if not variant.active:
                        await variant.update(active=True)
                        reactivated_count += 1

            # Create default variant only if the product genuinely has no variants at all.
            # If attribute-based variants exist (even archived), the product is a variant
            # product and should not get a "default" variant just because its attribute
            # lines were removed — that would be unexpected.
            if default_variant is None:
                has_attribute_variants = any(combo for combo in existing_combos)
                if not has_attribute_variants:
                    await ProductVariant.create(product=self)
                    created_count += 1

            return {
                "created": created_count,
                "archived": archived_count,
                "reactivated": reactivated_count,
            }

        # We have attribute-based variants to create
        # Archive the default variant (if exists and active)
        if default_variant and default_variant.active:
            await default_variant.update(active=False)
            archived_count += 1

        # Generate all valid combinations (cartesian product), minus the ones the product's
        # configuration rules rule out. Filtering HERE rather than after the fact is what
        # makes rules retroactive: every later step keys off valid_combo_sets, so a
        # combination a new rule forbids stops being generated AND gets archived if it was
        # already materialised. It also shrinks the matrix — a product with real rules can
        # fall back under EAGER_VARIANT_LIMIT instead of being pushed onto lazy creation.
        Rule = get_model("ProductConfigurationRule")
        generation_rules = await self._configuration_rules_for_generation()
        valid_combinations = list(cartesian_product(*value_sets))
        valid_combo_sets = {
            frozenset(v.id for v in combo)
            for combo in valid_combinations
            if not generation_rules or Rule.first_violation(generation_rules, {v.id for v in combo}) is None
        }

        # Archive variants with invalid combinations (excluding default)
        for combo, variant in existing_combos.items():
            if not combo:  # Skip default variant, already handled
                continue
            if combo not in valid_combo_sets:
                if variant.active:
                    await variant.update(active=False)
                    archived_count += 1
            else:
                # Reactivate if was archived but combo is now valid
                if not variant.active:
                    await variant.update(active=True)
                    reactivated_count += 1

        # Create missing variants — unless the combination space is so large that eager
        # generation would be a pathological synchronous write. Above the cap we defer to
        # lazy materialization (get_or_create_variant), which keeps the product sellable
        # without pre-creating every row.
        deferred = len(valid_combinations) > self.EAGER_VARIANT_LIMIT
        if not deferred:
            # One bulk insert for every missing combination — attribute values and SKU set
            # inline so generation stays a couple of queries even for thousands of variants
            # (vs. create + update + code-update per variant). skip_variant_merge stops each
            # from folding into the (already-archived) default variant.
            base_code = self.default_code or str(self.id)
            to_create = []
            for combo in valid_combinations:
                combo_ids = frozenset(v.id for v in combo)
                if combo_ids in existing_combos:
                    continue
                value_codes = "-".join((v.name or "")[:3].upper() for v in combo)
                to_create.append(
                    {
                        "product": self,
                        "attribute_values": [["link", v.id] for v in combo],
                        "default_code": f"{base_code}-{value_codes}" if value_codes else base_code,
                    }
                )
            if to_create:
                created = await ProductVariant.create(to_create, ctx={"skip_variant_merge": True})
                created_count = len(created)

        return {
            "created": created_count,
            "archived": archived_count,
            "reactivated": reactivated_count,
            "deferred": deferred,
            "combinations": len(valid_combinations),
        }

    async def action_generate_variants(self):
        """
        Manually trigger variant synchronization.
        Creates missing variants and archives invalid ones.
        """
        if not self.has_variants:
            raise UserError("Enable 'Has Variants' before generating variants.")

        await self.fetch_related("attribute_lines")

        if not self.attribute_lines:
            raise UserError("Add attribute lines before generating variants.")

        # Check if any attribute lines are configured for automatic creation.
        # Dynamic attributes don't auto-generate variants, so if all lines are
        # Dynamic there's nothing to do and we return a warning.
        has_always_lines = False
        for line in self.attribute_lines:
            if line.create_variant == "Always":
                has_always_lines = True
                break

        if not has_always_lines:
            # Refused before touching anything — no variants were created, archived or
            # reactivated, so the view has nothing to refetch.
            return {
                "type": "notify",
                "message": "No attributes configured for automatic variant creation.",
                "color": "orange",
                "reload": False,
            }

        result = await self._sync_variants()

        if not result:
            # Same as above: the sync declined to run rather than changing anything.
            return {
                "type": "notify",
                "message": "No attributes configured for automatic variant creation.",
                "color": "orange",
                "reload": False,
            }

        if result.get("deferred"):
            return {
                "type": "notify",
                "message": t(
                    "This product has {combinations} possible combinations — too many "
                    "to pre-generate. Each variant is created automatically the first time it's "
                    "ordered, so no action is needed.",
                    combinations=f"{result['combinations']:,}",
                ),
                "color": "blue",
            }

        # Each clause is its own t() template: a sentence assembled from translated
        # fragments still reads correctly, while one assembled from English fragments and
        # translated afterwards could never match a catalogue key.
        messages = []
        if result["created"] > 0:
            messages.append(t("Created {count} new variants.", count=result["created"]))
        if result["archived"] > 0:
            messages.append(t("Archived {count} obsolete variants.", count=result["archived"]))
        if result["reactivated"] > 0:
            messages.append(t_plural("Reactivated {count} variant.", "Reactivated {count} variants.",
                                   count=result["reactivated"]))

        if messages:
            return {
                "type": "notify",
                # The full stop is part of each template: a language that terminates a
                # sentence differently needs it inside the translatable unit, not appended.
                "message": " ".join(messages),
                "color": "green",
            }
        else:
            # created/archived/reactivated are all zero here — the sync ran and found
            # nothing to change, so the variant list on screen is already correct.
            return {
                "type": "notify",
                "message": "All variants are up to date.",
                "color": "blue",
                "reload": False,
            }

    async def get_configurable_attribute_lines(self):
        """The attribute lines a user must make a choice on to order this product.

        Every attribute line with at least one enabled value is configurable — the
        distinction between Always/Dynamic/Never is *what the choice does* (see
        get_or_create_variant), not whether the user picks. Returns the lines with
        their `attribute` and `value_ids` already fetched.
        """
        await self.fetch_related("attribute_lines")
        lines = []
        for line in self.attribute_lines or []:
            await line.fetch_related("attribute", "value_ids")
            if line.value_ids:
                lines.append(line)
        return lines

    async def is_configurable(self):
        """True when ordering this product requires an attribute selection first."""
        return bool(await self.get_configurable_attribute_lines())

    async def sole_variant(self):
        """The variant this product resolves to with nothing to ask, else ``None``.

        A product carrying no configurable attribute lines has exactly one variant, and
        picking the product IS the whole choice — putting a configurator in front of that
        is friction. Anything with a line to answer returns ``None``, which is what tells
        the caller to open the configurator instead of filling the line in silently.

        ``None`` is also the honest answer for a product whose single variant has not been
        generated (or which somehow carries several without attribute lines): there is no
        one obvious combination to pick on the buyer's behalf.
        """
        if await self.get_configurable_attribute_lines():
            return None
        await self.fetch_related("variants")
        variants = list(self.variants or [])
        return variants[0] if len(variants) == 1 else None

    async def fill_sole_variants(cls, rows, product_key="product", variant_key="product_variant"):
        """Name the variant on each row (create/write values) that names only its product,
        when that product comes in exactly one (`sole_variant` — what picking it on a form
        does).

        A document line's variant is derived the other way round (the product is read off
        the variant), so the variant cannot also be a compute of the product: that would be
        a cycle. Lines raised through the API, an import or an assistant name the product
        the way the form's picker does, and land on the same variant by coming here. A
        product with several combinations is left without one — only the configurator can
        answer that, and the line says so when it is validated.
        """
        wanted = [row for row in rows if row.get(product_key) and not row.get(variant_key)]
        if not wanted:
            return
        ids = {ref if isinstance(ref, int) else ref.id for ref in (r[product_key] for r in wanted)}
        products = {p.id: p for p in await cls.filter(id__in=list(ids)).all()}
        resolved = {}
        for product_id, product in products.items():
            resolved[product_id] = await product.sole_variant()
        for row in wanted:
            ref = row[product_key]
            variant = resolved.get(ref if isinstance(ref, int) else ref.id)
            if variant is not None:
                row[variant_key] = variant.id

    async def get_or_create_variant(self, values):
        """Resolve the sellable variant for a chosen set of attribute values.

        This is the single place a variant is materialized at selection time — every
        door (the backend configurator, the storefront cart) funnels through it, so a
        variant made on the fly is indistinguishable from an eagerly-generated one.

        `values` is the full set of chosen ``ProductAttributeValue`` (or their ids), one
        per configurable attribute line. They are partitioned by this product's line
        ``create_variant`` mode (per-product, defaulted from the attribute):

        - **Always / Dynamic** define variant identity. The method looks for an existing
          variant carrying exactly that value set; finds and reactivates it if archived;
          creates it on the fly if it's a Dynamic combination that was never generated.
        - **Never** values are not part of variant identity — they ride on the order line
          instead. They're returned separately so the caller can stamp them on the line.

        Returns ``(variant, variant_values, no_variant_values)``:
        - ``variant`` — the resolved ``ProductVariant`` (never None for a saved product).
        - ``variant_values`` — the Always/Dynamic values that define it.
        - ``no_variant_values`` — the Never values, for the line to carry.
        """
        ProductVariant = get_model("ProductVariant")

        # Every door that turns a person's choices into an orderable variant comes through
        # here — the configurator, the storefront cart — so the rules are enforced here
        # rather than at each of them, where the next door added would forget. `find_variant`
        # deliberately does NOT check: it serves the live price preview, which runs against
        # selections that are still partial and still being repaired.
        await self.check_combination(values)

        match, variant_values, no_variant_values = await self.find_variant(values)
        if match is not None:
            if not match.active:
                await match.update(active=True)
            return match, variant_values, no_variant_values

        # Not found — materialize it with its attribute values inline so its combination
        # signature is computed from the combo at creation. skip_variant_merge keeps this from
        # folding into a still-active default (no-attribute) variant, which a Dynamic-only
        # product keeps.
        created = await ProductVariant.create(
            [{"product": self, "attribute_values": [["link", v.id] for v in variant_values]}],
            ctx={"skip_variant_merge": True},
        )
        return created[0], variant_values, no_variant_values

    async def check_combination(self, values):
        """Refuse a selection the product's configuration rules do not permit.

        Called at the doors where a person picks options, so an unbuildable configuration
        cannot reach an order from any of them. `values` is the WHOLE selection — options
        that ride on the line as well as those that define the variant — because a rule may
        legitimately speak about either.
        """
        Rule = get_model("ProductConfigurationRule")
        rules = await Rule.load_for(self)
        if not rules:
            return
        chosen = {v.id if hasattr(v, "id") else v for v in (values or [])}
        broken = Rule.first_violation(rules, chosen)
        if broken is None:
            return
        if broken["name"]:
            raise UserError(broken["name"])
        raise UserError(
            t(
                "This combination of options is not available for {product}.",
                product=self.name or "",
            )
        )

    async def is_combination_valid(self, values) -> bool:
        """Whether a COMPLETE selection satisfies every configuration rule."""
        Rule = get_model("ProductConfigurationRule")
        rules = await Rule.load_for(self)
        chosen = {v.id if hasattr(v, "id") else v for v in (values or [])}
        return Rule.first_violation(rules, chosen) is None

    async def available_values(self, chosen=None):
        """Which option is still reachable, per attribute, given what is chosen so far.

        This — not "is the finished combination valid" — is what a configuration surface
        needs: an option must be greyed out the moment nothing buildable remains behind it,
        rather than accepted and then rejected at the end. An option is offered when some
        way of completing the selection through it satisfies every rule.

        `chosen` maps attribute-line id to the chosen value id (partial is fine). Returns
        the same keying: attribute-line id to the list of value ids still selectable, in
        the order the line declares them.
        """
        Rule = get_model("ProductConfigurationRule")
        lines = await self.get_configurable_attribute_lines()
        options = {line.id: [v.id for v in (line.value_ids or [])] for line in lines}

        rules = await Rule.load_for(self)
        if not rules:
            return options

        chosen = {k: v for k, v in (chosen or {}).items() if v}
        available = {}
        for line in lines:
            reachable = []
            for value_id in options[line.id]:
                # Hold this line at the candidate, keep every other answered line as it is,
                # and let the unanswered ones range freely.
                fixed = dict(chosen)
                fixed[line.id] = value_id
                open_sets = [options[other.id] for other in lines if other.id not in fixed]
                if Rule.completion_exists(rules, open_sets, set(fixed.values())):
                    reachable.append(value_id)
            available[line.id] = reachable
        return available

    async def _configuration_rules_for_generation(self):
        """The rules that can be judged against a variant alone.

        Variant generation only ever sees variant-defining values, so a rule mentioning a
        Never-mode option is not false — it is unanswerable here. Applying it anyway would
        drop legitimate variants: `Requires` an engraving would reject every variant, since
        no variant carries one. Such rules are enforced at selection time instead, where the
        whole choice is visible.
        """
        Rule = get_model("ProductConfigurationRule")
        rules = await Rule.load_for(self)
        if not rules:
            return []
        await self.fetch_related("attribute_lines")
        universe = set()
        for line in self.attribute_lines or []:
            if line.create_variant != "Always":
                continue
            await line.fetch_related("value_ids")
            universe.update(v.id for v in (line.value_ids or []))
        return [r for r in rules if (r["when"] | r["then"]) <= universe]

    async def list_price_for_combination(self, variant_values):
        """The list price a variant carrying these values would have.

        The composable pricing rule in one place: template base plus each variant-defining
        value's surcharge. ``ProductVariant.get_sale_price`` is this same sum bound to a
        saved row; this form also answers for a combination that has no row yet, which is
        what the configurator's preview needs and what the pricelist must be told when it
        is asked to price one.
        """
        return (self.sale_price) + sum(v.price_extra for v in (variant_values or []))

    async def find_variant(self, values):
        """The variant for a chosen combination, or ``None`` — this NEVER creates one.

        Split out of ``get_or_create_variant`` for the paths that are *considering* a
        combination rather than ordering it. The configurator's live price preview
        resolves through here: it re-prices on every click, and creating a variant per
        click would fill the catalogue with combinations nobody buys.

        Returns ``(variant | None, variant_values, no_variant_values)`` — the partition is
        returned even when there is no variant, because pricing needs it either way (see
        ``ProductConfigurator._configured_price``).
        """
        ProductVariant = get_model("ProductVariant")

        variant_values, no_variant_values = await self.split_values_by_variant_mode(values)
        signature = ":".join(str(i) for i in sorted(v.id for v in variant_values))

        # Look up the variant by its (indexed) combination signature — including archived, so
        # a combination that was removed and re-added resurrects the SAME variant rather than
        # spawning a duplicate. This is how uniqueness is enforced (in code), matching how the
        # signature is meant to be used; there is no DB unique constraint.
        match = (
            await ProductVariant.filter(product=self, combination_signature=signature)
            .include_archived()
            .first()
        )
        return match, variant_values, no_variant_values

    async def split_values_by_variant_mode(self, values):
        """Normalize chosen attribute values and split them by this product's per-line
        ``create_variant`` mode into ``(variant_values, no_variant_values)``.

        The split is as much a pricing concern as a variant one: a variant's list price
        already contains its own (Always/Dynamic) values' surcharges, so only the Never
        values may be added on top of it. Summing all of them double-counted the
        variant-defining ones.
        """
        ProductAttributeValue = get_model("ProductAttributeValue")

        # Normalize to records with their attribute (and mode) hydrated. Accepts
        # ProductAttributeValue instances, RecordLists (create() returns these) or ids.
        records = []
        for v in values or []:
            if isinstance(v, RecordList):
                v = v[0] if len(v) else None
            elif not isinstance(v, Model):
                v = await ProductAttributeValue.filter(id=v).first()
            if v is None:
                continue
            await v.fetch_related("attribute")
            records.append(v)

        # The variant-creation mode lives on this product's attribute line, not the global
        # attribute — so resolve each value's mode via the line for that value's attribute.
        # A value whose attribute isn't configured on this product defaults to variant-
        # defining ("Always") rather than being silently dropped.
        await self.fetch_related("attribute_lines")
        line_mode = {}
        for line in self.attribute_lines or []:
            await line.fetch_related("attribute")
            if line.attribute:
                line_mode[line.attribute.id] = line.create_variant

        def _mode(value):
            return line_mode.get(value.attribute.id, "Always") if value.attribute else "Always"

        variant_values = [v for v in records if v.attribute and _mode(v) != "Never"]
        no_variant_values = [v for v in records if v.attribute and _mode(v) == "Never"]
        return variant_values, no_variant_values

    async def action_view_variants(self):
        """Open list of variants for this product."""
        from fullfinity.engine.action_builder import get_action

        return await get_action(
            identifier="product_variant_action",
            global_filter=f"Q(product__eq={self.id})",
            ctx={"default_product": self.id},
        )


class FkProductProductTag(Model):
    product = ManyToOne("Product", related_name="product_tags", on_delete="CASCADE")
    product_tag = ManyToOne("ProductTag", related_name="tag_products", on_delete="CASCADE")
