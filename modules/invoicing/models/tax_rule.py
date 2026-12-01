# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class TaxRule(Model):
    """
    Tax rules are used to automatically apply different taxes
    based on customer location or fiscal classification.
    """

    _verbose_name = "Tax Rule"
    _track = True
    _order_by = ["sequence ASC", "name ASC"]

    name = Char(
        max_length=255,
        description="Name",
        required=True,
    )
    sequence = Integer(
        description="Sequence",
        default=10,
    )
    active = Boolean(
        default=True,
        description="Active",
    )
    company = ManyToOne(
        "Company",
        related_name="tax_rules",
        required=True,
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="CASCADE",
    )

    # Auto-apply conditions
    auto_apply = Boolean(
        default=False,
        description="Auto Apply",
        hint="Automatically apply this tax rule based on contact's country",
    )
    country = ManyToOne(
        "Country",
        related_name="tax_rules",
        description="Country",
        hint="Apply when contact is from this country",
        on_delete="SET NULL",
    )
    country_group = ManyToOne(
        "CountryGroup",
        related_name="tax_rules",
        description="Country Group",
        hint="Apply when contact is from a country in this group",
        on_delete="SET NULL",
    )
    excluded_country_group = ManyToOne(
        "CountryGroup",
        related_name="excluding_tax_rules",
        description="Except Countries In",
        hint="Apply when the contact's country is known and is NOT in this group — e.g. "
        "everyone outside the EU. A contact with no country never matches.",
        on_delete="SET NULL",
    )
    tax_id_required = Boolean(
        default=False,
        description="Tax ID Required",
        hint="Only apply if contact has a Tax ID number",
    )
    tax_id_absent = Boolean(
        default=False,
        description="Only Without Tax ID",
        hint="Only apply if the contact has no Tax ID — a consumer rather than a registered "
        "business, e.g. charging an EU consumer their own country's VAT",
    )

    state_condition = Selection(
        choices=["Any State", "Same State as Company", "Other State than Company"],
        default="Any State",
        description="State",
        hint="Apply only to a customer in the company's own state, or only to one in another "
        "state — e.g. India's CGST + SGST within a state and IGST between states. A customer "
        "whose state is unknown matches neither.",
    )

    # Some countries tax by the PROVINCE a supply is made in, at a rate of its own: Canada's
    # HST is 13% in Ontario, 14% in Nova Scotia and 15% in New Brunswick, Newfoundland and
    # Labrador and Prince Edward Island; Quebec adds its QST, British Columbia, Manitoba and
    # Saskatchewan their PST. A rule naming states applies only to a supply made in one of them.
    supply_states = ManyToMany(
        "CountryState",
        related_name="tax_rules",
        through="FkTaxRuleState",
        description="Only in States",
        hint="Apply only to a supply made in one of these states or provinces — where the goods "
        "are delivered, or the customer is. Leave blank for any.",
    )

    # Mapping rules
    tax_mappings = OneToMany(
        "TaxRuleTaxMapping",
        related_name="tax_rule",
        description="Tax Mappings",
        clone=True,
    )
    account_mappings = OneToMany(
        "TaxRuleAccountMapping",
        related_name="tax_rule",
        description="Account Mappings",
        clone=True,
    )

    notes = Text(
        description="Notes",
    )

    @Model.validate("tax_id_required", "tax_id_absent")
    async def validate_tax_id_condition(self):
        """A rule matches contacts with a Tax ID, without one, or either — not both."""
        if self.tax_id_required and self.tax_id_absent:
            raise ValidationError(t(
                "A rule cannot require a Tax ID and apply only without one. Choose one, or "
                "neither to match every contact."
            ))

    async def map_tax(self, taxes: list, product=None) -> list:
        """
        Map a list of taxes to their tax rule equivalents.

        Args:
            taxes: List of Tax model instances
            product: the line's Product (template), or None. Its `supply_type` ("Goods" or
                "Services") selects mappings restricted to one of them: such a mapping
                applies only to a line known to be that; a mapping for all products
                applies to every line. Where both exist for one tax, the restricted one
                wins for its kind of line. The PRODUCT is passed, not just its supply
                type, because a rule may answer from more of it (the EU One-Stop Shop
                charges the destination country's rate for the product's category).

        Returns:
            List of mapped Tax model instances (may be different from input)
        """
        if not taxes:
            return []

        supply_type = product.supply_type if product is not None else None
        await self.fetch_related("tax_mappings", "tax_mappings__tax_src", "tax_mappings__tax_dest")

        # Source tax id -> the taxes it becomes. A tax may become SEVERAL — Quebec charges its
        # QST beside the GST, British Columbia its PST — each computed on the price and stated
        # on its own, so "GST 5%" maps to both "GST 5%" and "QST 9.975%". A mapping restricted to
        # this line's kind of supply replaces the general ones for its source tax. A mapping
        # to no tax removes it.
        general, restricted = {}, {}
        for mapping in self.tax_mappings:
            if not mapping.tax_src:
                continue
            if mapping.applies_to == "All Products":
                general.setdefault(mapping.tax_src.id, []).append(mapping.tax_dest)
            elif mapping.applies_to == supply_type:
                restricted.setdefault(mapping.tax_src.id, []).append(mapping.tax_dest)

        result, seen = [], set()
        for tax in taxes:
            destinations = restricted.get(tax.id, general.get(tax.id))
            for dest in [tax] if destinations is None else destinations:
                if dest is not None and dest.id not in seen:
                    seen.add(dest.id)
                    result.append(dest)
        return result

    async def map_account(self, account) -> "Account":
        """
        Map an account to its tax rule equivalent.

        Args:
            account: Account model instance

        Returns:
            Mapped Account instance (may be same as input)
        """
        if not account:
            return account

        await self.fetch_related("account_mappings", "account_mappings__account_src", "account_mappings__account_dest")

        account_id = account.id
        for mapping in self.account_mappings:
            if mapping.account_src and mapping.account_src.id == account_id:
                return mapping.account_dest if mapping.account_dest else account

        return account

    async def line_taxes(cls, variant, side: str, rule=None) -> list:
        """The taxes a document line for `variant` applies — THE one answer.

        The product's own taxes for that side ("Sale" or "Purchase"), mapped through the
        document's tax rule. A line STORES this result: the taxes it shows, prints and
        posts are the ones it charges. Six line models used to derive it each in their own
        form effect, so a line created any other way (the API, an import, a quote
        template, a CRM opportunity, the shop) carried no taxes or the unmapped ones —
        and invoices stored the unmapped taxes and mapped them again on every total, so a
        reverse-charge invoice printed "VAT 20%" on lines charged none.
        """
        if variant is None:
            return []
        if isinstance(variant, int):
            variant = await get_model("ProductVariant").filter(id=variant).first()
            if variant is None:
                return []
        await variant.fetch_related("product")
        product = variant.product
        if product is None:
            return []
        if side == "Purchase":
            await product.fetch_related("purchase_taxes")
            taxes = list(product.purchase_taxes or [])
        else:
            await product.fetch_related("sale_taxes")
            taxes = list(product.sale_taxes or [])
        return await cls.applied_taxes(taxes, rule, product=product)

    async def applied_taxes(cls, taxes, rule=None, product=None) -> list:
        """`taxes` as a document under `rule` charges them.

        For taxes somebody CHOSE rather than derived — a quote template's or a
        subscription plan's lines, which the author may have set by hand: the customer is
        still charged them through their own rule. `line_taxes` is this applied to the
        product's taxes. The only place a rule is applied (pinned by
        invoicing/tests/test_one_tax_answer.py). `product` is the line's Product
        template (or None), for a rule that answers from it — goods and services mapped
        differently, or a destination rate chosen by the product's category.
        """
        taxes = list(taxes or [])
        if isinstance(rule, int):
            rule = await cls.filter(id=rule).first()
        if taxes and rule:
            taxes = await rule.map_tax(taxes, product=product)
        return taxes

    async def rederive_line_taxes(cls, lines, side: str, rule, variant_of) -> None:
        """Re-derive the taxes of `lines` after their document's tax rule changed.

        A rule is a statement about what this customer is charged, so every product line
        follows it — including one whose taxes were edited by hand: the edit was made
        under the old rule. A line without a product has nothing to derive from and is
        left alone. `variant_of(line)` answers the line's
        product variant id — the field is `product_variant` on an order line and
        `product` on an invoice line.
        """
        for line in lines:
            # Whether a line has a product is the test, not its display type: repair and
            # field-service lines are "Part"/"Labor", and a section or note has none.
            variant_id = variant_of(line)
            if not variant_id:
                continue
            taxes = await cls.line_taxes(variant_id, side, rule)
            await line.update(taxes=[["set", [tax.id for tax in taxes]]])

    async def supply_state(cls, contact, delivery=None):
        """The state a supply to `contact` is made in — THE answer, for a rule's state
        condition and a document's place of supply alike.

        A registered business is supplied where it is registered: its tax number names the
        state where the country's numbers open with the state's tax code (an Indian GSTIN's
        first two digits), else its address does — goods shipped on its instructions to
        somewhere else are still supplied to it there. Anyone else is supplied where the
        goods are delivered, else where they live.
        """
        if contact is None:
            return None
        await contact.fetch_related("parent", "state", "country")
        commercial = contact.parent or contact
        await commercial.fetch_related("state", "country")
        # Where the country taxes goods where they are DELIVERED (Canada: "the province in
        # which the goods are delivered"), a delivery address decides, registered buyer or not.
        country = commercial.country or contact.country
        if delivery is not None and country is not None:
            regime = (await get_model("InvoiceRegime").for_countries([country.id])).get(country.id)
            if regime is not None and regime.place_of_supply_by_delivery:
                await delivery.fetch_related("state")
                if delivery.state:
                    return delivery.state
        tax_number = (commercial.tax_number or contact.tax_number or "").strip()
        if tax_number:
            country = commercial.country or contact.country
            prefix = tax_number[:2]
            if country is not None and prefix.isdigit():
                registered = await get_model("CountryState").filter(country=country.id, tax_code=prefix).first()
                if registered is not None:
                    return registered
            return commercial.state or contact.state
        if delivery is not None:
            await delivery.fetch_related("state")
            if delivery.state:
                return delivery.state
        return contact.state or commercial.state

    async def get_tax_rule(cls, contact, company=None, delivery=None, state=None) -> "TaxRule":
        """
        Determine the appropriate tax rule for a contact.

        Args:
            contact: Contact model instance
            company: Company model instance (optional, uses current company if not provided)
            delivery: the document's delivery address (a Contact), when it has one. Goods
                are taxed where they ARRIVE: an American buyer's order delivered to their
                German warehouse is a German sale, a French consumer's parcel sent to
                Belgium is a Belgian one. So a delivery address with a country decides the
                country a rule matches on; the tax number is still the buyer's.
            state: the supply's state when the document already knows it (its place of
                supply, which a user may have corrected); else `supply_state` answers.

        Returns:
            TaxRule instance or None
        """
        env = env_ctx.get()

        if not company:
            # The company being acted for — NOT active_company_ids[0], which is the
            # company-switcher's checkbox selection and arbitrarily ordered. Picking its
            # first element resolved rules against a company the document has nothing to
            # do with, so an auto-apply rule silently failed to match.
            company_id = env.company_id
        else:
            company_id = company.id

        # Tax treatment belongs to the commercial entity, as the pricelist and payment terms
        # do: a person buying for a company is taxed as that company. A rule set on the
        # account (else on the contact) is the answer whatever company is acting — every
        # document resolves through here, so none checks it itself first.
        await contact.fetch_related("parent", "tax_rule", "country")
        commercial = contact.parent or contact
        await commercial.fetch_related("tax_rule", "country")
        if commercial.tax_rule:
            return commercial.tax_rule
        if contact.tax_rule:
            return contact.tax_rule

        if not company_id:
            return None

        # Auto-apply: the account's tax number; the contact's own country, else the account's.
        contact_country = contact.country or commercial.country
        if delivery is not None:
            await delivery.fetch_related("country")
            if delivery.country:
                contact_country = delivery.country
        contact_tax_number = commercial.tax_number or contact.tax_number

        company_record = await get_model("Company").filter(id=company_id).first()
        company_state_id = company_record.state_id if company_record else None
        supply_state_id = None
        checked_state = False

        # Get all auto-apply tax rules for this company
        tax_rules = (
            await cls.filter(Q(company__id=company_id) & Q(auto_apply=True) & Q(active=True))
            .prefetch_related(
                "country", "country_group", "country_group__countries",
                "excluded_country_group", "excluded_country_group__countries", "supply_states",
            )
            .order_by("sequence ASC")
            .all()
        )

        for rule in tax_rules:
            # Check Tax ID requirement
            if rule.tax_id_required and not contact_tax_number:
                continue
            if rule.tax_id_absent and contact_tax_number:
                continue
            if rule.state_condition != "Any State" or rule.supply_states:
                if not checked_state:
                    supply = state if state is not None else await cls.supply_state(contact, delivery)
                    supply_state_id = supply.id if supply is not None else None
                    checked_state = True
                if rule.supply_states and supply_state_id not in {state.id for state in rule.supply_states}:
                    continue
                if rule.state_condition != "Any State":
                    if not (company_state_id and supply_state_id):
                        continue
                    same = company_state_id == supply_state_id
                    if same != (rule.state_condition == "Same State as Company"):
                        continue

            # Check country match
            if rule.country and contact_country:
                if rule.country.id == contact_country.id:
                    return rule
                continue

            # Check country group match
            if rule.country_group and contact_country:
                group_country_ids = [c.id for c in rule.country_group.countries]
                if contact_country.id in group_country_ids:
                    return rule
                continue

            # Excluded group: only a contact we KNOW is elsewhere. An unknown country is
            # far more often a domestic customer with an incomplete address than a foreign
            # one, and matching it would zero-rate them.
            if rule.excluded_country_group:
                excluded_ids = {c.id for c in rule.excluded_country_group.countries}
                if contact_country and contact_country.id not in excluded_ids:
                    return rule
                continue

            # If no country/country_group specified and other conditions met
            if not rule.country and not rule.country_group:
                return rule

        return None


    async def apply_localization_rules(cls, module, company_id):
        """Create a fiscal localization's tax rules for one company.

        A tax rule belongs to a company, so a pack cannot ship its rules as shared seed
        records the way it ships taxes; it ships a TEMPLATE, `tax_rules.yaml` at the module
        root (beside `fiscal_defaults.yaml`, outside `data/` so the seed loader never reads
        it), and every company adopting the pack gets its own copy. Each rule is keyed by
        `<template identifier>_c<company id>`, so a second adoption creates nothing and a
        rule the company has since edited is never overwritten. Taxes, countries and groups
        are named by identifier; one that does not exist is a broken pack and raises.
        """
        import os
        import yaml as _yaml

        if not module or not module.path or not company_id:
            return
        path = os.path.join(module.path, "tax_rules.yaml")
        if not os.path.exists(path):
            return
        with open(path) as f:
            templates = _yaml.safe_load(f) or []

        async def by_identifier(model_name, identifier):
            if not identifier:
                return None
            record = await get_model(model_name).filter(identifier=identifier).first()
            if record is None:
                raise ConfigurationError(
                    f"{module.identifier}/tax_rules.yaml names {model_name} '{identifier}', which does not exist."  # i18n: diagnostic
                )
            return record.id

        with as_company(company_id):
            for template in templates:
                identifier = f"{template['identifier']}_c{company_id}"
                if await cls.filter(identifier=identifier).include_archived().first():
                    continue
                mappings = []
                for mapping in template.get("mappings") or []:
                    mappings.append(["create", {
                        "tax_src": await by_identifier("Tax", mapping["from"]),
                        "tax_dest": await by_identifier("Tax", mapping.get("to")),
                        "applies_to": mapping.get("applies_to", "All Products"),
                    }])
                states = []
                for code in template.get("states") or []:
                    state = await get_model("CountryState").filter(code=code).first()
                    if state is None:
                        raise ConfigurationError(
                            f"{module.identifier}/tax_rules.yaml names state '{code}', which does not exist."  # i18n: diagnostic
                        )
                    states.append(state.id)
                await cls.create(
                    identifier=identifier,
                    company=company_id,
                    supply_states=[["link", states]] if states else [],
                    name=template["name"],
                    sequence=template.get("sequence", 10),
                    auto_apply=template.get("auto_apply", True),
                    tax_id_required=template.get("tax_id_required", False),
                    tax_id_absent=template.get("tax_id_absent", False),
                    state_condition=template.get("state_condition", "Any State"),
                    country=await by_identifier("Country", template.get("country")),
                    country_group=await by_identifier("CountryGroup", template.get("country_group")),
                    excluded_country_group=await by_identifier(
                        "CountryGroup", template.get("excluded_country_group")
                    ),
                    notes=template.get("notes"),
                    tax_mappings=mappings,
                )


class TaxRuleTaxMapping(Model):
    """
    Tax mapping rule for a tax rule.
    Maps source tax to destination tax (or removes tax if destination is empty).
    """

    _verbose_name = "Tax Rule Tax Mapping"
    _name_field = "tax_src"

    tax_rule = ManyToOne(
        "TaxRule",
        related_name="tax_mappings",
        required=True,
        on_delete="CASCADE",
    )
    tax_src = ManyToOne(
        "Tax",
        related_name="tax_rule_src_taxes",
        required=True,
        description="Tax on Product",
        hint="Tax to be replaced",
        on_delete="CASCADE",
    )
    tax_dest = ManyToOne(
        "Tax",
        related_name="tax_rule_dest_taxes",
        description="Tax to Apply",
        hint="Replacement tax (leave empty to exempt from tax)",
        on_delete="SET NULL",
    )
    applies_to = Selection(
        choices=["All Products", "Goods", "Services"],
        default="All Products",
        description="Applies To",
        hint="Map the tax only on lines selling goods, or only services — e.g. an EU "
        "business buying goods is an intra-community supply, buying services is "
        "reverse-charged.",
    )


class TaxRuleAccountMapping(Model):
    """
    Account mapping rule for a tax rule.
    Maps source account to destination account.
    """

    _verbose_name = "Tax Rule Account Mapping"
    _name_field = "account_src"

    tax_rule = ManyToOne(
        "TaxRule",
        related_name="account_mappings",
        required=True,
        on_delete="CASCADE",
    )
    account_src = ManyToOne(
        "Account",
        related_name="tax_rule_src_accounts",
        required=True,
        description="Account on Product",
        hint="Account to be replaced",
        on_delete="CASCADE",
        # A rule substitutes the account a PRODUCT line posts to. The contact control
        # accounts are set by the document, never by a product, so they are not
        # substitutable here.
        filter="Q(type__nin=['Receivable', 'Payable'])",
    )
    account_dest = ManyToOne(
        "Account",
        related_name="tax_rule_dest_accounts",
        required=True,
        description="Account to Use",
        hint="Replacement account",
        on_delete="RESTRICT",
        filter="Q(type__nin=['Receivable', 'Payable'])",
    )


class FkTaxRuleState(Model):
    tax_rule = ManyToOne("TaxRule", related_name="tax_rule_states", on_delete="CASCADE")
    state = ManyToOne("CountryState", related_name="state_tax_rules", on_delete="CASCADE")
