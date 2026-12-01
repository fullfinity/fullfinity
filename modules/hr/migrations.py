# SPDX-License-Identifier: Apache-2.0
"""Data migrations for the hr module (replayed once per database by `-u all`)."""

import logging

from fullfinity.engine.base import get_model

logger = logging.getLogger("fullfinity")


async def backfill_employee_work_contacts(env):
    """Give every existing employee the work contact the system now resolves on create.

    `work_contact` was a hand-managed picker on the employee form, and nothing ever filled
    it in — not on create, not in demo data, not anywhere in the shipped seed. Everything
    downstream reads it and therefore did nothing at all: the payee on an expense payable
    was null (so the liability never appeared in the aged payables report, which filters
    `contact_id IS NOT NULL`), an employee followed none of their own documents, and the
    schedule "your shifts are published" notice reached no one on any install.

    New employees resolve it in `Employee.create`. This repairs the ones already there,
    with the same rule and the same order: the linked user's contact when there is one,
    else an address-book match on the work email, else a new Person. Idempotent — an
    employee that already has a contact is skipped, so a re-run is a no-op.
    """
    Employee = get_model("Employee")
    repaired = 0
    # The archived are included on purpose: a former employee's expense payable is still
    # owed, and their historical journal lines want the same party as everyone else's.
    for employee in await Employee.filter().all():
        if employee.work_contact_id:
            continue
        contact = await Employee._resolve_work_contact(
            employee.name, employee.work_email, employee.user_id
        )
        if contact:
            await Employee.update([employee], work_contact=contact)
            repaired += 1
    if repaired:
        logger.info("hr: linked a work contact for %s employee(s).", repaired)
