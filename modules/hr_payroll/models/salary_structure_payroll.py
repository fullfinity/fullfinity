from fullfinity.engine.base import *


class SalaryStructurePayroll(Model):
    """Adds provenance/verification to a salary structure. Country packs ship
    `verified=False` until their rates have been checked against the authority for a
    given tax year — so an illustrative pack can never be mistaken for a compliant
    one (the GL bridge refuses to post from an unverified structure)."""

    __inherit__ = "SalaryStructure"

    verified = Boolean(
        default=False,
        description="Verified",
        hint="Rates checked against the tax authority for the stated year. Unverified "
        "structures are for testing/demo only.",
    )
    tax_year = Char(max_length=16, description="Tax Year", hint="e.g. 2024 or 2024-25.")
    source = Char(max_length=255, description="Source", hint="Authority / reference the rates came from.")
