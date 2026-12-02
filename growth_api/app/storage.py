"""Binary storage for uploads, generated media and render artefacts.

Growth OS had no file storage at all before this: no `UploadFile` handler, no object store, no
`boto3`. This module is the boundary, so the backend is a deployment decision rather than
something written into every caller.

Two backends:

- **local** (default) -- a directory tree under `MEDIA_ROOT`. Correct for one instance, and the
  thing to know about it is that `scripts/pg-backup.sh` dumps PostgreSQL and nothing else, so
  that directory is **not** backed up. A local-backend install that loses the instance loses
  every attachment and render.
- **s3** -- selected by `MEDIA_BACKEND=s3`. Requires `boto3`, which is deliberately *not* in
  `growth_api/requirements.txt`: the API image stays lean, and an install that does not use S3
  does not carry the SDK. `s3_available()` reports whether it can be used, and the error when it
  cannot names the missing piece.

The key rule, and the reason keys are built here rather than by callers: **a storage key is
derived, never supplied.** A caller passes an organisation, a kind and a filename; the key is
`org/<id>/<kind>/<yyyy>/<mm>/<uuid><ext>`. Nothing a requester sends reaches the path, so there
is no traversal to defend against -- `..`, an absolute path and a NUL byte all end up inside the
extension check and are rejected by it, instead of ending up inside a path join.
"""
from __future__ import annotations

import hashlib
import mimetypes
import os
import re
import shutil
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

MEDIA_BACKEND = os.getenv("MEDIA_BACKEND", "local").strip().lower()
MEDIA_ROOT = Path(os.getenv("MEDIA_ROOT", "/srv/vq/media"))
MEDIA_S3_BUCKET = os.getenv("MEDIA_S3_BUCKET", "").strip()
MEDIA_S3_PREFIX = os.getenv("MEDIA_S3_PREFIX", "media").strip().strip("/")
AWS_REGION = os.getenv("AWS_REGION", "ap-south-1").strip()

#: Largest single upload accepted, in bytes. Enforced while streaming, not from the
#: Content-Length header: a header is a claim by the sender, and a request can lie about it and
#: then send more. 512 MB by default -- enough for a 10-minute 1080p render, small enough that
#: one upload cannot fill a 20 GB instance disk.
MAX_UPLOAD_BYTES = int(os.getenv("MEDIA_MAX_UPLOAD_BYTES", str(512 * 1024 * 1024)))

#: Extension -> the MIME type we will store it as. An allow-list rather than a deny-list, and
#: keyed on extension *and* checked against the sniffed signature below, because either alone is
#: bypassable: an extension is attacker-chosen, and a signature check alone would happily store
#: `invoice.pdf.exe` as long as the first bytes looked like a PDF.
ALLOWED_TYPES: dict[str, str] = {
    # images
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".gif": "image/gif",
    # video
    ".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm",
    ".m4v": "video/x-m4v",
    # Matroska, added for OBS Studio recordings. OBS records to `.mkv` by default and does so
    # deliberately: an `.mp4` truncated by a crash or a power loss is unplayable, while an
    # `.mkv` is still readable up to the point it stopped. Requiring the operator to change the
    # container, or making the desktop agent remux before upload, would both trade that safety
    # for a file extension -- and remuxing needs FFmpeg on the workstation and rewrites the file
    # OBS told the operator it had saved. Matroska carries an unambiguous four-byte EBML
    # signature, so it is checkable to the same standard as every other entry here.
    ".mkv": "video/x-matroska",
    # audio
    ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".wav": "audio/wav",
    # documents and subtitles
    ".pdf": "application/pdf", ".txt": "text/plain", ".csv": "text/csv",
    ".md": "text/markdown", ".srt": "application/x-subrip", ".vtt": "text/vtt",
    ".json": "application/json",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".zip": "application/zip",
}

#: Leading bytes that must be present for the formats where a cheap signature check is
#: meaningful. Not a full format parser and not trying to be: the purpose is to stop a file
#: whose extension says `png` and whose content is a script, which is the realistic case. A
#: format absent from this map is accepted on its extension alone -- `.txt` has no signature,
#: and inventing one would reject valid files.
_MAGIC: dict[str, tuple[bytes, ...]] = {
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/gif": (b"GIF87a", b"GIF89a"),
    "application/pdf": (b"%PDF-",),
    "application/zip": (b"PK\x03\x04", b"PK\x05\x06"),
    "audio/mpeg": (b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"),
    # EBML, the container Matroska and WebM share. Checked at offset zero like the rest of this
    # map; `.webm` is deliberately left out of it, because WebM files were already accepted on
    # their extension alone and adding a signature requirement to an existing type would start
    # rejecting uploads that work today.
    "video/x-matroska": (b"\x1a\x45\xdf\xa3",),
}

#: Containers whose signature sits at a fixed offset rather than at byte zero. ISO base media
#: files (mp4, mov, m4a) carry a four-byte size and then `ftyp`.
_MAGIC_AT_4: dict[str, tuple[bytes, ...]] = {
    "video/mp4": (b"ftyp",), "video/quicktime": (b"ftyp",),
    "video/x-m4v": (b"ftyp",), "audio/mp4": (b"ftyp",),
}

#: How much of the stream the signature check needs. Read once, checked, then written along with
#: the rest, so a rejected upload never reaches storage.
_SNIFF_BYTES = 16

#: The OOXML formats and `.zip` share the PK signature, so they are checked as zip.
_ZIP_FAMILY = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}


class StorageError(RuntimeError):
    """Rejected upload or unavailable backend. The message is shown to the user, so it says what
    to do about it and never includes a path, a bucket name or a credential."""


@dataclass(frozen=True, slots=True)
class Stored:
    """What a completed write returns. `key` is what a database row records."""

    key: str
    filename: str
    mime: str
    bytes: int
    sha256: str


# ---------------- validation ----------------

def safe_filename(name: str) -> str:
    """The display name a file is recorded under. Never used to build a path.

    Strips directories the browser may have sent (IE sends a full Windows path), collapses
    anything outside a conservative character set, and bounds the length. The result is for
    rendering and for the `Content-Disposition` header on download, nothing else.
    """
    base = re.split(r"[\\/]", name or "")[-1]
    base = base.replace("\x00", "")
    cleaned = re.sub(r"[^A-Za-z0-9._ -]+", "_", base).strip(" .") or "file"
    return cleaned[:150]


def check_type(filename: str, head: bytes) -> str:
    """Resolve and validate the stored MIME type, or raise StorageError.

    Extension first, because that is what decides the allow-list, then the signature as the
    corroborating check. Both have to agree.
    """
    ext = Path(safe_filename(filename)).suffix.lower()
    mime = ALLOWED_TYPES.get(ext)
    if mime is None:
        raise StorageError(
            f"{ext or 'That file type'} is not an accepted upload. Accepted types: "
            + ", ".join(sorted(ALLOWED_TYPES)) + ".")

    expected = _MAGIC.get("application/zip" if mime in _ZIP_FAMILY else mime)
    if expected and not any(head.startswith(sig) for sig in expected):
        raise StorageError(
            f"The contents of this file do not match a {ext} file. It may be renamed or "
            f"corrupt; re-export it and try again.")
    at_four = _MAGIC_AT_4.get(mime)
    if at_four and not any(head[4:8].startswith(sig) for sig in at_four):
        raise StorageError(
            f"The contents of this file do not match a {ext} video. Re-export it as "
            f"H.264/AAC in an MP4 container and try again.")
    return mime


def build_key(org_id: int, kind: str, filename: str) -> str:
    """Derive the storage key. Nothing the requester sent reaches the path except the extension,
    which `check_type` has already constrained to the allow-list.

    The organisation is the first path segment so that a backend-level policy -- an S3 prefix
    grant, a per-tenant lifecycle rule -- can be written against it later without a data move.
    The date segments keep any one directory from growing without bound, which matters for the
    local backend where a directory listing is a real operation.
    """
    ext = Path(safe_filename(filename)).suffix.lower()
    if ext not in ALLOWED_TYPES:
        raise StorageError("Unsupported file extension.")
    now = datetime.now(timezone.utc)
    safe_kind = re.sub(r"[^a-z0-9_-]+", "", kind.lower()) or "misc"
    return (f"org/{int(org_id)}/{safe_kind}/{now:%Y}/{now:%m}/"
            f"{uuid.uuid4().hex}{ext}")


# ---------------- backends ----------------

def backend() -> str:
    return "s3" if MEDIA_BACKEND == "s3" else "local"


def s3_available() -> tuple[bool, str]:
    """Whether the S3 backend can be used, and why not when it cannot.

    Reported rather than raised so the integrations page can show the state without a failed
    upload being the way an operator finds out.
    """
    if backend() != "s3":
        return False, "MEDIA_BACKEND is not set to s3."
    if not MEDIA_S3_BUCKET:
        return False, "MEDIA_S3_BUCKET is empty."
    try:
        import boto3  # noqa: F401
    except ImportError:
        return False, ("boto3 is not installed in this image. It is in "
                       "growth_api/requirements-worker.txt, not the API requirements.")
    return True, "Configured."


def _s3_client():
    ok, why = s3_available()
    if not ok:
        raise StorageError("S3 storage is selected but not usable: " + why)
    import boto3

    return boto3.client("s3", region_name=AWS_REGION)


def _s3_key(key: str) -> str:
    return f"{MEDIA_S3_PREFIX}/{key}" if MEDIA_S3_PREFIX else key


def _local_path(key: str) -> Path:
    """Resolve a key to a path under MEDIA_ROOT, refusing anything that escapes it.

    `build_key` is the only producer of keys and cannot emit a traversal, so this is a
    second line rather than the first. It is here because a key also arrives from a database row,
    and a row written by an earlier version of this module is not something to trust blindly.
    """
    root = MEDIA_ROOT.resolve()
    candidate = (root / key).resolve()
    if not str(candidate).startswith(str(root) + os.sep) and candidate != root:
        raise StorageError("Refusing to resolve a storage key outside the media root.")
    return candidate


# ---------------- writing ----------------

def save_stream(fileobj, *, org_id: int, kind: str, filename: str,
                max_bytes: int = MAX_UPLOAD_BYTES) -> Stored:
    """Validate and store an uploaded stream. Returns the row data a caller records.

    The size limit is enforced **while reading**, and the partially written object is removed on
    breach. Trusting `Content-Length` would let a sender declare one megabyte and deliver a
    gigabyte, and checking afterwards means the gigabyte is already on the disk.

    The digest is computed over the same pass, so there is no second read of the object to
    checksum it.
    """
    name = safe_filename(filename)
    head = fileobj.read(_SNIFF_BYTES) or b""
    mime = check_type(name, head)
    key = build_key(org_id, kind, name)
    digest = hashlib.sha256()
    total = 0

    def chunks():
        nonlocal total
        buf = head
        while buf:
            total += len(buf)
            if total > max_bytes:
                raise StorageError(
                    f"This file is larger than the {max_bytes // (1024 * 1024)} MB limit.")
            digest.update(buf)
            yield buf
            buf = fileobj.read(1024 * 1024)

    if backend() == "s3":
        client = _s3_client()
        body = b"".join(chunks())  # buffered: a single-part put needs a seekable body
        client.put_object(Bucket=MEDIA_S3_BUCKET, Key=_s3_key(key), Body=body,
                          ContentType=mime, ServerSideEncryption="AES256")
    else:
        path = _local_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with path.open("wb") as out:
                for buf in chunks():
                    out.write(buf)
        except Exception:
            path.unlink(missing_ok=True)
            raise

    if total == 0:
        delete(key)
        raise StorageError("That file is empty.")
    return Stored(key=key, filename=name, mime=mime, bytes=total, sha256=digest.hexdigest())


def save_path(source: Path, *, org_id: int, kind: str, filename: str | None = None) -> Stored:
    """Store a file the application produced itself -- a render, a thumbnail, a voiceover.

    Separate from `save_stream` because the trust level differs and the checks should say so:
    this content was written by a pipeline stage on this host, so the signature check is about
    catching a truncated or failed render, not about an attacker.
    """
    source = Path(source)
    if not source.is_file():
        raise StorageError(f"Nothing to store at {source.name}.")
    with source.open("rb") as fh:
        return save_stream(fh, org_id=org_id, kind=kind, filename=filename or source.name)


# ---------------- reading ----------------

def open_stream(key: str):
    """A binary file-like object for a stored key. The caller closes it."""
    if backend() == "s3":
        client = _s3_client()
        return client.get_object(Bucket=MEDIA_S3_BUCKET, Key=_s3_key(key))["Body"]
    path = _local_path(key)
    if not path.is_file():
        raise StorageError("That file is no longer in storage.")
    return path.open("rb")


def fetch_to(key: str, destination: Path) -> Path:
    """Copy a stored object to a local path, for a stage that needs a real file (FFmpeg)."""
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with open_stream(key) as src, destination.open("wb") as dst:
        shutil.copyfileobj(src, dst, length=1024 * 1024)
    return destination


def delete(key: str) -> None:
    """Remove a stored object. Absent is success -- this is called from cleanup paths where the
    object may already be gone, and raising there would mask the original failure."""
    try:
        if backend() == "s3":
            _s3_client().delete_object(Bucket=MEDIA_S3_BUCKET, Key=_s3_key(key))
        else:
            _local_path(key).unlink(missing_ok=True)
    except StorageError:
        raise
    except Exception:
        pass


def exists(key: str) -> bool:
    try:
        if backend() == "s3":
            _s3_client().head_object(Bucket=MEDIA_S3_BUCKET, Key=_s3_key(key))
            return True
        return _local_path(key).is_file()
    except Exception:
        return False


def signed_url(key: str, expires_in: int = 3600) -> tuple[str | None, str]:
    """A short-lived, read-only URL an external service can fetch this object from.

    Returns `(url, reason)`. On the S3 backend the url is a presigned GET and the reason names
    the mechanism; on any other backend the url is None and the reason says why, so a caller can
    fall back rather than discover the gap as an exception.

    **Why this exists at all.** Nothing in this application served a storage object directly
    before: objects are private, carry no public ACL, and the only read path is an authenticated
    FastAPI route that streams them. That is still the rule for anything a *person* reads. But a
    clipping provider fetches its source over HTTP from the public internet, and the two ways to
    let it do so are to proxy several hundred megabytes through a 2 GB web host or to hand out a
    narrow, expiring grant on one object. This is the second.

    **It is a grant and not a capability.** The URL names one key, carries its own expiry inside
    the signature, is read-only, and cannot be widened into a listing or another object. That is
    a strictly smaller grant than the credential this process already holds, which is what makes
    it a safe thing to emit. It is still a bearer secret for its lifetime, so a caller must not
    log it, render it, or persist it -- `vizard.ClipRequest.redacted()` exists for that reason.

    `expires_in` is clamped to a day. A longer-lived grant is indistinguishable from publishing
    the object, and the callers that need one are wrong rather than unlucky.
    """
    if backend() != "s3":
        return None, ("Signed URLs need the S3 backend. MEDIA_BACKEND is "
                      f"{MEDIA_BACKEND!r}, so an expiring grant route is used instead.")
    ok, why = s3_available()
    if not ok:
        return None, why
    ttl = max(60, min(int(expires_in), 24 * 3600))
    try:
        url = _s3_client().generate_presigned_url(
            "get_object",
            Params={"Bucket": MEDIA_S3_BUCKET, "Key": _s3_key(key)},
            ExpiresIn=ttl,
        )
    except Exception as exc:  # noqa: BLE001 - reported, never raised past this boundary
        # The message names the failure type and no part of the configuration: this string
        # reaches an operator-facing page.
        return None, f"S3 refused to sign a URL for this object ({type(exc).__name__})."
    return url, f"S3 presigned GET, valid for {ttl} seconds."


def guess_extension(mime: str) -> str:
    """Extension for a MIME type, preferring our own table over the platform's.

    `mimetypes.guess_extension('image/jpeg')` returns `.jpe` on some platforms, which is valid
    and which no one wants on a file they download.
    """
    for ext, known in ALLOWED_TYPES.items():
        if known == mime:
            return ext
    return mimetypes.guess_extension(mime) or ".bin"
