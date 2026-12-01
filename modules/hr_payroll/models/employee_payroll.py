# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class EmployeePayroll(Model):
    """What payroll needs to know about an employee beyond the contract."""

    __inherit__ = "Employee"

    # Several schemes treat members by when they FIRST joined social insurance, not by
    # when they joined this company: Saudi GOSI's 2024 law covers only people with no
    # contribution period before 3 July 2024, the UAE's 2023 pension law only Emiratis
    # who first entered work from 31 October 2023. The hire date cannot answer that.
    social_insurance_date = Date(
        description="Social Insurance Registration",
        hint="When the employee was first registered for social insurance anywhere, as the "
        "authority's record shows — not when they joined this company. Leave blank for a "
        "member registered before the current laws.",
        groups=["hr_manager"],
    )
