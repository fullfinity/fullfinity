# SPDX-License-Identifier: Apache-2.0
"""HR Contract data migrations — hooks referenced by this module's schema-change ledger
(schema_changes.yaml). Each hook takes ``env`` and is a no-op where it doesn't apply, so it
replays safely once per database via the id clock."""

import logging

logger = logging.getLogger(__name__)


async def add_year_to_contract_reference_pattern(env):
    """Put the year into the contract reference, which resets on it.

    The sequence shipped as ``CON/`` with a Yearly reset. A reset keeps a separate counter
    per period, so the first contract of every year formatted identically — CON/00001 in
    2018 and again in 2019 — against a unique ``contract_ref``. The module's own demo data
    spans 2018-2026 and so could not install at all; a real database only meets it on
    1 January, when the counter restarts and the first contract of the new year collides
    with the first of the old one.

    The seed is ``apply_once``, so correcting the data file fixes only NEW databases.
    Existing ones are corrected here.

    Deliberately narrow: it repairs the row only while it still looks exactly like what we
    shipped — our identifier, our prefix, still resetting Yearly. A sequence is the
    customer's numbering scheme, and someone who has set their own prefix has adopted it;
    rewriting that to fix our mistake would be us discarding their work. If they kept the
    Yearly reset and their own prefix, their pattern is theirs to correct.

    Existing references are left alone. They are ``CON/00001…`` from the current year's
    counter, which stays distinct from the ``CON/<year>/…`` this hands out next.
    """
    Sequence = env.model_cache.get("Sequence")
    if Sequence is None:
        return
    shipped = await Sequence.filter(
        identifier="hr_contract_sequence", prefix="CON/", reset_frequency="Yearly"
    ).first()
    if not shipped:
        return
    # Written with the "-" separator every shipped sequence uses; the prefix
    # MATCHED above stays "CON/", because that is what an existing database
    # carries and is exactly what identifies the row as still ours.
    await shipped.update(prefix="CON-%(year)s-")
    logger.info(
        "Contract reference sequence now carries the year (CON-<year>-00001) — a Yearly "
        "reset re-issued the same reference every January without it."
    )
