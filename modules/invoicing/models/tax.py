from fullfinity.engine.base import *


class Tax(Model):
    _verbose_name = "Tax"
    _track = True
    name = Char(
        max_length=255,
        description="Tax Name",
        required=True,
    )
    rate = Float(
        description="Tax Rate",
        required=True,
    )
    computation_method = Selection(
        choices=["Inclusive", "Exclusive"],
        description="Tax Computation Method",
        required=True,
        default="Exclusive",
    )
    label = Char(
        max_length=255,
        description="Tax Label",
    )
    sequence = Integer(
        description="Tax Computation Sequence",
        default=10,
    )
    applies_on = Selection(
        choices=["Sale", "Purchase", "Both"],
        description="Applicable On",
        required=True,
        default="Both",
    )
    affect_subsequent_taxes = Boolean(
        description="Include Tax in Base for Subsequent Taxes",
        default=False,
    )
    distribution_lines = OneToMany(
        "TaxDistribution",
        related_name="tax",
        description="Distribution Lines for Account Allocation",
    )

    async def compute_tax(cls, taxes, base_amount, is_refund=False, company_id=None, totals_only=False) -> dict:
        """
        Compute multiple taxes on a base amount.

        Args:
            taxes: List of Tax objects that apply to the invoice line.
            base_amount: The base amount before taxes (can be negative for credit notes).
            is_refund: If True, use refund accounts for tax distribution.
            company_id: Optional company ID for validating tax accounts belong to company.
            totals_only: If True, only compute total tax amount without fetching
                distribution lines or accounts. Much faster for UI effects.

        Returns:
            A dictionary containing the total tax amount and breakdown per tax.
            Tax amounts preserve the sign of base_amount (negative for credit notes).
        """
        if not taxes:
            return {"total": 0, "lines": []}  # No taxes, return empty result

        taxes = sorted(taxes, key=lambda t: t.sequence)  # Apply taxes in sequence
        total_tax = 0
        tax_lines = []

        # Preserve sign for credit notes - tax calculation uses absolute values,
        # then we apply the original sign
        sign = 1 if base_amount >= 0 else -1
        abs_base = abs(base_amount)

        for tax in taxes:
            # Calculate tax on absolute base, considering cumulative taxes
            abs_tax_base = abs_base if not tax.affect_subsequent_taxes else abs_base + abs(total_tax)

            # Compute tax amount based on method
            if tax.computation_method == "Exclusive":
                abs_tax_amount = abs_tax_base * (tax.rate / 100)
            else:  # Inclusive
                abs_tax_amount = abs_tax_base - (abs_tax_base / (1 + tax.rate / 100))

            # Apply original sign to tax amount
            tax_amount = abs_tax_amount * sign

            if not totals_only:
                # Fetch distribution lines (fetch_related is idempotent - checks _fetched_fields internally)
                await tax.fetch_related("distribution_lines")
                distribution_lines = tax.distribution_lines

                if not distribution_lines:
                    raise UserError(f"The tax '{tax.name}' must have distribution lines")

                # Validate that distribution percentages sum to 100%
                total_percentage = sum(line.percentage for line in distribution_lines)
                if abs(total_percentage - 100) > 0.01:
                    raise UserError(
                        f"Tax '{tax.name}' distribution lines must sum to 100% (currently {total_percentage}%)"
                    )

                # Distribute the tax among the accounts
                for line in distribution_lines:
                    await line.fetch_related("account", "refund_account")
                    account = line.refund_account if is_refund else line.account

                    # Validate account belongs to document's company (if company_id provided)
                    if company_id and account:
                        await account.fetch_related("companies")
                        # Account must either have no company restriction OR include the document's company
                        if account.companies:
                            company_ids = [c.id for c in account.companies]
                            if company_id not in company_ids:
                                raise UserError(
                                    f"Tax '{tax.name}' has account '{account.code} - {account.name}' "
                                    f"which is not available for the document's company. "
                                    f"Please configure company-specific tax distribution."
                                )

                    allocated_amount = tax_amount * (line.percentage / 100)
                    # Apportion the taxable base by the same percentage so that
                    # summing `base` per tax across its distribution lines recovers
                    # the true base (no double-counting when a tax splits accounts).
                    allocated_base = (abs_tax_base * sign) * (line.percentage / 100)
                    tax_lines.append(
                        {
                            "tax": tax.name,
                            "tax_id": tax.id,
                            "account": account.id if account else None,
                            "amount": allocated_amount,
                            "base": allocated_base,
                            "label": tax.label or tax.name,
                        }
                    )

            total_tax += tax_amount  # Update total tax (preserves sign)

        return {"total": total_tax, "lines": tax_lines}


class TaxDistribution(Model):
    _verbose_name = "Tax Distribution"
    tax = ManyToOne(
        "Tax",
        related_name="distribution_lines",
        required=True,
        description="Tax",
        on_delete="CASCADE",
    )
    sequence = Integer(
        description="Sequence",
        default=10,
    )
    account = ManyToOne(
        "Account",
        related_name="distribution_lines",
        required=True,
        description="Account",
        on_delete="RESTRICT",
    )
    percentage = Float(
        description="Percentage of Tax Allocated",
        required=True,
    )
    refund_account = ManyToOne(
        "Account",
        related_name="refund_distribution_lines",
        required=True,
        description="Refund Account",
        on_delete="RESTRICT",
    )


class FkProductSaleTax(Model):
    """Junction table for Product sale taxes."""

    _verbose_name = "Product Sale Tax"

    product = ManyToOne(
        "Product",
        related_name="fk_sale_taxes",
        required=True,
        on_delete="CASCADE",
    )
    tax = ManyToOne(
        "Tax",
        related_name="fk_product_sales",
        required=True,
        on_delete="CASCADE",
    )


class FkProductPurchaseTax(Model):
    """Junction table for Product purchase taxes."""

    _verbose_name = "Product Purchase Tax"

    product = ManyToOne(
        "Product",
        related_name="fk_purchase_taxes",
        required=True,
        on_delete="CASCADE",
    )
    tax = ManyToOne(
        "Tax",
        related_name="fk_product_purchases",
        required=True,
        on_delete="CASCADE",
    )
