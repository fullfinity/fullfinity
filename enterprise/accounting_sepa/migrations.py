# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""SEPA data migrations — hooks referenced by `data` entries in schema_changes.yaml."""

from fullfinity.engine.base import elevate, get_model

SEPA_IDENTIFIER = "payment_method_sepa_ct"


async def _sepa_method_id():
    """The shipped SEPA payment method's id, creating it when the upgrade's data load has not
    run yet (replay comes first). The data load then finds it by identifier and updates it."""
    Method = get_model("PaymentMethod")
    method = await Method.filter(identifier=SEPA_IDENTIFIER).include_archived().first()
    if method is None:
        euro = await get_model("Currency").filter(identifier="EUR").include_archived().first()
        method = await Method.create(
            identifier=SEPA_IDENTIFIER, name="SEPA Credit Transfer", code="sepa_ct",
            kind="Bank File", currency=euro.id if euro else None, sequence=20,
        )
    return method.id


async def carry_sepa_batches_to_payment_methods(env):
    """SEPA batches became Payment Batches of the SEPA Credit Transfer method.

    The table, its file and every payment's batch link were carried by the rename entries
    before this one. What they cannot carry is meaning that used to be implicit:

    - a SEPA batch had no method — it WAS SEPA — so every existing batch gets the SEPA one;
    - a payment was SEPA-eligible just by having a recipient IBAN in euros, and is now
      eligible by its method — so every payment already in a batch, and every euro vendor
      payment to an IBAN that has no method, gets SEPA (otherwise a payment someone set up to
      pay by SEPA would silently stop being collected);
    - the batch's file attachment is filed under its old model and field name, so a download
      would find nothing.

    Idempotent: it only fills blanks and re-files attachments still under the old names.
    """
    conn = env.conn
    has_batches = await conn.fetchval("SELECT EXISTS (SELECT 1 FROM paymentbatch)")
    has_iban_payments = await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM payment p JOIN bankaccount b ON b.id = p.bank_account_id "
        "WHERE b.iban IS NOT NULL AND b.iban <> '')"
    )
    if not has_batches and not has_iban_payments:
        return
    with elevate():
        method_id = await _sepa_method_id()
    await conn.execute(
        "UPDATE paymentbatch SET payment_method_id = $1 WHERE payment_method_id IS NULL", method_id
    )
    await conn.execute(
        "UPDATE payment SET payment_method_id = $1 "
        "WHERE payment_method_id IS NULL AND ("
        "  payment_batch_id IS NOT NULL"
        "  OR (type = 'Send'"
        "      AND currency_id IN (SELECT id FROM currency WHERE name = 'EUR')"
        "      AND bank_account_id IN (SELECT id FROM bankaccount WHERE iban IS NOT NULL AND iban <> ''))"
        ")",
        method_id,
    )
    await conn.execute(
        "UPDATE attachment SET model = 'PaymentBatch', field = 'file' "
        "WHERE model = 'SepaBatch' AND field = 'sepa_file'"
    )
