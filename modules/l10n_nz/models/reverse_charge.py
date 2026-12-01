# SPDX-License-Identifier: Apache-2.0
"""GST on imported services under the reverse charge — Goods and Services Tax Act 1985
s 8(4B), s 20(3C).

Who: a registered person whose taxable supplies are less than 95% of its total supplies (it
estimates so at acquisition, or finds so at the end of the adjustment period) must add GST at
15% to the price of services a non-resident supplies to it, where they would be taxable if
supplied in New Zealand. It is the SUPPLIER for output tax and the recipient for everything
else, so the GST is returned in full and claimed back only to the extent of taxable use. A
business at 95% or more does not reverse-charge at all — which is most of them, so nothing
here is on by default.

How it is modelled — explicit, per company, and visible as ordinary data:
- Two shipped taxes cover services used wholly one way: `nz_input_reverse_charge` (fully
  claimed) and `nz_input_reverse_charge_exempt_use` (not claimable).
- Services of mixed use are claimed at the share the business states: switching on
  Reverse Charge on Imported Services with a Taxable Use percentage gives the company a tax
  of its own whose distribution lines ARE that split — the claimed share to GST receivable
  (Box 11), the rest to GST not claimable (the exempt-use worksheet lines). The engine books
  and reports it like any tax; nothing reweights a tax behind the user's back. A different
  percentage makes a new tax, so bills already posted keep the share they were claimed at.
- The company's Outside New Zealand tax rule maps a services purchase from a supplier abroad
  to that tax while the setting is on, and back to No GST when it is off — only where the
  rule still maps it to one of those, so a rule the company changed is left alone and the
  settings say so.
"""
from fullfinity.engine.base import *

_STANDARD = "nz_input_gst_15"
_NO_GST = "nz_input_no_gst"
_FULLY_CLAIMED = "nz_input_reverse_charge"
_NOT_CLAIMABLE = "nz_input_reverse_charge_exempt_use"
_RULE = "nz_tax_rule_abroad"


def _mixed_use_identifier(company_id, share):
    return f"{_FULLY_CLAIMED}_c{company_id}_{share:g}"


class ConfigurationNzReverseCharge(Model):
    __inherit__ = "Configuration"

    # Per company: the 95% test is one business's, and two companies in a group can fall on
    # either side of it.
    nz_reverse_charge_services = Boolean(
        default=False,
        description="Reverse Charge on Imported Services",
        hint="Switch on when your taxable supplies are less than 95% of all your supplies over "
        "12 months — a business that also makes exempt supplies such as financial services or "
        "residential rent. GST is then added to services from suppliers outside New Zealand, "
        "returned in Box 5, and claimed in Box 11 only to the extent of your taxable use.",
        company_scoped=True, groups=["invoicing_admin"],
    )
    nz_imported_services_taxable_use = Float(
        nullable=True,
        description="Taxable Use of Imported Services",
        hint="The percentage of imported services you expect to use for making taxable "
        "supplies: the part of their GST you claim. Work it out in a fair and reasonable "
        "way, for example from your taxable supplies' share of all your supplies.",
        company_scoped=True, groups=["invoicing_admin"],
    )

    async def action_save(self):
        """Apply the company's reverse charge when it is switched on or off, or its taxable
        use changes: the tax for its share, and the Outside New Zealand rule pointed at it."""
        env = env_ctx.get()
        company_id = env.company_id
        on = bool(self.nz_reverse_charge_services)
        share = self.nz_imported_services_taxable_use
        Configuration = get_model("Configuration")
        was_on = bool(await Configuration.get_config("nz_reverse_charge_services", company_id))
        old_share = await Configuration.get_config("nz_imported_services_taxable_use", company_id)
        changed = on != was_on or (on and share != old_share)
        if changed and on:
            # Checked before saving, so a company that cannot reverse-charge is not left
            # marked as one.
            if share is None or share < 0 or share > 100:
                raise UserError(t(
                    "Enter the percentage of imported services you use for making taxable "
                    "supplies, from 0 to 100: it is the part of their GST you claim."
                ))
            module = await get_model("Module").filter(identifier="l10n_nz").first()
            adopted = await get_model("CompanyConfig").get_value("fiscal_localization", company_id)
            if module is None or not adopted or int(adopted) != module.id:
                raise UserError(t(
                    "The reverse charge on imported services is part of New Zealand GST. Choose "
                    "the New Zealand fiscal localization for this company first."
                ))
        result = await super().action_save()
        if not changed or (not on and not was_on):
            return result
        with elevate(), as_company(company_id):
            tax = await self.nz_reverse_charge_tax(company_id, share) if on else (
                await get_model("Tax").filter(identifier=_NO_GST).first()
            )
            pointed = await self.nz_point_overseas_services(company_id, tax)
        if result is not None:
            return result
        if not pointed:
            return {
                "type": "notify",
                "color": "orange",
                "message": t(
                    "The Outside New Zealand tax rule has been changed, so it was left as it is. "
                    "Use {tax} on bills for services from suppliers outside New Zealand, or set "
                    "it on the rule.",
                    tax=tax.name,
                ),
            }
        if on:
            return {
                "type": "notify",
                "color": "green",
                "message": t(
                    "Services from suppliers outside New Zealand are now reverse-charged, "
                    "claiming {share}% of their GST.",
                    share=f"{share:g}",
                ),
            }
        return {
            "type": "notify",
            "color": "blue",
            "message": t("Services from suppliers outside New Zealand carry no GST again."),
        }

    async def nz_reverse_charge_tax(cls, company_id, share):
        """The reverse-charge tax claiming `share` percent of the GST: a shipped one at 100 or
        0, otherwise the company's own, made on first use from the shipped two — whose
        boxes and accounts are the one answer for where each share reports and books."""
        Tax = get_model("Tax")
        if share >= 100:
            return await Tax.filter(identifier=_FULLY_CLAIMED).first()
        if share <= 0:
            return await Tax.filter(identifier=_NOT_CLAIMABLE).first()
        identifier = _mixed_use_identifier(company_id, share)
        existing = await Tax.filter(identifier=identifier).first()
        if existing is not None:
            return existing
        claimed = await Tax.filter(identifier=_FULLY_CLAIMED).prefetch_related("distribution_lines").first()
        unclaimed = await Tax.filter(identifier=_NOT_CLAIMABLE).prefetch_related("distribution_lines").first()
        if claimed is None or unclaimed is None:
            raise ConfigurationError(
                "l10n_nz ships the reverse-charge taxes; update the module to restore them."  # i18n: diagnostic
            )
        claimed_line, unclaimed_line = claimed.distribution_lines[0], unclaimed.distribution_lines[0]
        return (await Tax.create(
            identifier=identifier,
            name=t(
                "GST 15% Reverse Charge on Imported Services, {share}% Claimed", share=f"{share:g}",
            ),
            rate=claimed.rate,
            computation_method="Exclusive",
            sequence=claimed.sequence + 5,
            applies_on="Purchase",
            affect_subsequent_taxes=False,
            vat_category=claimed.vat_category,
            exemption_reason=claimed.exemption_reason,
            self_assessed=True,
            self_assessed_account=claimed.self_assessed_account_id,
            self_assessed_box=claimed.self_assessed_box_id,
            self_assessed_base_box=claimed.self_assessed_base_box_id,
            # The claimed share reports with the purchases, as the fully claimed tax does;
            # the share not claimed names the not-claimable tax's boxes on its own line.
            tax_box=claimed.tax_box_id,
            base_box=claimed.base_box_id,
            companies=[["link", [company_id]]],
            distribution_lines=[
                ["create", {
                    "sequence": 10, "percentage": share,
                    "account": claimed_line.account_id, "refund_account": claimed_line.refund_account_id,
                }],
                ["create", {
                    "sequence": 20, "percentage": 100 - share,
                    "account": unclaimed_line.account_id, "refund_account": unclaimed_line.refund_account_id,
                    "tax_component": t("GST Not Claimed"),
                    "tax_box": unclaimed.tax_box_id, "base_box": unclaimed.base_box_id,
                }],
            ],
        ))[0]

    async def nz_point_overseas_services(cls, company_id, tax):
        """Point the company's Outside New Zealand rule's services purchases at `tax`. Only
        where it still maps them to No GST or a reverse-charge tax — anything else is the
        company's own choice. Returns whether it did."""
        Tax = get_model("Tax")
        rule = await get_model("TaxRule").filter(identifier=f"{_RULE}_c{company_id}").first()
        standard = await Tax.filter(identifier=_STANDARD).first()
        if rule is None or standard is None or tax is None:
            return False
        ours = {
            record.id
            for record in await Tax.filter(
                Q(identifier__in=[_NO_GST, _FULLY_CLAIMED, _NOT_CLAIMABLE])
                | Q(identifier__startswith=f"{_FULLY_CLAIMED}_c{company_id}_")
            ).all()
        }
        await rule.fetch_related("tax_mappings")
        mapping = next(
            (m for m in rule.tax_mappings if m.tax_src_id == standard.id and m.applies_to == "Services"),
            None,
        )
        if mapping is None or mapping.tax_dest_id not in ours:
            return False
        if mapping.tax_dest_id != tax.id:
            await mapping.update(tax_dest=tax.id)
        return True
