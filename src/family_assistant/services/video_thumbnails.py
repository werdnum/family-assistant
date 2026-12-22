"""Lazy JPEG poster-frame extraction for video attachments."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import uuid
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

logger = logging.getLogger(__name__)

THUMBNAIL_DIR_NAME = ".thumbnails"
THUMBNAIL_MAX_WIDTH = 640
THUMBNAIL_TIMEOUT_SECONDS = 10.0


def thumbnail_path_for(storage_path: Path, attachment_id: str) -> Path:
    """Return the managed cache path for an attachment's JPEG thumbnail."""
    return storage_path / THUMBNAIL_DIR_NAME / f"{attachment_id}.jpg"


def delete_thumbnail_for(storage_path: Path, attachment_id: str) -> None:
    """Best-effort removal of a cached thumbnail when its attachment is deleted."""
    thumb_path = thumbnail_path_for(storage_path, attachment_id)
    try:
        thumb_path.unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        logger.warning(
            "Failed to delete cached thumbnail for attachment %s: %s",
            attachment_id,
            exc,
        )


def _has_nonempty_file(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


def _prepare_paths(source_path: Path, thumb_path: Path) -> tuple[str, Path]:
    thumb_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = thumb_path.parent / f"{thumb_path.stem}.{uuid.uuid4().hex}.tmp.jpg"
    return str(source_path.resolve()), tmp_path


def _finalize_thumbnail(tmp_path: Path, thumb_path: Path) -> bool:
    if not _has_nonempty_file(tmp_path):
        return False
    os.replace(tmp_path, thumb_path)
    return True


def _cleanup_tmp_file(tmp_path: Path) -> None:
    with contextlib.suppress(OSError):
        tmp_path.unlink()


async def _run_ffmpeg_thumbnail(
    ffmpeg_bin: str,
    resolved_source: str,
    tmp_path: Path,
) -> tuple[int | None, bytes]:
    """Run ffmpeg to extract one JPEG frame into ``tmp_path``."""
    process = await asyncio.create_subprocess_exec(
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        resolved_source,
        "-frames:v",
        "1",
        "-vf",
        f"scale='min({THUMBNAIL_MAX_WIDTH},iw)':-2",
        "-q:v",
        "4",
        "-f",
        "mjpeg",
        str(tmp_path),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await asyncio.wait_for(
            process.communicate(),
            timeout=THUMBNAIL_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        process.kill()
        await process.wait()
        raise
    return process.returncode, stderr


async def ensure_video_thumbnail(
    source_path: Path,
    storage_path: Path,
    attachment_id: str,
) -> Path | None:
    """Return a cached JPEG poster frame for ``source_path``, generating it on demand."""
    thumb_path = thumbnail_path_for(storage_path, attachment_id)
    if await asyncio.to_thread(_has_nonempty_file, thumb_path):
        return thumb_path

    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin is None:
        logger.warning("ffmpeg not found on PATH; video thumbnail unavailable")
        return None

    resolved_source, tmp_path = await asyncio.to_thread(
        _prepare_paths, source_path, thumb_path
    )

    try:
        returncode, stderr = await _run_ffmpeg_thumbnail(
            ffmpeg_bin, resolved_source, tmp_path
        )
        if returncode != 0 or not await asyncio.to_thread(
            _finalize_thumbnail, tmp_path, thumb_path
        ):
            err_text = stderr.decode("utf-8", errors="replace").strip()
            logger.warning(
                "ffmpeg failed to extract thumbnail for attachment %s (code=%s): %s",
                attachment_id,
                returncode,
                err_text,
            )
            return None
        return thumb_path
    except TimeoutError:
        logger.warning(
            "Timed out generating thumbnail for attachment %s after %.1fs",
            attachment_id,
            THUMBNAIL_TIMEOUT_SECONDS,
        )
        return None
    except OSError as exc:
        logger.warning(
            "Failed to generate thumbnail for attachment %s: %s",
            attachment_id,
            exc,
        )
        return None
    finally:
        await asyncio.to_thread(_cleanup_tmp_file, tmp_path)
