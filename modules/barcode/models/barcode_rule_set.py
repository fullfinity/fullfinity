# SPDX-License-Identifier: Apache-2.0
import calendar
from datetime import date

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

    name = Char(max_length=255, required=True, description="Name", translate=True)
    active = Boolean(default=True, description="Active")
    is_gs1 = Boolean(
        default=True,
        description="Is GS1 Rule Set",
        hint="Enable GS1 Application-Identifier parsing (FNC1 separators, variable-length AIs).",
    )
    rules = OneToMany("BarcodeRule", related_name="rule_set", description="Rules", clone=True)

    # ------------------------------------------------------------------ #
    # Entry points (overridable via __inherit__)
    # ------------------------------------------------------------------ #

    async def resolve_scan(cls, raw, rule_set=None, company_id=None):
        """Convenience class entry point: resolve `raw` against `rule_set` (or the default).

        `company_id` selects whose configured default applies; omit it to use the company
        being acted for. Pass the document's own company when resolving on its behalf.
        """
        rs = rule_set or await cls._default_rule_set(company_id)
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
            token = {"ai": seg["ai"], "type": rule_type, "value": seg["value"], "raw_value": seg["raw_value"]}
            if "check_digit_valid" in seg:
                token["check_digit_valid"] = seg["check_digit_valid"]
            typed.append(token)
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

    async def _default_rule_set(cls, company_id=None):
        """The rule set used when a caller doesn't pass one.

        The per-company `Configuration.barcode_rule_set` selector is the admin-facing
        override: honor it when set, and otherwise resolve the seeded GS1 default
        (`_shipped_rule_set`). A blank setting is the normal state, not a misconfiguration
        — a fresh install has never opened the settings form, so scanning must work before
        anyone chooses anything. A configured rule set that has since been archived or
        deleted falls through to the same default rather than breaking every scan.
        """
        configured = await get_model("Configuration").get_config("barcode_rule_set", company_id)
        if configured:
            rule_set = await cls.filter(id=configured, active=True).first()
            if rule_set:
                return rule_set
        return await cls._shipped_rule_set()

    async def _shipped_rule_set(cls):
        """The GS1 rule set this module seeds, by its stable identifier — the one answer to
        "which rule set applies when none is chosen", shared with the setting's resolver.

        Never "the first active rule set": that is whichever row sorted first, so a set
        created by hand before the seeded one was archived (or an import) would silently
        become every company's default. If the seeded set itself is archived, nothing is
        resolved and scans return an empty result until a rule set is chosen.
        """
        return await cls.filter(identifier="barcode_rule_set_gs1", active=True).first()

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
            "expiration_date": None,
            "manufacturing_date": None,
            "primary": None,
            "errors": [],
        }

    @staticmethod
    def _gs1_date(value, current_year):
        """Decode a GS1 YYMMDD date value into an ISO date string.

        GS1 dates carry no century: the standard reads YY against a ±50-year window
        around the current year (`current_year`, the company's), which is what keeps a
        2-digit expiry unambiguous either side of a century boundary. A DD of "00" means
        "end of month" in GS1 — it is returned as the month's last day rather than rejected.
        """
        if not value or len(value) != 6 or not value.isdigit():
            return None

        yy, mm, dd = int(value[0:2]), int(value[2:4]), int(value[4:6])
        if not 1 <= mm <= 12:
            return None

        current = current_year
        century = current - (current % 100)
        year = century + yy
        if year - current > 50:
            year -= 100
        elif current - year > 50:
            year += 100

        last_day = calendar.monthrange(year, mm)[1]
        if dd == 0:
            dd = last_day
        elif dd > last_day:
            return None
        return date(year, mm, dd).isoformat()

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
        current_year = (await company_today()).year
        for tok in tokens:
            type_, value = tok["type"], tok["value"]
            # A GTIN/SSCC with a broken mod-10 check digit is a misread — don't resolve it.
            if tok.get("check_digit_valid") is False:
                result["errors"].append({"ai": tok["ai"], "type": type_, "reason": "Invalid check digit"})
                continue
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
            elif type_ == "Expiry":
                parsed = self._gs1_date(value, current_year)
                if parsed:
                    result["expiration_date"] = parsed
                else:
                    result["errors"].append({"ai": tok["ai"], "type": type_, "reason": "Invalid date"})
            elif type_ == "Date":
                # AI 11 is the production date. Other date AIs (13 packaging, 15
                # best-before) can be mapped to this type too, so it only fills the
                # manufacturing date when the rule really is the production one.
                if tok["ai"] == "11":
                    parsed = self._gs1_date(value, current_year)
                    if parsed:
                        result["manufacturing_date"] = parsed
                    else:
                        result["errors"].append({"ai": tok["ai"], "type": type_, "reason": "Invalid date"})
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
