# SPDX-License-Identifier: Apache-2.0
"""Manufacturing data migrations — hooks referenced by `data` ledger entries."""


async def make_worksheet_documents_private(env):
    """`data` id=9: worksheet documents (engineering drawings, spec sheets) on routing
    operations and work orders were stored as PUBLIC attachments, and the filestore route
    serves a public attachment to anyone who names its sequential id. New ones are stored
    private; this makes the ones already written private too.

    Nothing that should keep working depends on them being public: the backend forms read
    them with the user's own session, and the Shop Floor kiosk hands the operator a signed
    URL. Idempotent, and a no-op on a fresh database.
    """
    await env.conn.execute(
        """
        UPDATE attachment
           SET is_public = false
         WHERE is_public
           AND model IN ('WorkOrder', 'BomOperation')
           AND field = 'worksheet_document'
        """
    )
