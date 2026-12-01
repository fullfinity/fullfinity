# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

# How the GST law treats a customer or supplier. Every Indian return reads it: GSTR-1 files a
# sale as B2B, B2C, export or SEZ by it, and GSTR-3B Table 3.2 lists inter-state sales to
# unregistered persons, composition dealers and UIN holders apart. A GSTIN alone cannot
# answer it — a composition dealer, an SEZ unit and a UN body all hold one.
GST_TREATMENTS = [
    "Registered Business",
    "Composition Dealer",
    "SEZ Unit or Developer",
    "Deemed Export",
    "UIN Holder",
    "Unregistered Business",
    "Consumer",
    "Overseas",
]
# Treatments only a person can know: kept while the contact still holds a GSTIN.
_DECLARED = ("Composition Dealer", "SEZ Unit or Developer", "Deemed Export", "UIN Holder")


class ContactGstTreatment(Model):
    __inherit__ = "Contact"

    gst_treatment = Selection(
        choices=GST_TREATMENTS,
        description="GST Treatment",
        calculate="compute_gst_treatment",
        store=True,
        readonly=False,
        hint="How GST treats this contact — read by GSTR-1 and GSTR-3B. Worked out from the "
        "GSTIN and the country; set Composition Dealer, SEZ Unit or Developer, Deemed Export "
        "or UIN Holder yourself, as the GSTIN does not say so.",
    )

    @Model.calculate("tax_number", "country", "entity_type")
    async def compute_gst_treatment(self):
        """Registered with a GSTIN, else an unregistered business or a consumer; anyone
        outside India is overseas. A treatment somebody declared stays while the GSTIN does."""
        india = await get_model("Country").filter(code="IND").first()
        india_id = india.id if india else None
        for record in self:
            has_gstin = bool((record.tax_number or "").strip())
            if record.country_id and record.country_id != india_id:
                record.gst_treatment = "Overseas"
            elif has_gstin:
                record.gst_treatment = (
                    record.gst_treatment if record.gst_treatment in _DECLARED else "Registered Business"
                )
            else:
                record.gst_treatment = "Consumer" if record.entity_type == "Person" else "Unregistered Business"

    async def gst_commercial_treatment(self):
        """The treatment of the business this contact belongs to — its company's, for a person
        or an address under one."""
        await self.fetch_related("parent")
        return (self.parent or self).gst_treatment
