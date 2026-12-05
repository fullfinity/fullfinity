# SPDX-License-Identifier: Apache-2.0
import hashlib
import mimetypes

from fullfinity.engine.base import *
from fullfinity.engine import filestore

import subprocess
import base64
import logging

logger = logging.getLogger(__name__)


async def _refresh_record_files(attachments_or_placements):
    """Tell every client holding the record that its file list changed.

    Fired from the WRITE, not from the callers: an attachment reaches a record from the
    upload route, from `create_from_file`, from a File field being set, and from any module
    that files a generated document — and every one of them would otherwise leave an open
    screen showing a list that is missing the file, until someone reloaded the page.
    Nobody should have to remember this, so nobody is asked to.

    Accepts attachment records or ``(model, record)`` pairs, so a delete can pass the
    placement it read before the rows went away."""
    try:
        from fullfinity.engine.websocket import notify_record_related

        placements = {
            (a[0], a[1]) if isinstance(a, tuple) else (a.model, a.record)
            for a in attachments_or_placements
        }
        for model, record in placements:
            if model and record:
                await notify_record_related(model, record, "files")
    except Exception as e:  # a stale list is not worth failing the write over
        logger.warning(f"Attachment list refresh failed: {e}")


class Attachment(Model):
    _verbose_name = "Attachment"
    name = Char(max_length=255, required=True)
    checksum = Char(max_length=64, index=True)
    filepath = Char(max_length=1024)  # Path to file in the filesystem
    is_public = Boolean(default=False)  # Whether the file is public or not
    mimetype = Char(max_length=255)
    file_size = Integer()
    model = Char(
        max_length=255,
    )
    record = Integer(nullable=True)
    field = Char(
        max_length=255,
    )
    # An image the editor embedded in a rich-text field, rather than a document filed against
    # the record. Both are attachments on the same record with no `field`, so without this the
    # Files panel lists every picture dropped mid-sentence beside the contracts and invoices
    # somebody deliberately uploaded.
    #
    # It is NOT expressible through `field`, which looks like it should carry it: writing the
    # rich-text field's name there would opt the row into the File-field contract below —
    # one attachment per field, replaced on upload — so the second image in a paragraph would
    # silently delete the first.
    inline = Boolean(
        default=False,
        description="Embedded in Content",
    )
    base64 = Text()
    url = Char(description="URL", max_length=255, store=False, calculate="get_url")

    def attachment_id(cls, value):
        """The attachment id out of whatever a serialized File field handed us — a bare id,
        a numeric string, or the ``{"id": …}`` dict it serializes to while the row is still
        in the identity map. `None` when the value names no attachment."""
        if isinstance(value, dict):
            value = value.get("id")
        if value is None or value == "":
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    async def signed_urls(cls, attachment_ids, size=None, ttl=3600):
        """`{attachment_id: signed_url}` for a batch of attachments, in ONE query.

        A filestore URL is HMAC-signed, so a client cannot build one — it has to ask. That
        turned every payload carrying attachment *ids* (a chatter thread's author avatars,
        a followers list) into one extra request per distinct picture, each a full round
        trip after the payload had already landed. A route that serves pictures resolves
        them here instead and sends URLs.

        `size` names the rendition to serve — pass the pixel size the caller DRAWS at; the
        next rendition up serves it (`rendition_size`).

        **Only for ids the caller is already authorised to see** — the pictures IN a payload
        it is being sent. A signed URL grants access to those bytes to whoever holds it, so
        this must never be handed ids that arrived from the client. (`/api/files/<id>/url`
        stays the entry point for that case: it re-checks the attachment's parent record.)

        Takes ids as a serialized payload actually carries them: a bare id, or the
        ``{"id": …}`` shape a File field serializes to when the row is still in the identity
        map. Both reach here from the same field on the same route depending only on whether
        the record was just written, so accepting one and raising on the other is a bug that
        waits for a cache miss to appear.
        """
        ids = [i for i in (cls.attachment_id(v) for v in attachment_ids) if i]
        if not ids:
            return {}
        from fullfinity.engine.utils import build_file_url

        # The checksum is what makes the URL cacheable across loads (content-addressed), so
        # it is read here rather than left off — but nothing else about the row is needed.
        rows = await cls.filter(id__in=list(set(ids))).values("id", "checksum").all()
        return {
            row["id"]: build_file_url(row["id"], checksum=row.get("checksum"), size=size, ttl=ttl)
            for row in rows
        }

    @Model.calculate("id")
    async def get_url(self) -> str:
        for record in self:
            if record.id is not None:
                base_url = await get_base_url()
                record.url = base_url + "/filestore/view/" + str(record.id)
            else:
                record.url = ""

    async def _process_base64_file(cls, base64_content, name):
        """Helper to process base64 content and write to the filestore."""
        file_content = base64.b64decode(base64_content)
        checksum = hashlib.sha256(file_content).hexdigest()

        store_id = await env_ctx.get().filestore_id()

        try:
            # The key IS what gets stored on the row — never an absolute path. The DB must not
            # be coupled to a specific FILESTORE_PATH, or the same records 404 when served from
            # an environment that mounts the filestore elsewhere (local vs container, remounted
            # volume), and under object storage there is no local path to store in the first
            # place. It is resolved against the live backend at read time.
            rel_path = await filestore.write_bytes(store_id, checksum, file_content)
        except Exception as e:
            raise Exception(f"Failed to write the file for checksum {checksum}") from e

        return {
            "checksum": checksum,
            "filepath": rel_path,
            "mimetype": mimetypes.guess_type(name)[0] or "application/octet-stream",
            "file_size": len(file_content),
            "base64": None,  # Clear base64 as it's not stored
        }

    def _check_storage_fields(cls, vals):
        """`checksum` and `filepath` locate the bytes on disk, and they are ordinary columns a
        user with write access can set. A crafted value (`../../config.yaml`, `/etc/passwd`)
        made the filestore serve any file on the server. Only a genuine content checksum and a
        relative path inside the store are accepted — what the upload helpers always produce."""
        from fullfinity.engine.filestore import valid_checksum

        checksum = vals.get("checksum")
        if checksum and not valid_checksum(checksum):
            raise ValidationError(t("This is not a valid file checksum."))
        filepath = vals.get("filepath")
        if filepath and (filepath.startswith("/") or "\\" in filepath or ".." in filepath.split("/")):
            raise ValidationError(t("This is not a valid file location."))

    async def create(cls, records):
        # Process base64 for each record
        for record in records:
            base64_content = record.get("base64")
            name = record.get("name")
            if base64_content and name:
                record.update(await cls._process_base64_file(base64_content, name))
            cls._check_storage_fields(record)

        result = await super().create(records)
        await _refresh_record_files(result)
        return result

    async def update(cls, records, **vals):
        # Process base64 if provided in vals
        base64_content = vals.get("base64")
        name = vals.get("name")
        if base64_content:
            # Need name from vals or from first record
            if not name and records:
                name = records[0].name
            if name:
                vals.update(await cls._process_base64_file(base64_content, name))
        cls._check_storage_fields(vals)

        return await super().update(records, **vals)

    async def delete(cls, records):
        """Delete attachments, queueing their bytes for reclamation.

        The bytes are NOT unlinked here. Doing that inline destroyed them before the transaction
        committed — so a rollback left the row alive and its file gone — and put a round trip to
        the storage backend inside the user's request. Queueing instead makes the deletion atomic
        (the queue row commits with the delete, or disappears with it) and moves the reclaim to a
        sweep that can be retried. See `FilestoreReclaim`.
        """
        checksums = [r.checksum for r in records if r.checksum]
        # Read where they were attached BEFORE the rows go away.
        placements = [(r.model, r.record) for r in records]

        result = await super().delete(records)

        # After the rows are gone, so the sweep's "is anything still using this?" question is
        # asked of a world where these no longer exist.
        await get_model("FilestoreReclaim").enqueue(checksums)
        await _refresh_record_files(placements)
        return result

    async def queue_import_round(cls, class_name, token, body, task_id, state):
        """Queue the next round of a background import (engine/api import_run) as a job."""
        from fullfinity.engine.api.api import import_round_key

        # Three attempts: a round that raises reports it and stops by itself (run_import_round);
        # these are for a worker that died in the middle of one.
        await enqueue(cls.run_import_round, class_name, token, body, task_id, state,
                      key=import_round_key(token), attempts=3)

    async def run_import_round(cls, class_name, token, body, task_id, state):
        """One round of a background import — a background job."""
        from fullfinity.engine.api.api import run_import_round

        await run_import_round(class_name, token, body, task_id, state)

    async def reap_stale_import_sessions(cls):
        """Cron: purge abandoned data-import temp files (raw uploads + parsed
        stores) left behind when a user closes the wizard mid-import without
        cancelling. Runs per database against its own filestore import_tmp dir."""
        from fullfinity.engine.api.api import _reap_stale_import_sessions

        # Resolve this database's filestore id first, so the scratch is looked for under the
        # prefix it owns — with the id not yet cached the name was used, which is how a cron run
        # left a `<db_name>/import_tmp` behind for every database it visited.
        await env_ctx.get().filestore_id()
        _reap_stale_import_sessions(max_age_hours=24)

    async def create_from_file(cls, file_content, filename, model=None, record=None, field=None, is_public=False, inline=False):
        """Create an attachment from a file, handling duplicates and targeted deletion."""
        file_content = base64.b64decode(file_content)
        checksum = hashlib.sha256(file_content).hexdigest()
        store_id = await env_ctx.get().filestore_id()

        # Delete existing attachment if model, record, and field are provided
        if model is not None and record is not None and field is not None:
            await get_model("Attachment").filter(model=model, record=record, field=field).delete()

        # Write through the filestore helper, which owns the layout and the atomicity of the
        # write — a bare open() here is what left the parent directories missing. What comes
        # back is the storage KEY, which is also what the row stores (see _process_base64_file).
        try:
            rel_path = await filestore.write_bytes(store_id, checksum, file_content)
        except Exception as e:
            raise IOError(f"Failed to store the file for checksum {checksum}") from e

        # Detect the MIME type
        mimetype = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        file_size = len(file_content)

        # Create a new attachment record
        attachment_data = {
            "name": filename,
            "checksum": checksum,
            "filepath": rel_path,
            "mimetype": mimetype,
            "file_size": file_size,
            "is_public": is_public,
            "inline": inline,
        }

        # Include model, record, and field if provided
        if model is not None:
            attachment_data["model"] = model
        if record is not None:
            attachment_data["record"] = record
        if field is not None:
            attachment_data["field"] = field

        # Save the attachment using the ORM
        attachment = await get_model("Attachment").create(**attachment_data)

        # Return the inserted ID
        return attachment.id

    async def identical_in_place(cls, model, record, field, file_content: bytes, filename: str):
        """The id of the attachment already in this record's field when it holds exactly
        `file_content` under `filename` — else None.

        Re-saving a field with the bytes it already has used to delete its attachment and
        create a byte-identical one. Every module install re-registers every integration's
        logo and every theme's thumbnail that way: over a thousand rows rewritten, and as many
        entries queued for a reclaim sweep that could only find them still in use — enough to
        push genuinely orphaned files past a sweep's batch.
        """
        if model is None or record is None or field is None:
            return None
        current = await cls.filter(model=model, record=record, field=field).with_fields(
            "id", "checksum", "name"
        ).first()
        if current is None or current.name != filename:
            return None
        if current.checksum != hashlib.sha256(file_content).hexdigest():
            return None
        return current.id

    async def remove_from_attachment(cls, model=None, record=None, field=None):
        """Remove the attachment bound to one record's field.

        The row goes unconditionally. It used to go only when its checksum was referenced by
        exactly one row — so clearing a field whose file happened to be byte-identical to
        another record's (the same logo on two companies, the same PDF filed twice) left the
        attachment in place and the field still populated. Whether the BYTES survive is a
        different question, and `delete` already answers it correctly by counting the rows that
        remain.
        """
        if model is None or record is None or field is None:
            raise UserError("Model, record, and field must all be provided.")

        await get_model("Attachment").filter(model=model, record=record, field=field).delete()
