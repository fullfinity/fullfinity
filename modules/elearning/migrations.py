# SPDX-License-Identifier: Apache-2.0
"""eLearning data migrations — hooks referenced by `data` ledger entries."""


async def make_lesson_documents_private(env):
    """`data` id=2: lesson documents (PDFs, slides, resources) were stored as PUBLIC
    attachments, so an Enrolled-only or Invite-only course's material could be fetched by
    anyone counting attachment ids. New ones are stored private and the lesson page signs
    the link after its own access check; this makes the existing ones private too.
    Idempotent, and a no-op on a fresh database.
    """
    await env.conn.execute(
        """
        UPDATE attachment
           SET is_public = false
         WHERE is_public
           AND model = 'Lesson'
           AND field = 'document'
        """
    )
