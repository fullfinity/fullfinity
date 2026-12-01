# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The declaration a VAT return is sent to HMRC with.

Opened from the Tax Return screen on one of HMRC's open periods. It shows the nine boxes as
they stand in the books when it opens — the figures the user is declaring — and HMRC's
prescribed declaration. Submitting sends exactly those figures, and refuses if the books
moved while it was open (`MtdVatReturn.submit`).
"""

from fullfinity.engine.base import *


class MtdSubmitWizard(Model):
    _verbose_name = "Submit VAT Return"
    _transient = True

    vat_return = ManyToOne("MtdVatReturn", related_name="submit_wizards", required=True,
                           on_delete="CASCADE", description="VAT Period")
    currency = ManyToOne("Currency", related_field="vat_return__company__currency", store=False,
                         related_name="mtd_submit_wizards", on_delete="SET NULL", description="Currency")
    box_1 = Monetary(description="Box 1: VAT due on sales and other outputs", currency_field="currency")
    box_2 = Monetary(description="Box 2: VAT due on acquisitions from EU member states", currency_field="currency")
    box_3 = Monetary(description="Box 3: Total VAT due", currency_field="currency")
    box_4 = Monetary(description="Box 4: VAT reclaimed on purchases and other inputs", currency_field="currency")
    box_5 = Monetary(description="Box 5: Net VAT to pay to HMRC or reclaim", currency_field="currency")
    box_6 = Monetary(description="Box 6: Total value of sales excluding VAT", currency_field="currency")
    box_7 = Monetary(description="Box 7: Total value of purchases excluding VAT", currency_field="currency")
    box_8 = Monetary(description="Box 8: Total value of goods supplied to EU member states", currency_field="currency")
    box_9 = Monetary(description="Box 9: Total value of acquisitions from EU member states", currency_field="currency")
    net_direction = Selection(choices=["To Pay", "To Reclaim"], description="Net VAT Is")
    declaration = Boolean(default=False, description="I confirm the declaration")

    async def _default_get(cls, context: dict = None) -> dict:
        """The figures as the books stand now, for the period the wizard was opened on."""
        values = await super()._default_get(context)
        return_id = (context or {}).get("default_vat_return")
        if return_id:
            vat_return = await get_model("MtdVatReturn").filter(id=int(return_id)).first()
            if vat_return is not None:
                boxes = await vat_return._computed_boxes()
                values.update(boxes)
                values["net_direction"] = "To Reclaim" if boxes["box_4"] > boxes["box_3"] else "To Pay"
        return values

    @Model.client_callable
    async def action_submit(self):
        if not self.declaration:
            raise UserError(t("Confirm the declaration before submitting the return."))
        await self.fetch_related("vat_return")
        reviewed = {
            "box_1": self.box_1, "box_2": self.box_2, "box_3": self.box_3, "box_4": self.box_4,
            "box_5": self.box_5, "box_6": self.box_6, "box_7": self.box_7, "box_8": self.box_8,
            "box_9": self.box_9,
        }
        receipt = await self.vat_return.submit(reviewed)
        if receipt is None:
            return {"type": "close", "reload": True, "color": "orange",
                    "notify": t("HMRC already has a return for this period, sent from other software. "
                                "It is now shown as Filed Elsewhere; nothing was sent.")}
        return {"type": "close", "reload": True,
                "notify": t("VAT return sent to HMRC. Form bundle number {number}.",
                            number=receipt.get("formBundleNumber"))}
