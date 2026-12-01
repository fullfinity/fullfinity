# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


async def post_install():
    """Assign department managers from the demo employee hierarchy.

    Department.manager and Employee.department form a circular reference that demo YAML
    can't satisfy in a single pass — departments are created before the employees who
    head them, and the loader builds its existing-record cache once at file start, so a
    later "update" record would insert a duplicate instead of back-filling the manager.
    The reporting hierarchy itself is carried by Employee.manager in the demo data; this
    hook denormalizes the department-head pointer once both sides exist. Demo-only.
    """
    from fullfinity.engine.middleware import get_param

    try:
        demo = await get_param("demo")
    except Exception:
        return
    if demo != "true":
        return

    Department = get_model("Department")
    Employee = get_model("Employee")

    # department identifier -> heading employee identifier (mirrors the Employee.manager
    # chain seeded in demo/demo_hr.yaml)
    dept_heads = {
        "demo_hr_dept_management": "demo_employee_olivia_bennett",
        "demo_hr_dept_sales": "demo_employee_marcus_chen",
        "demo_hr_dept_engineering": "demo_employee_priya_sharma",
        "demo_hr_dept_support": "demo_employee_daniel_okafor",
        "demo_hr_dept_hr": "demo_employee_sophie_laurent",
    }
    for dept_ident, emp_ident in dept_heads.items():
        dept = await Department.filter(identifier=dept_ident).first()
        emp = await Employee.filter(identifier=emp_ident).first()
        if dept and emp:
            await dept.update(manager=emp)
