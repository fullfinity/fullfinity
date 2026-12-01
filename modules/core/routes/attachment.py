# SPDX-License-Identifier: Apache-2.0
from fastapi import HTTPException, UploadFile, File as FastAPIFile, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
import asyncio
import logging
import base64
import hmac
import time
from fullfinity.engine import filestore
from fullfinity.engine.base import *
from fullfinity.engine.models import elevate
from fullfinity.engine.middleware import _authenticate_user, _set_user_context
from fullfinity.engine.utils import IMAGE_SIZES, build_file_url, file_url_signature, _file_url_expiry, rendition_size

logger = logging.getLogger(__name__)


def generate_signature(attachment_id: int, expires: int) -> str:
    """Generate HMAC signature for attachment access.

    Delegates to the engine helper so there is exactly one signing scheme; this name is
    kept because other modules already import it.
    """
    return file_url_signature(attachment_id, expires)


def verify_signature(attachment_id: int, expires: int, signature: str) -> bool:
    """Verify HMAC signature for attachment access."""
    if time.time() > expires:
        return False
    expected = generate_signature(attachment_id, expires)
    return hmac.compare_digest(expected, signature)


async def record_files(model_name: str, record_id: int):
    """A record's loose attachments for the Form's Files panel.

    Module-level so the form-bundle endpoint can compose this list into its one payload
    without a second HTTP round trip — and without a second copy of the query.
    """
    # Only id/name/mimetype are read below; skip the Attachment's non-stored `url`
    # compute (get_param("base_url") per row) — nothing here uses the URL.
    attachments = (
        await get_model("Attachment")
        # `field__isnull` separates loose files from File-field attachments; `inline` separates
        # them from images already visible inside the record's own rich text, which the reader
        # is looking at rather than filing.
        .filter(model=model_name, record=record_id, field__isnull=True, inline=False)
        .skip_calculated_fields()
        .all()
    )

    return [
        {"id": attachment.id, "name": attachment.name, "mimetype": attachment.mimetype}
        for attachment in attachments
    ]


def _cache_headers(immutable: bool, public: bool = False) -> dict:
    """Browser (and shared-cache) policy for filestore responses.

    `immutable` is only ever set for a URL carrying the content hash (`v=`): those bytes
    cannot change for that URL by construction, so the browser may reuse them without
    revalidating.

    `public` tracks `Attachment.is_public` — an attachment the route already serves to
    anyone unauthenticated. Marking those `private` told every CDN and reverse proxy in
    front of us not to cache them, so a storefront's product images were fetched from
    origin by every visitor. `private` remains correct for everything access-controlled.

    Without `v=` the URL still addresses a MUTABLE attachment id, so it cannot claim
    immutability. A public image gets a day of reuse plus a week of background
    revalidation — enough that a second page view costs nothing, while a replaced photo
    still propagates on its own.
    """
    scope = "public" if public else "private"
    if immutable:
        return {"Cache-Control": f"{scope}, max-age=31536000, immutable"}
    if public:
        return {"Cache-Control": "public, max-age=86400, stale-while-revalidate=604800"}
    return {"Cache-Control": "private, max-age=60, must-revalidate"}


# Thumbnail sizes we are willing to derive, as the longest edge in pixels. A closed set,
# not an arbitrary integer: the size lands in a filename, and unbounded sizes would let a
# caller fill the filestore with one derived file per pixel width. The same list the URL
# builders snap to — one definition, so the two cannot drift.
_THUMB_SIZES = IMAGE_SIZES

# Image types a thumbnail must NOT be derived from, each for its own reason: SVG is vector
# and Pillow cannot open it (downscaling is meaningless anyway — it already scales), and
# resizing an animated GIF silently flattens it to the first frame. Both fall back to the
# original. Checked up front rather than left to the decode failure, so an SVG logo on
# every page does not log an exception per request and re-attempt forever.
_UNRESIZABLE_MIMETYPES = frozenset({"image/svg+xml", "image/gif"})

# One in-flight derivation per (checksum, size) per worker. Storing a rendition twice is
# already SAFE — the key is derived from the source bytes, so both writers produce identical
# content — and this makes it cheap. A cold cache plus a burst of visitors on the same shop
# page otherwise runs the identical decode-and-encode once per request.
_thumb_locks: "dict[str, asyncio.Lock]" = {}

# How long a redirect to object storage stays valid. Deliberately short: the URL grants access
# to those bytes to anyone holding it, and the browser re-asks this route — which re-checks
# permission — once it lapses.
_REDIRECT_TTL = 900


def _derive_thumbnail(source: bytes, size: int) -> bytes:
    """Decode, downscale and re-encode as WebP. Blocking — always called off the loop.

    Bytes in, bytes out: the storage backend decides where the result goes, and a function
    that wrote files itself could only ever serve one of them.
    """
    import io

    from PIL import Image

    with Image.open(io.BytesIO(source)) as img:
        img = img.convert("RGBA" if img.mode in ("RGBA", "LA", "P") else "RGB")
        # `thumbnail` only ever shrinks, so asking for a rendition larger than the source
        # returns the source's own dimensions rather than an upscaled blur.
        img.thumbnail((size, size), Image.LANCZOS)
        out = io.BytesIO()
        img.save(out, "WEBP", quality=82, method=4)
        return out.getvalue()


async def _thumbnail_key(attachment, size: int):
    """The storage key of a derived thumbnail, generating it on first request.

    Keyed by the source checksum, so a replaced image simply derives under a new name and
    the stale thumbnail is never served — no invalidation step to forget. Returns None for
    anything that isn't a resizable image, so the caller falls back to the original.

    The Pillow work runs in a worker thread. It used to run inline in this async route, so
    the first uncached shop page — ten products, ten decode-and-encode cycles — blocked the
    event loop for every other request that worker was serving.
    """
    if size not in _THUMB_SIZES or not attachment.checksum:
        return None
    mimetype = attachment.mimetype or ""
    if not mimetype.startswith("image/") or mimetype in _UNRESIZABLE_MIMETYPES:
        return None

    env = env_ctx.get()
    suffix = filestore.thumb_suffix(attachment.checksum, size)

    # A rendition is addressed by its source checksum and its size, so a key can never come to
    # name different bytes. That is what lets the lookup be answered from a memo — which matters
    # against object storage, where the alternative is a HEAD request for every image on every
    # page. Deletion purges the memo in the filestore itself, so the one way it could go stale
    # is handled where the deleting happens.
    store_id = await env.filestore_id()
    found = await filestore.find_derived(store_id, suffix)
    if found:
        return found

    key = filestore.thumb_key(store_id, attachment.checksum, size)
    lock = _thumb_locks.setdefault(key, asyncio.Lock())
    try:
        async with lock:
            # Whoever held the lock may have just derived it.
            found = await filestore.find_derived(store_id, suffix)
            if found:
                return found
            source = await filestore.read_bytes(store_id, attachment.checksum)
            if source is None:
                return None
            thumb = await asyncio.to_thread(_derive_thumbnail, source, size)
            await filestore.write_key(key, thumb)
            filestore.remember_key(key)
        return key
    except Exception:
        logger.exception("Thumbnail generation failed for attachment %s at %spx", attachment.id, size)
        return None
    finally:
        # Drop the entry once nobody is queued behind it, so the map cannot grow without
        # bound. Losing the race here costs a duplicate derivation, never correctness.
        if not lock.locked():
            _thumb_locks.pop(key, None)


async def _serve_key(key: str, *, media_type: str, filename: str, disposition: str, headers: dict,
                     public: bool = False):
    """Hand the client the bytes at `key` — by redirect where the backend can serve them
    itself, otherwise from this process.

    The redirect is the point of object storage: the image never travels through a worker.
    What it costs is that the STORE writes the response, so the filename, the inline/attachment
    choice and the caching policy have to be carried into the signed URL rather than set here —
    otherwise every one of them reverts to whatever the object happened to be stored with.
    """
    cache_control = headers.get("Cache-Control")
    url = await filestore.url_for_key(
        key,
        expires=_REDIRECT_TTL,
        filename=filename,
        mimetype=media_type,
        disposition=disposition,
        cache_control=cache_control,
    )
    if url:
        # Caching the redirect is what keeps this off the hot path: a signed URL is unique per
        # request (its signature covers the current timestamp), so without this every image
        # would come back here for a fresh one on every page load. Holding the 302 means the
        # browser reuses one signed URL — and therefore one cache entry for the bytes — for the
        # whole window. Never cached longer than the signature outlives, or it would replay a
        # redirect to a URL the store has stopped honouring.
        # A public attachment — a product photo, a blog cover — may have its redirect cached by
        # a shared cache too; it is the same picture for everyone. A private one must not, or one
        # user's signed URL would be handed to the next. Both are bounded by the signature's own
        # lifetime, so neither can outlive the URL it points at.
        visibility = "public" if public else "private"
        return RedirectResponse(
            url,
            status_code=302,
            headers={"Cache-Control": f"{visibility}, max-age={_REDIRECT_TTL}"},
        )

    path = await filestore.local_path_for_key(key)
    if not path:
        raise HTTPException(status_code=404, detail="File not found")
    # Let FileResponse build the Content-Disposition header itself: it quotes / RFC 5987-encodes
    # the filename. Hand-rolling `filename={name}` left it unquoted, so a name containing commas
    # or spaces (e.g. "Image Jun 24, 2026.png") is malformed — an intermediary splits it on the
    # commas into multiple Content-Disposition headers and the browser rejects the response
    # (ERR_RESPONSE_HEADERS_MULTIPLE_CONTENT_DISPOSITION).
    return FileResponse(
        path,
        media_type=media_type,
        filename=filename,
        content_disposition_type=disposition,
        headers=headers,
    )


def _is_active_content(mimetype: str) -> bool:
    """Whether a browser would RUN this type if it rendered it: a page, an SVG, XML that can
    carry XHTML, a script. The type is guessed from the uploader's own filename, and uploads
    come from anonymous people (survey answers, live-chat files, portal documents), so
    `evil.html` rendered inline from our origin runs with the session of whoever opens it."""
    kind = (mimetype or "").split(";")[0].strip().lower()
    return "html" in kind or "xml" in kind or "javascript" in kind or "ecmascript" in kind


# A rendered active document gets an opaque origin and no script: belt to the download's braces,
# for a browser that renders an `attachment` anyway. The middleware's own directives are kept,
# because a route's CSP replaces that default rather than adding to it.
_ACTIVE_CONTENT_CSP = "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; " \
    "frame-ancestors 'none'; base-uri 'none'; object-src 'none'"


async def serve_file(attachment, action: str, size: int = None, versioned: bool = False):
    """Serve the attachment, optionally a derived thumbnail.

    `versioned` means the request carried the content hash, which is what licenses
    long-lived caching — see _cache_headers.
    """
    is_public = bool(attachment.is_public)
    headers = _cache_headers(immutable=versioned, public=is_public)

    # A size between renditions is served by the next one up — a hand-built `?s=600` used to
    # get the full-resolution original. Above the largest it is the original, as asked.
    size = rendition_size(size)
    if size and action == "view":
        key = await _thumbnail_key(attachment, size)
        if key:
            # A thumbnail is a distinct artifact from the original: its own type, and no
            # download filename (it is never the file the user uploaded).
            return await _serve_key(
                key,
                media_type="image/webp",
                filename=None,
                disposition="inline",
                headers=headers,
                public=is_public,
            )

    env = env_ctx.get()
    store_id = await env.filestore_id()
    key = filestore.relative_path(store_id, attachment.checksum) if attachment.checksum else None
    # The row's stored value IS the key it was written under, so when it already agrees with the
    # content-addressed one there is nothing to look up — which matters against object storage,
    # where a existence check before every image is a network round trip the page waits on. Only a
    # row that disagrees (written before the fan-out, carrying an absolute path from an older
    # version, or copied verbatim from the database this one was cloned from) is worth probing.
    if key and attachment.filepath and attachment.filepath != key:
        # Memoised, because a CLONE disagrees on every row it inherited — its rows carry the
        # source's keys — so without this the probe is a round trip for every image on every
        # page, for the life of the clone. Safe to answer from a memo because keys are
        # content-addressed and a delete purges it.
        if not filestore.key_remembered(key):
            if await filestore.key_exists(key):
                filestore.remember_key(key)
            else:
                key = await _legacy_key(attachment)
    if not key:
        raise HTTPException(status_code=404, detail="File not found")

    # Scriptable content is never rendered inline, whatever the link asked for — a viewer
    # opening it would run it on this origin. An `<img src>` ignores the disposition, so an SVG
    # logo still draws where it is embedded.
    active = _is_active_content(attachment.mimetype)
    if active:
        headers = {**headers, "Content-Security-Policy": _ACTIVE_CONTENT_CSP}
    return await _serve_key(
        key,
        media_type=attachment.mimetype,
        filename=attachment.name,
        disposition="attachment" if action == "download" or active else "inline",
        headers=headers,
        public=is_public,
    )


async def _legacy_key(attachment):
    """The pre-fan-out key for this attachment, if that is where its bytes still are."""
    env = env_ctx.get()
    if attachment.checksum:
        flat = filestore.legacy_flat_key(await env.filestore_id(), attachment.checksum)
        if await filestore.key_exists(flat):
            return flat
    return None


async def process_file(file_content, filename, model, record, field, inline=False):
    inserted_id = await get_model("Attachment").create_from_file(
        file_content=file_content,
        filename=filename,
        model=model,
        record=record,
        field=None,
        inline=inline,
    )
    if inserted_id:
        attachment = await get_model("Attachment").filter(id=inserted_id).first()
        return attachment
    else:
        return None


def _field_readable(model_cls, field_name) -> bool:
    """Whether the current user may read the File field an attachment fills. Reading the
    parent record is not enough: a field gated by `groups` (an employee's ID scan, a
    contract's signed copy) is withheld from every response by `serialize()`, and serving its
    bytes here to anyone who could open the record — attachment ids are sequential — undid
    that. The same per-field answer a client's filter gets (`engine.query_access`)."""
    if not field_name:
        return True  # an attachment on the record itself, not in one of its fields
    from fullfinity.engine.query_access import path_denial

    return path_denial(model_cls, field_name) is None


async def _parentless_reachable(attachment) -> bool:
    """May the caller reach a file that hangs off no record?

    The signed URL minted for it is a bearer grant to the bytes, and the Attachment rule lets
    every internal user READ the row of a parentless file (it is how a message's files show in
    a thread). So the grant is decided here: the person who uploaded it, or anyone who can read
    a message or an email template carrying it — each read under the caller's own rules, so a
    private channel or another company's thread stays theirs.
    """
    env = env_ctx.get()
    if attachment.created_by_id and attachment.created_by_id == env.user_id:
        return True
    if await get_model("Message").filter(attachments__id=attachment.id).exists():
        return True
    return await get_model("EmailTemplate").filter(attachments__id=attachment.id).exists()


class AttachmentController(Controller):
    _name = "attachment"

    @route("/filestore/{action}/{attachment_id}", methods=["GET"], auth="none")
    async def get_attachment_file(
        self,
        request: Request,
        action: str,
        attachment_id: int,
        expires: int = None,
        sig: str = None,
        v: str = None,
        s: int = None,
    ):
        """Serve attachment bytes.

        `v` is the content hash the URL was minted against and `s` an optional thumbnail
        size. Neither is part of the signature: the signature authorises access to the
        attachment, while `v`/`s` only select *which rendition* of it to return — so an
        altered `v` can never widen access, it just misses the cache.
        """
        if action not in ["download", "view"]:
            raise HTTPException(status_code=400, detail="Invalid action specified")

        # Fetch attachment with elevated privileges (bypass record rules)
        with elevate():
            attachment = await get_model("Attachment").filter(id=attachment_id).first()

        if attachment is None:
            raise HTTPException(status_code=404, detail="Attachment not found")

        # Long-lived caching is granted only when the URL's content hash matches what the
        # attachment currently holds. A stale or forged `v` still serves the right bytes,
        # it just forfeits the immutable window rather than pinning the wrong content.
        versioned = bool(v and attachment.checksum and attachment.checksum.startswith(v))

        # 1. Public attachment - serve immediately
        if attachment.is_public:
            return await serve_file(attachment, action, size=s, versioned=versioned)

        # 2. Valid signed URL - serve
        if expires and sig and verify_signature(attachment_id, expires, sig):
            return await serve_file(attachment, action, size=s, versioned=versioned)

        # 3. Try to authenticate user (optional - don't require it)
        user, user_id, token = await _authenticate_user(request, required=False)
        if user:
            _set_user_context(user, user_id, token, request)

        # 4. Has parent record - check if user can access parent
        if attachment.model and attachment.record:
            if user:
                env = env_ctx.get()
                try:
                    ModelCls = get_model(attachment.model)
                    parent = await ModelCls.filter(id=attachment.record).first()
                    if parent and _field_readable(ModelCls, attachment.field):
                        return await serve_file(attachment, action, size=s, versioned=versioned)
                except Exception:
                    pass  # Model not found or other error

        # 5. Deny access
        raise HTTPException(status_code=401, detail="Access denied")

    @route("/api/files/{attachment_id}/url", methods=["GET"], auth="internal")
    async def get_attachment_url(self, request: Request, attachment_id: int, ttl: int = 3600):
        """Generate a signed URL for accessing an attachment.

        Args:
            attachment_id: The attachment ID
            ttl: Time to live in seconds (default 1 hour, max 24 hours)
        """
        ttl = min(ttl, 86400)  # Cap at 24 hours

        # Check if user can access this attachment
        attachment = await get_model("Attachment").filter(id=attachment_id).first()

        if not attachment:
            raise HTTPException(status_code=404, detail="Attachment not found")

        # If has parent record, user must be able to access it (already filtered by record rules)
        if attachment.model and attachment.record:
            env = env_ctx.get()
            try:
                ModelCls = get_model(attachment.model)
                parent = await ModelCls.filter(id=attachment.record).first()
                if not parent or not _field_readable(ModelCls, attachment.field):
                    raise HTTPException(status_code=401, detail="Access denied")
            except Exception:
                raise HTTPException(status_code=401, detail="Access denied")
        elif not attachment.is_public and not await _parentless_reachable(attachment):
            raise HTTPException(status_code=401, detail="Access denied")

        # Generate signed URL (content-addressed, so it stays cacheable across loads)
        return {
            "url": build_file_url(attachment_id, checksum=attachment.checksum, ttl=ttl),
            "expires": _file_url_expiry(ttl),
        }

    @route("/api/files/{model_name}/{record_id}", methods=["GET"], auth="internal")
    async def get_files(self, request: Request, model_name: str, record_id: int):
        return await record_files(model_name, record_id)

    @route("/api/files/{attachment_id}", methods=["DELETE"], auth="internal")
    async def delete_file(self, request: Request, attachment_id: int):
        attachment = await get_model("Attachment").filter(id=attachment_id).first()
        if not attachment:
            raise HTTPException(status_code=404, detail="File not found")

        await attachment.delete()
        return {"message": "File deleted successfully"}

    @route("/api/files/{model_name}/{record_id}", methods=["POST"], auth="internal")
    async def post_files(
        self,
        request: Request,
        model_name: str,
        record_id: int,
        file: UploadFile = FastAPIFile(...),
        # Set by the rich-text editor for an image it is putting INTO the content. Defaults
        # false, so every existing caller keeps filing a document exactly as before.
        inline: bool = False,
    ):
        # Read file content
        file_content = await file.read()
        base64_encoded_content = base64.b64encode(file_content).decode("utf-8")
        # Use the class method to handle file processing and storage
        attachment = await process_file(
            base64_encoded_content, file.filename, model_name, record_id, None, inline=inline
        )
        if attachment is not None:
            return JSONResponse(
                status_code=200,
                content={
                    "message": "File uploaded successfully",
                    "id": attachment.id,
                    "name": attachment.name,
                    "mimetype": attachment.mimetype,
                },
            )

        await file.close()
