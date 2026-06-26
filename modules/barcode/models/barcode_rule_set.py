from fullfinity.engine.base import *

from fullfinity.modules.barcode.services.gs1 import tokenize_gs1, looks_gs1


class BarcodeRuleSet(Model):
    """A named set of barcode rules + the entry point for scan resolution.

    Resolution is **identity-only**: it returns *what a scanned code is* (which
    product / lot / location / package / quantity it denotes) — it never performs a
    workflow action. That keeps the engine reusable: the picking app, POS, ecommerce
    and shipping all call it and layer their own "what to do next" on top.

    **Extension points (two layers):**

    - **Data (no code):** add/edit `BarcodeRule` rows. GS1 AI -> record-type mapping,
      enable/disable, and legacy/vendor schemes are all driven by the rules — `_parse`
      reads them, so a new mapping needs no release.
    - **Code (`__inherit__`):** `resolve`, `_parse`, and `resolve_scan` are model
      methods, so another module can `__inherit__ "BarcodeRuleSet"` and override them
      with `super()` (e.g. an industry/localisation module adding custom decoding).
      Only the immutable GS1 *mechanics* (FNC1 splitting, AI lengths) live as pure
      functions in `services/gs1.py`.
    """

    _verbose_name = "Barcode Rule Set"
    _name_field = "name"
    _track = True

    name = Char(max_length=255, required=True, description="Name")
    active = Boolean(default=True, description="Active")
    is_gs1 = Boolean(
        default=True,
        description="Is GS1 Rule Set",
        hint="Enable GS1 Application-Identifier parsing (FNC1 separators, variable-length AIs).",
    )
    rules = OneToMany("BarcodeRule", related_name="rule_set", description="Rules")

    # ------------------------------------------------------------------ #
    # Entry points (overridable via __inherit__)
    # ------------------------------------------------------------------ #

    async def resolve_scan(cls, raw, rule_set=None):
        """Convenience class entry point: resolve `raw` against `rule_set` (or the default)."""
        rs = rule_set or await cls._default_rule_set()
        if rs is None:
            return cls._empty_result((raw or "").strip(), None)
        return await rs.resolve(raw)

    async def resolve(self, raw):
        """Resolve a raw scanned string to the records/values it identifies.

        Returns a flat, predictable dict (see `_empty_result`) so any caller can read
        it without branching on shape. `primary` is the single most relevant resolved
        entity, or None when nothing matched.
        """
        raw = (raw or "").strip()
        if not raw:
            return self._empty_result(raw, None)

        if self.is_gs1 and looks_gs1(raw):
            tokens = await self._parse(raw)
            if tokens:
                return await self._resolve_gs1(raw, tokens)

        return await self._resolve_plain(raw)

    async def _parse(self, raw):
        """Tokenize a GS1 string and type each AI using THIS rule set's rules.

        `gs1.tokenize_gs1` supplies the standard mechanics (AI lengths, FNC1); the
        type of each segment comes from the matching `BarcodeRule`, so the mapping is
        data-driven. Unmapped/disabled AIs are dropped. Override via `__inherit__`
        for non-standard decoding.
        """
        segments = tokenize_gs1(raw)
        await self.fetch_related("rules")
        typed = []
        for seg in segments:
            rule_type = self._ai_type(seg["ai"])
            if rule_type is None:
                continue
            typed.append({"ai": seg["ai"], "type": rule_type, "value": seg["value"], "raw_value": seg["raw_value"]})
        return typed

    def _ai_type(self, ai):
        """Map a GS1 AI to a rule type via the rule set's active rules.

        A rule's `gs1_ai` matches exactly, or as a prefix when it ends in 'x'
        (e.g. '310x' matches '3103' for the net-weight measure family).
        """
        for rule in self.rules or []:
            if not rule.active or not rule.gs1_ai:
                continue
            pattern = rule.gs1_ai
            if pattern == ai or (pattern.endswith("x") and ai.startswith(pattern[:-1])):
                return rule.rule_type
        return None

    # ------------------------------------------------------------------ #
    # Resolution helpers
    # ------------------------------------------------------------------ #

    async def _default_rule_set(cls):
        """The rule set used when a caller doesn't pass one.

        Falls back to the first active rule set (the seeded GS1 default). The
        per-company `Configuration.barcode_rule_set` selector is the admin-facing
        override surface; resolution defaults here when none is passed.
        """
        return await cls.filter(active=True).order_by("id ASC").first()

    @staticmethod
    def _empty_result(raw, fmt):
        return {
            "raw": raw,
            "found": False,
            "format": fmt,
            "tokens": [],
            "product_variant": None,
            "product": None,
            "packaging": None,
            "location": None,
            "package": None,
            "lot": None,
            "lot_id": None,
            "quantity": None,
            "weight": None,
            "primary": None,
        }

    async def _resolve_gs1(self, raw, tokens):
        """Map typed GS1 tokens to records. GTIN -> variant; lot/serial -> Lot (scoped
        to the resolved product when known); SSCC -> Package; qty/weight pass through."""
        result = self._empty_result(raw, "gs1")
        result["tokens"] = tokens

        ProductVariant = get_model("ProductVariant")
        Product = get_model("Product")
        Lot = get_model("Lot")
        Package = get_model("Package")

        product_id = None
        for tok in tokens:
            type_, value = tok["type"], tok["value"]
            if type_ == "Product":
                variant = await ProductVariant.filter(barcode=value).first()
                if variant:
                    result["product_variant"] = variant.id
                    await variant.fetch_related("product")
                    product_id = variant.product.id if variant.product else None
                    result["product"] = product_id
                    result["primary"] = {"type": "Product", "model": "ProductVariant", "id": variant.id}
                else:
                    product = await Product.filter(barcode=value).first()
                    if product:
                        product_id = product.id
                        result["product"] = product_id
                        result["primary"] = {"type": "Product", "model": "Product", "id": product.id}
            elif type_ in ("Lot", "Serial"):
                result["lot"] = value
                lot = await self._find_lot(Lot, value, product_id)
                if lot:
                    result["lot_id"] = lot.id
            elif type_ == "Quantity":
                try:
                    result["quantity"] = float(value)
                except (TypeError, ValueError):
                    result["quantity"] = None
            elif type_ == "Weight":
                result["weight"] = value if isinstance(value, (int, float)) else None
            elif type_ == "Package":
                pkg = await Package.filter(name=value).first()
                if pkg:
                    result["package"] = pkg.id
                    if result["primary"] is None:
                        result["primary"] = {"type": "Package", "model": "Package", "id": pkg.id}

        result["found"] = result["primary"] is not None or result["lot_id"] is not None
        return result

    async def _resolve_plain(self, raw):
        """Resolve a non-GS1 code by trying each entity lookup in priority order."""
        result = self._empty_result(raw, "plain")

        ProductVariant = get_model("ProductVariant")
        variant = await ProductVariant.filter(barcode=raw).first()
        if variant:
            result["product_variant"] = variant.id
            await variant.fetch_related("product")
            result["product"] = variant.product.id if variant.product else None
            result["primary"] = {"type": "Product", "model": "ProductVariant", "id": variant.id}
            result["found"] = True
            return result

        Product = get_model("Product")
        product = await Product.filter(barcode=raw).first()
        if product:
            result["product"] = product.id
            result["primary"] = {"type": "Product", "model": "Product", "id": product.id}
            result["found"] = True
            return result

        ProductPackaging = get_model("ProductPackaging")
        packaging = await ProductPackaging.find_by_barcode(raw)
        if packaging:
            result["packaging"] = packaging.id
            result["primary"] = {"type": "Packaging", "model": "ProductPackaging", "id": packaging.id}
            result["found"] = True
            return result

        Location = get_model("Location")
        location = await Location.filter(barcode=raw).first()
        if location:
            result["location"] = location.id
            result["primary"] = {"type": "Location", "model": "Location", "id": location.id}
            result["found"] = True
            return result

        Lot = get_model("Lot")
        lot = await Lot.filter(name=raw).first()
        if lot:
            result["lot"] = lot.name
            result["lot_id"] = lot.id
            result["primary"] = {"type": "Lot", "model": "Lot", "id": lot.id}
            result["found"] = True
            return result

        Package = get_model("Package")
        package = await Package.filter(name=raw).first()
        if package:
            result["package"] = package.id
            result["primary"] = {"type": "Package", "model": "Package", "id": package.id}
            result["found"] = True
            return result

        return result

    @staticmethod
    async def _find_lot(Lot, name, product_id):
        """A lot name is unique per product; scope to the resolved product when known."""
        if product_id:
            lot = await Lot.filter(name=name, product__id__eq=product_id).first()
            if lot:
                return lot
        return await Lot.filter(name=name).first()
