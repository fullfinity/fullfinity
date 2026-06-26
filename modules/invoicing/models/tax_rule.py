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
    tax_id_required = Boolean(
        default=False,
        description="Tax ID Required",
        hint="Only apply if contact has a Tax ID number",
    )

    # Mapping rules
    tax_mappings = OneToMany(
        "TaxRuleTaxMapping",
        related_name="tax_rule",
        description="Tax Mappings",
    )
    account_mappings = OneToMany(
        "TaxRuleAccountMapping",
        related_name="tax_rule",
        description="Account Mappings",
    )

    notes = Text(
        description="Notes",
    )

    async def map_tax(self, taxes: list) -> list:
        """
        Map a list of taxes to their tax rule equivalents.

        Args:
            taxes: List of Tax model instances

        Returns:
            List of mapped Tax model instances (may be different from input)
        """
        if not taxes:
            return []

        await self.fetch_related("tax_mappings", "tax_mappings__tax_src", "tax_mappings__tax_dest")

        # Build mapping dict: source tax id -> destination tax
        tax_map = {}
        for mapping in self.tax_mappings:
            if mapping.tax_src:
                tax_map[mapping.tax_src.id] = mapping.tax_dest

        result = []
        for tax in taxes:
            tax_id = tax.id
            if tax_id in tax_map:
                # Map to destination tax (could be None to remove the tax)
                dest_tax = tax_map[tax_id]
                if dest_tax is not None:
                    result.append(dest_tax)
            else:
                # Keep original tax if not in mapping
                result.append(tax)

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

    async def get_tax_rule(cls, contact, company=None) -> "TaxRule":
        """
        Determine the appropriate tax rule for a contact.

        Args:
            contact: Contact model instance
            company: Company model instance (optional, uses current company if not provided)

        Returns:
            TaxRule instance or None
        """
        env = env_ctx.get()

        if not company:
            company_ids = env.active_company_ids
            company_id = company_ids[0] if company_ids else None
        else:
            company_id = company.id

        if not company_id:
            return None

        # First check if contact has explicit tax rule
        await contact.fetch_related("tax_rule")
        if contact.tax_rule:
            return contact.tax_rule

        # Auto-apply logic
        await contact.fetch_related("country")
        contact_country = contact.country
        contact_tax_number = contact.tax_number

        # Get all auto-apply tax rules for this company
        tax_rules = (
            await cls.filter(Q(company__id=company_id) & Q(auto_apply=True) & Q(active=True))
            .prefetch_related("country", "country_group", "country_group__countries")
            .order_by("sequence ASC")
            .all()
        )

        for rule in tax_rules:
            # Check Tax ID requirement
            if rule.tax_id_required and not contact_tax_number:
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

            # If no country/country_group specified and other conditions met
            if not rule.country and not rule.country_group:
                return rule

        return None


class TaxRuleTaxMapping(Model):
    """
    Tax mapping rule for a tax rule.
    Maps source tax to destination tax (or removes tax if destination is empty).
    """

    _verbose_name = "Tax Rule Tax Mapping"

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


class TaxRuleAccountMapping(Model):
    """
    Account mapping rule for a tax rule.
    Maps source account to destination account.
    """

    _verbose_name = "Tax Rule Account Mapping"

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
    )
    account_dest = ManyToOne(
        "Account",
        related_name="tax_rule_dest_accounts",
        required=True,
        description="Account to Use",
        hint="Replacement account",
        on_delete="RESTRICT",
    )
