# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class SalaryStructurePayroll(Model):
    """Adds provenance/verification to a salary structure. Country packs ship
    `verified=False` until their rates have been checked against the authority for a
    given tax year — so an illustrative pack can never be mistaken for a compliant
    one (the GL bridge refuses to post from an unverified structure)."""

    __inherit__ = "SalaryStructure"

    # A standard structure is reloaded from its localization's data file on every update,
    # so the law reaches every customer the day it ships — and an edit to it would be put
    # back by the next update, without a word. So it is frozen, apart from what no data file
    # declares (and an update therefore never touches): whether it is in use, its
    # verification, its leave-advance valuation, and components the company adds to it. Deleting
    # one is refused by `is_system` itself. To change it, duplicate it.
    _controlled_edits = [{
        "id": "standard_structure",
        "condition": "Q(is_system=True)",
        "exclusions": [
            "active", "verified", "tax_year", "source", "leave_advance_structure", "components",
            "extra_basic_wage_components",
        ],
        "message": "This is a standard structure, kept up to date with the law by its payroll "
        "localization. Duplicate it to make one of your own.",
    }]
    _system_protected_message = (
        "This is a standard structure, kept up to date with the law by its payroll "
        "localization, so it can't be deleted. Archive it instead."
    )

    is_system = Boolean(
        default=False,
        clone=False,
        description="Standard Structure",
        hint="Shipped with a payroll localization and kept up to date with the law. "
        "Duplicate it to change it.",
    )
    verified = Boolean(
        default=False,
        description="Verified",
        hint="Rates checked against the tax authority for the stated year. Unverified "
        "structures are for testing/demo only.",
    )
    tax_year = Char(max_length=16, description="Tax Year", hint="e.g. 2024 or 2024-25.")
    source = Char(max_length=255, description="Source", hint="Authority / reference the rates came from.")
    # The settlement structures that pay out what employees on THIS structure accrue. Named
    # here, explicitly, because which gratuity applies follows the employee's pay structure
    # (a UAE contract accrues UAE gratuity) — not "whichever end-of-service structure is
    # installed". The same structure that settles a benefit measures its obligation.
    end_of_service_structure = ManyToOne(
        "SalaryStructure",
        related_name="end_of_service_for",
        on_delete="SET NULL",
        description="End-of-Service Structure",
        hint="The gratuity structure employees on this structure accrue. Its obligation is "
        "carried as a provision and settled by a Termination payslip on it. Leave blank when "
        "no end-of-service benefit is owed.",
    )
    leave_salary_structure = ManyToOne(
        "SalaryStructure",
        related_name="leave_salary_for",
        on_delete="SET NULL",
        description="Leave Salary Structure",
        hint="The structure that values untaken leave for employees on this structure. Leave "
        "blank to use the standard Leave Encashment structure.",
    )
    leave_advance_structure = ManyToOne(
        "SalaryStructure",
        related_name="leave_advance_for",
        on_delete="SET NULL",
        description="Leave Advance Structure",
        hint="The structure that values leave salary paid before time off starts, for "
        "employees on this structure. Leave blank to use the standard Leave Salary (Advance) "
        "structure.",
    )

    # The law's ceiling on recovering an employer's loan from one payslip, as a share of the
    # wage — Saudi Labor Law art. 92 says 10%. Shipped by the payroll localization; blank
    # where the law sets no loan-specific limit. Read by Employee Advances, where a company
    # setting may set a ceiling of its own instead.
    loan_recovery_cap = Float(
        nullable=True,
        description="Loan Recovery Limit (% of Wage)",
        hint="The most of an employee's wage the law lets one payslip take to recover a loan "
        "from the employer. Set by the payroll localization; blank when the law sets none.",
    )

    # ---- what "basic wage" means --------------------------------------------------------
    # The laws reckon a gratuity and leave pay on the "basic wage". A company may define it
    # more widely than its Basic line — basic and housing, or basic, housing and transport —
    # while the payslip keeps showing each as its own line. Settlement formulas read
    # `basic_wage`: the Basic line plus every component in either list below, each counted
    # once. Social insurance and the salary files keep reading the real Basic line: those
    # follow the authority's definitions, not the company's.
    basic_wage_components = ManyToMany(
        "SalaryComponent",
        related_name="basic_wage_by_law_for",
        through="FkStructureBasicWageComponent",
        description="Basic Wage Includes (by Law)",
        hint="Components the law itself counts as part of the basic wage, such as Bahrain's "
        "social allowance. Set by the payroll localization.",
    )
    extra_basic_wage_components = ManyToMany(
        "SalaryComponent",
        related_name="basic_wage_by_policy_for",
        through="FkStructureExtraBasicWageComponent",
        description="Also Counts as Basic Wage",
        hint="Components your company treats as part of the basic wage for end-of-service and "
        "leave pay — housing, say. They still show as their own lines on the payslip.",
        filter="Q(amount_type='Fixed')",
    )
