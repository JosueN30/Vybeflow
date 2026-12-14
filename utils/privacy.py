"""utils/privacy.py
==================
Ruthless Data Minimisation — VybeFlow privacy hardening layer.

Functions
---------
scrub_media_metadata(abs_path, kind)
    Strips ALL EXIF / XMP / GPS / camera / timestamp metadata from every
    uploaded file, in-place, before it is served to any client.

    • JPEG  — piexif.remove() zeros the EXIF block; Pillow re-saves a clean copy.
    • PNG   — Pillow re-saves dropping all ancillary chunks (tEXt, zTXt, iTXt).
    • WEBP/TIFF/BMP/GIF — Pillow open-copy-save removes embedded info.
    • Video — ffmpeg subprocess strips all metadata tracks and global tags.
              Degrades gracefully if ffmpeg is absent; upload is never blocked.

anonymize_stale_ips(db, hours=24, pepper=None)
    Finds all system_log rows older than `hours` whose ip_address column holds
    a raw IPv4 / IPv6 address and replaces it with  XXXX:<HMAC-SHA256[:12]>.
    The HMAC key is taken from PRIVACY_IP_PEPPER env var (auto-warned if unset).
    Already-anonymised rows (prefixed XXXX:) are skipped — safe to re-run.
    Returns the number of rows updated.

Both functions never raise — any internal failure is logged at WARNING level
so the upload / log pipeline is never blocked.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import logging
import os
import shutil
import subprocess
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

log = logging.getLogger("vybeflow.privacy")

# ─────────────────────────────────────────────────────────────────────────────
# IP Anonymization
# ─────────────────────────────────────────────────────────────────────────────

def _get_pepper() -> str:
    """Return PRIVACY_IP_PEPPER env var, or generate an ephemeral one with a warning."""
    pepper = os.environ.get("PRIVACY_IP_PEPPER", "").strip()
    if not pepper:
        import secrets
        pepper = secrets.token_hex(32)
        log.warning(
            "[privacy] PRIVACY_IP_PEPPER is not set — using an ephemeral pepper for "
            "this process only. Set PRIVACY_IP_PEPPER=<64-char-hex> in production so "
            "the same anonymisation key is used across restarts."
        )
    return pepper


def _looks_like_raw_ip(value: str | None) -> bool:
    """Return True if value appears to be a bare IPv4 or IPv6 address."""
    if not value:
        return False
    # Handle "X-Forwarded-For: ip1, ip2, ..." forwarding chains
    candidate = value.split(",")[0].strip()
    if candidate.startswith("XXXX:"):
        return False   # already anonymised
    # IPv4: digits and dots; IPv6: hex and colons
    return bool(
        len(candidate) <= 45
        and " " not in candidate
        and ("." in candidate or ":" in candidate)
    )


def anonymize_stale_ips(db, hours: int = 24, pepper: str | None = None) -> int:
    """
    Replace raw IP addresses in system_log rows older than `hours` with
    a keyed HMAC truncated hash.

    Parameters
    ----------
    db      : SQLAlchemy db object (from __init__ import db)
    hours   : Retention window in hours (default: 24)
    pepper  : HMAC key override — if None, reads PRIVACY_IP_PEPPER env var

    Returns
    -------
    int : number of rows updated
    """
    try:
        from models import SystemLog
    except ImportError:
        log.exception("[privacy] anonymize_stale_ips: could not import SystemLog")
        return 0

    pepper = pepper or _get_pepper()
    cutoff = datetime.now(UTC) - timedelta(hours=hours)
    updated = 0

    try:
        rows = (
            SystemLog.query
            .filter(SystemLog.created_at < cutoff)
            .filter(SystemLog.ip_address.isnot(None))
            .all()
        )
        for row in rows:
            if not _looks_like_raw_ip(row.ip_address):
                continue
            digest = hmac.new(
                pepper.encode("utf-8"),
                row.ip_address.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()[:12]
            row.ip_address = f"XXXX:{digest}"
            updated += 1

        if updated:
            db.session.commit()
        log.info("[privacy] anonymized %d IP record(s) older than %dh", updated, hours)
    except Exception as exc:
        log.warning("[privacy] anonymize_stale_ips encountered an error: %s", exc)
        with contextlib.suppress(Exception):
            db.session.rollback()

    return updated


# ─────────────────────────────────────────────────────────────────────────────
# Media Metadata Scrubbing
# ─────────────────────────────────────────────────────────────────────────────

def _scrub_jpeg(abs_path: str) -> None:
    """Strip EXIF from a JPEG using piexif first, then Pillow re-save."""
    try:
        import piexif
        piexif.remove(abs_path)   # fastest path — zero-out EXIF block in-place
    except Exception:  # noqa: S110
        pass  # piexif may fail on exotic JPEGs; fall through to Pillow

    try:
        from PIL import Image
        with Image.open(abs_path) as img:
            # convert() creates a new Image object (drops all metadata/EXIF)
            clean = img.convert("RGB")
            # JPEG quality 92 is visually lossless; subsampling=0 keeps chroma
            clean.save(abs_path, "JPEG", quality=92, subsampling=0)
    except Exception as exc:
        log.warning("[privacy] JPEG Pillow re-save failed for %s: %s", abs_path, exc)


def _scrub_png(abs_path: str) -> None:
    """Strip all metadata chunks from a PNG by re-saving via Pillow."""
    try:
        from PIL import Image
        with Image.open(abs_path) as img:
            # Copy to a new image to drop all ancillary chunks
            clean = img.copy()
        clean.save(abs_path, "PNG", optimize=False)
    except Exception as exc:
        log.warning("[privacy] PNG re-save failed for %s: %s", abs_path, exc)


def _scrub_generic_image(abs_path: str, fmt: str) -> None:
    """Fallback: Pillow open → copy → save for WEBP, TIFF, BMP, GIF, etc."""
    try:
        from PIL import Image
        with Image.open(abs_path) as img:
            clean = img.copy()
        clean.save(abs_path, fmt.upper())
    except Exception as exc:
        log.warning("[privacy] %s re-save failed for %s: %s", fmt, abs_path, exc)


def _scrub_video(abs_path: str) -> None:
    """
    Re-mux the video through ffmpeg without any metadata streams or global tags.

    Command breakdown:
        -map_metadata -1   →  discard all global metadata (GPS, camera, date, etc.)
        -map_chapters  -1  →  discard chapter markers
        -c copy            →  stream-copy: no re-encode (fast, lossless)
        -movflags +faststart → MP4 moov atom first (good for streaming)

    Degrades gracefully: if ffmpeg is not on PATH, a WARNING is logged and
    the function returns without modifying the file.
    """
    _ffmpeg_bin = shutil.which("ffmpeg")
    if not _ffmpeg_bin:
        log.warning(
            "[privacy] ffmpeg not found — video metadata NOT stripped for %s. "
            "Install ffmpeg to enable full video privacy scrubbing.",
            abs_path,
        )
        return

    suffix = Path(abs_path).suffix
    parent = Path(abs_path).parent
    tmp_fd, tmp_path = tempfile.mkstemp(suffix=suffix, dir=str(parent))
    os.close(tmp_fd)

    try:
        result = subprocess.run(  # noqa: S603  # absolute path from shutil.which; no shell=True
            [
                _ffmpeg_bin, "-y",
                "-i",         abs_path,
                "-map_metadata", "-1",
                "-map_chapters", "-1",
                "-c",         "copy",
                "-movflags",  "+faststart",
                tmp_path,
            ],
            capture_output=True,
            timeout=120,
        )
        if result.returncode == 0:
            os.replace(tmp_path, abs_path)   # atomic swap
            log.debug("[privacy] video metadata stripped: %s", abs_path)
        else:
            err_msg = (result.stderr or b"")[-200:].decode("utf-8", errors="replace")
            log.warning(
                "[privacy] ffmpeg exited %d for %s: %s",
                result.returncode, abs_path, err_msg,
            )
    except subprocess.TimeoutExpired:
        log.warning("[privacy] ffmpeg timed out processing %s", abs_path)
    except Exception as exc:
        log.warning("[privacy] ffmpeg unexpected error for %s: %s", abs_path, exc)
    finally:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass


# Extension→scrubber dispatch table
_IMAGE_SCRUBBERS: dict[str, callable] = {
    "jpg":  _scrub_jpeg,
    "jpeg": _scrub_jpeg,
    "png":  _scrub_png,
    "webp": lambda p: _scrub_generic_image(p, "WEBP"),
    "tiff": lambda p: _scrub_generic_image(p, "TIFF"),
    "tif":  lambda p: _scrub_generic_image(p, "TIFF"),
    "bmp":  lambda p: _scrub_generic_image(p, "BMP"),
    "gif":  lambda p: _scrub_generic_image(p, "GIF"),
}

_VIDEO_EXTENSIONS: frozenset[str] = frozenset({
    "mp4", "mov", "avi", "webm", "mkv", "m4v", "3gp", "flv",
})


def scrub_media_metadata(abs_path: str, kind: str) -> None:
    """
    Strip ALL GPS / camera / timestamp metadata from `abs_path` in-place.

    This is called immediately after the file is written to disk
    (inside save_uploaded_media) so no metadata ever reaches storage.

    Parameters
    ----------
    abs_path : Absolute filesystem path of the saved upload.
    kind     : "image" | "video" | "audio"
               Audio files are skipped — ID3 tags are not a privacy risk
               for server-stored files (the file isn't served with location).

    This function never raises. Any failure is logged at WARNING level.
    """
    if not abs_path or not os.path.isfile(abs_path):
        return

    ext = Path(abs_path).suffix.lstrip(".").lower()

    try:
        if kind == "image" or ext in _IMAGE_SCRUBBERS:
            scrubber = _IMAGE_SCRUBBERS.get(ext)
            if scrubber:
                scrubber(abs_path)
            else:
                # Unknown image extension — attempt generic Pillow scrub
                _scrub_generic_image(abs_path, ext.upper() or "JPEG")
            log.debug("[privacy] image metadata scrubbed: %s", abs_path)

        elif kind == "video" or ext in _VIDEO_EXTENSIONS:
            _scrub_video(abs_path)

        # audio: deliberately skipped

    except Exception as exc:
        # Never block the upload pipeline
        log.warning(
            "[privacy] scrub_media_metadata failed for %s (kind=%s): %s",
            abs_path, kind, exc,
        )
