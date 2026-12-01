# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

# GSTN's Unique Quantity Codes, as its GSTR-1 offline tool lists them — an external standard,
# kept verbatim. The return files the code before the hyphen.
GST_UQC = [
    "BAG-BAGS",
    "BAL-BALE",
    "BDL-BUNDLES",
    "BKL-BUCKLES",
    "BOU-BILLION OF UNITS",
    "BOX-BOX",
    "BTL-BOTTLES",
    "BUN-BUNCHES",
    "CAN-CANS",
    "CBM-CUBIC METERS",
    "CCM-CUBIC CENTIMETERS",
    "CMS-CENTIMETERS",
    "CTN-CARTONS",
    "DOZ-DOZENS",
    "DRM-DRUMS",
    "GGK-GREAT GROSS",
    "GMS-GRAMMES",
    "GRS-GROSS",
    "GYD-GROSS YARDS",
    "KGS-KILOGRAMS",
    "KLR-KILOLITRE",
    "KME-KILOMETRE",
    "LTR-LITRES",
    "MLT-MILILITRE",
    "MTR-METERS",
    "MTS-METRIC TON",
    "NOS-NUMBERS",
    "OTH-OTHERS",
    "PAC-PACKS",
    "PCS-PIECES",
    "PRS-PAIRS",
    "QTL-QUINTAL",
    "ROL-ROLLS",
    "SET-SETS",
    "SQF-SQUARE FEET",
    "SQM-SQUARE METERS",
    "SQY-SQUARE YARDS",
    "TBS-TABLETS",
    "TGM-TEN GROSS",
    "THD-THOUSANDS",
    "TON-TONNES",
    "TUB-TUBES",
    "UGS-US GALLONS",
    "UNT-UNITS",
    "YDS-YARDS",
]
# The UQC of each unit the product ships, by its identifier. A unit added later is "OTH-OTHERS"
# until somebody says otherwise.
_SHIPPED = {
    "uom_kg": "KGS-KILOGRAMS", "uom_g": "GMS-GRAMMES", "uom_m": "MTR-METERS", "uom_cm": "CMS-CENTIMETERS",
    "uom_l": "LTR-LITRES", "uom_ml": "MLT-MILILITRE", "uom_unit": "NOS-NUMBERS", "uom_dozen": "DOZ-DOZENS",
}


class UomGstUqc(Model):
    __inherit__ = "UoM"

    gst_uqc = Selection(
        choices=GST_UQC,
        description="GST Unit (UQC)",
        calculate="compute_gst_uqc",
        store=True,
        readonly=False,
        hint="The Unique Quantity Code GSTR-1 reports quantities in this unit under.",
    )

    @Model.calculate("identifier")
    async def compute_gst_uqc(self):
        for record in self:
            record.gst_uqc = record.gst_uqc or _SHIPPED.get(record.identifier or "", "OTH-OTHERS")

    def gst_uqc_code(self) -> str:
        """The code GSTR-1 files: KGS, NOS, OTH."""
        return (self.gst_uqc or "OTH-OTHERS").split("-", 1)[0]
