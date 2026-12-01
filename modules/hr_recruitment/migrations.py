# SPDX-License-Identifier: Apache-2.0
"""HR Recruitment data migrations — hooks referenced by this module's schema-change ledger
(schema_changes.yaml). Each hook takes ``env`` and is a no-op where it doesn't apply, so it
replays safely once per database via the id clock."""

import logging

logger = logging.getLogger(__name__)


async def add_year_to_applicant_reference_pattern(env):
    """Put the year into the applicant reference, which resets on it.

    The sequence shipped as ``APP/`` with a Yearly reset. A reset keeps a separate counter
    per period, so the first applicant of every year formatted identically as APP/00001 —
    against a unique ``applicant_ref``. Applicants take their number from the current date
    rather than a field on the record, which makes the collision a New Year's Day one: the
    first applicant of January cannot be created until this is fixed.

    The seed is ``apply_once``, so correcting the data file fixes only NEW databases.
    Existing ones are corrected here.

    Narrow for the same reason as its sibling in hr_contract: it repairs the row only while
    it still looks exactly like what we shipped. A customer who set their own prefix has
    adopted the numbering scheme, and it is not ours to rewrite.
    """
    Sequence = env.model_cache.get("Sequence")
    if Sequence is None:
        return
    shipped = await Sequence.filter(
        identifier="hr_applicant_sequence", prefix="APP/", reset_frequency="Yearly"
    ).first()
    if not shipped:
        return
    # Written with the "-" separator every shipped sequence uses; the prefix
    # MATCHED above stays "APP/", because that is what an existing database
    # carries and is exactly what identifies the row as still ours.
    await shipped.update(prefix="APP-%(year)s-")
    logger.info(
        "Applicant reference sequence now carries the year (APP-<year>-00001) — a Yearly "
        "reset re-issued the same reference every January without it."
    )
