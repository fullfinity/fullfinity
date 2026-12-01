# SPDX-License-Identifier: Apache-2.0
"""Bytes whose last referring row has gone, waiting to be reclaimed.

Deleting an attachment used to unlink its file inline, before the row was even removed. That is
wrong in two ways, and both matter more against object storage than they ever did against a disk.

**It was not atomic.** The bytes went first and the transaction committed afterwards, so anything
that rolled the transaction back — a later constraint, a failing hook, a deadlock retry — left the
row alive and its file destroyed. Nothing detects that; it surfaces later as a record whose
document 404s. Enqueueing instead makes deletion part of the transaction: roll back and the queue
row disappears with everything else, and the bytes were never touched.

**It put a network round trip in the user's request.** Unlinking a file on disk is microseconds,
so the inline shape cost nothing and nobody noticed it was there. Against a bucket it is a real
request the user waits on — and if the store is unreachable, an unrelated delete fails outright.
Reclaiming afterwards takes it off the request path entirely and makes it retryable: a failed
sweep leaves the queue row, and the next run picks it up.

**The re-check is not redundant.** Content is addressed by hash, so between a delete and this
sweep somebody can upload a byte-identical file and get a new row pointing at the same key. The
sweep therefore asks again, at the moment it is about to delete, whether any live row still
references the checksum — which also closes the same race the inline version had and could not
see.
"""
import logging
from datetime import datetime, timedelta, timezone

from fullfinity.engine.base import *
from fullfinity.engine.config import get_config

logger = logging.getLogger(__name__)


class FilestoreReclaim(Model):
    _verbose_name = "Filestore Reclaim"
    _name_field = "checksum"

    checksum = Char(
        max_length=64,
        required=True,
        index=True,
        description="Checksum",
        hint="Content hash of the stored file awaiting reclamation.",
    )

    async def enqueue(cls, checksums):
        """Record that these checksums may no longer be referenced.

        Called from inside the deleting transaction, which is the whole point: it commits with
        the deletion or vanishes with it.

        **Skipped only while this model's own table does not exist.** A module update replaces
        records — a theme's image, a template's file — and each replacement deletes an
        attachment, which lands here. On the one upgrade that introduces this model the table is
        not there yet, and a failed INSERT does not merely fail: Postgres aborts the whole
        transaction, so a bookkeeping row would take the entire upgrade down with it. Every
        later upgrade queues normally — keying this on "mid-migration" instead would leak a few
        files on every upgrade forever, rather than once.

        Skipping leaks those bytes — they stay stored with no row referring to them. That is the
        right way to fail here: a leak is recoverable and invisible to users, whereas the two
        alternatives are not. Removing them inline instead would destroy them before the upgrade
        commits, so an upgrade that then rolled back would leave live rows whose files were gone.
        """
        env = env_ctx.get()
        checksums = [c for c in dict.fromkeys(checksums) if c]
        if not checksums:
            return

        from fullfinity.engine.models import model_table_is_live

        if not await model_table_is_live(cls):
            logger.info(
                "Not queueing %s file(s) for reclamation on %s: this database is being upgraded "
                "to the release that introduced the queue, so the table does not exist yet and "
                "these files stay stored with nothing referring to them.",
                len(checksums),
                env.db_name,
            )
            return

        # The queue is engine bookkeeping that every attachment delete writes, whoever is
        # deleting: its ACL grants create to no group on purpose (nobody queues reclaims by
        # hand), so the write carries the system's authority rather than the caller's.
        with elevate():
            await cls.create([{"checksum": checksum} for checksum in checksums])

    async def reclaim(cls, limit=1000):
        """Cron: delete the stored bytes for queued checksums nothing references any more.

        Bounded per run so one sweep cannot hold a worker indefinitely on a database that has
        just had a large deletion; whatever is left is taken by the next run.

        **`FILESTORE_RECLAIM_GRACE_MINUTES` holds bytes back for a while**, and it exists for
        one reason: a database can be rewound relative to its files. Restore a backup, or
        recover a point in time, and the database is asking for the files it had THEN — while
        the bucket only still holds what was never deleted SINCE. Anything reclaimed inside
        that window comes back as a row whose document 404s.

        The queue is where that is cheapest to fix: the entry already records when the last
        reference went, so waiting is one condition rather than a second mechanism (bucket
        versioning, a tombstone store, a restore-time repair pass). Set it to at least as far
        back as a restore can reach and no recoverable point can name a deleted file.

        Default 0 — unchanged behaviour for a deployment whose files and database are backed up
        together (one volume snapshot, one archive holding both), where they cannot drift apart
        and there is nothing to protect against. It is a deployment that keeps its files in
        object storage, separately from its database, that has to set this.
        """
        env = env_ctx.get()
        from fullfinity.engine import filestore

        queued = cls.filter()
        grace = int(get_config("FILESTORE_RECLAIM_GRACE_MINUTES", 0) or 0)
        if grace > 0:
            # `created_date` is stored tz-naive, and binding an aware value against a naive
            # column raises — so the cutoff is naive UTC too.
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            cutoff = now - timedelta(minutes=grace)
            # Queued, not deleted: `created_date` is when the last reference went away, which is
            # the instant a restore has to reach back past.
            queued = queued.filter(created_date__lt=cutoff)
        queued = await queued.order_by("id ASC").limit(limit).all()
        if not queued:
            return

        checksums = {row.checksum for row in queued if row.checksum}
        if checksums:
            # One query for the whole batch. A checksum that has come back into use since it was
            # queued is simply dropped from the batch — its row still goes, because the queue
            # entry has done its job either way.
            still_used = {
                row["checksum"]
                for row in await get_model("Attachment")
                .filter(checksum__in=list(checksums))
                .values("checksum")
                .all()
            }
            orphaned = sorted(checksums - still_used)
            if orphaned:
                # A clone made through this application was given its own copy of every file,
                # so nothing outside this database points at these bytes — unless the database
                # itself was copied here by Postgres, in which case the prefix belongs to the
                # database it was copied from and deleting would take ITS files.
                if not await env.filestore_owns_its_files():
                    logger.info(
                        "Retaining %s unreferenced file(s) on %s: it points at a filestore "
                        "prefix minted for another database, so they are not ours to delete.",
                        len(orphaned),
                        env.db_name,
                    )
                else:
                    # One request for the batch, not one per file.
                    await filestore.remove_many(await env.filestore_id(), orphaned)

        await cls.delete(queued)
