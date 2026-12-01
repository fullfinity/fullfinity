# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Sign data migrations — hooks referenced by `data` ledger entries."""


async def make_signed_documents_private(env):
    """`data` id=1: executed contracts and signers' signature images were stored as PUBLIC
    attachments, and the filestore route serves a public attachment to anyone who names its
    (sequential) id. New ones are stored private; this makes the ones already written private
    too — otherwise every contract signed before the fix stays one id-enumeration away.

    Nothing that should keep working depends on them being public: staff open them through
    the request's own access rules, and signers through their token-checked signing page.

    Both producers (`_store_pdf` and `submit_signature`) stamp the attachment with its owning
    model and field, which is what selects them here. Idempotent, and a no-op on a fresh
    database.
    """
    await env.conn.execute(
        """
        UPDATE attachment
           SET is_public = false
         WHERE is_public
           AND ((model = 'SignatureRequest' AND field = 'signed_document')
             OR (model = 'SignatureField' AND field = 'value_signature'))
        """
    )
