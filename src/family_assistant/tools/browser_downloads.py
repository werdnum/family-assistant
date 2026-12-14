"""Browser download metadata, local Playwright capture store, and formatting helpers."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import mimetypes
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict
from urllib.parse import urlsplit
from uuid import uuid4

import filetype

if TYPE_CHECKING:
    from rebrowser_playwright.async_api import Download

logger = logging.getLogger(__name__)

DownloadState = Literal["in_progress", "completed", "failed"]

DEFAULT_DOWNLOAD_WAIT_SECONDS = 15.0
MAX_DOWNLOAD_WAIT_SECONDS = 30.0
LOCAL_DOWNLOAD_MAX_BYTES = 50 * 1024 * 1024
LOCAL_DOWNLOAD_MAX_COUNT = 50
_COPY_CHUNK_BYTES = 64 * 1024
_MAX_FILENAME_LENGTH = 200
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

_EXTRA_MIME_TYPES: dict[str, str] = {
    ".csv": "text/csv",
    ".tsv": "text/tab-separated-values",
    ".ofx": "application/x-ofx",
    ".qfx": "application/x-ofx",
    ".qif": "application/x-qif",
    ".qbo": "application/x-qbo",
    ".mt940": "text/plain",
    ".sta": "text/plain",
    ".json": "application/json",
    ".ndjson": "application/x-ndjson",
    ".xml": "application/xml",
    ".pdf": "application/pdf",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xls": "application/vnd.ms-excel",
    ".ods": "application/vnd.oasis.opendocument.spreadsheet",
    ".zip": "application/zip",
    ".gz": "application/gzip",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".txt": "text/plain",
    ".md": "text/markdown",
}


class BrowserDownloadInfo(TypedDict):
    """Metadata for a file downloaded during a browser session."""

    download_id: str
    suggested_filename: str
    state: DownloadState
    url_redacted: NotRequired[str | None]
    size_bytes: NotRequired[int | None]
    mime_type: NotRequired[str | None]
    sha256: NotRequired[str | None]
    created_at: NotRequired[str]
    completed_at: NotRequired[str | None]
    error: NotRequired[str | None]


def sanitize_download_filename(raw: str | None) -> str:
    """Normalize a page-supplied suggested filename into a safe single-segment basename."""
    if not raw or not isinstance(raw, str):
        return "download"
    cleaned = raw.replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = _CONTROL_CHARS_RE.sub("", cleaned).strip().strip(".")
    if not cleaned or cleaned in {".", ".."}:
        return "download"
    if len(cleaned) > _MAX_FILENAME_LENGTH:
        suffix = PurePosixPath(cleaned).suffix
        if suffix and len(suffix) <= 20:
            cleaned = f"{cleaned[: _MAX_FILENAME_LENGTH - len(suffix)]}{suffix}"
        else:
            cleaned = cleaned[:_MAX_FILENAME_LENGTH]
    return cleaned


def redact_download_url(url: str | None) -> str | None:
    """Strip query strings, fragments, and inline payloads from a download URL."""
    if not url or not isinstance(url, str):
        return None
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme in {"http", "https"}:
        return f"{scheme}://{parts.netloc}{parts.path}"
    if scheme == "blob":
        inner = urlsplit(url[5:])
        if inner.scheme.lower() in {"http", "https"} and inner.netloc:
            return f"blob:{inner.scheme.lower()}://{inner.netloc}"
        return "blob:"
    if scheme == "data":
        return "data:"
    return f"{scheme}:" if scheme else None


def resolve_download_mime_and_filename(
    suggested_filename: str | None,
    server_mime: str | None,
    content: bytes,
) -> tuple[str, str]:
    """Determine a safe filename and authoritative MIME type for a downloaded file.

    Binary magic-byte detection overrides misleading text extensions (e.g. a PDF
    named ``statement.txt``), while preserving financial/text extensions such as
    ``.csv``, ``.ofx``, ``.qfx``, ``.qif``, and ``.qbo``.
    """
    filename = sanitize_download_filename(suggested_filename)
    ext = PurePosixPath(filename).suffix.lower()

    # Check unambiguous binary signatures first.
    detected = filetype.guess(content[:4096])
    detected_mime = detected.mime if detected is not None else None
    if detected_mime and detected_mime != "application/zip":
        content_type = detected_mime
        if mimetypes.guess_type(filename)[0] != content_type:
            guessed_ext = mimetypes.guess_extension(content_type)
            if guessed_ext:
                stem = PurePosixPath(filename).stem or filename
                filename = f"{stem}{guessed_ext}"
        return filename, content_type

    # ZIP-based Office documents (.xlsx/.ods) share the PK\x03\x04 signature; keep their extension.
    if ext in _EXTRA_MIME_TYPES:
        return filename, _EXTRA_MIME_TYPES[ext]

    if detected_mime == "application/zip":
        return filename, "application/zip"

    if server_mime:
        normalized = server_mime.split(";", 1)[0].strip().lower()
        if normalized and normalized != "application/octet-stream":
            return filename, normalized

    guessed, _ = mimetypes.guess_type(filename)
    if guessed:
        return filename, guessed
    return filename, "application/octet-stream"


def coerce_download_info(raw: object) -> BrowserDownloadInfo | None:
    """Parse a JSON dict from browser-server into a ``BrowserDownloadInfo``."""
    if not isinstance(raw, dict):
        return None
    download_id = raw.get("download_id")
    suggested_filename = raw.get("suggested_filename")
    state = raw.get("state")
    if (
        not isinstance(download_id, str)
        or not isinstance(suggested_filename, str)
        or state not in {"in_progress", "completed", "failed"}
    ):
        return None
    info: BrowserDownloadInfo = {
        "download_id": download_id,
        "suggested_filename": sanitize_download_filename(suggested_filename),
        "state": state,
    }
    url_redacted = raw.get("url_redacted")
    if isinstance(url_redacted, str) or url_redacted is None:
        info["url_redacted"] = url_redacted
    size_bytes = raw.get("size_bytes")
    if isinstance(size_bytes, int) and not isinstance(size_bytes, bool):
        info["size_bytes"] = size_bytes
    mime_type = raw.get("mime_type")
    if isinstance(mime_type, str):
        info["mime_type"] = mime_type
    sha256 = raw.get("sha256")
    if isinstance(sha256, str):
        info["sha256"] = sha256
    created_at = raw.get("created_at")
    if isinstance(created_at, str):
        info["created_at"] = created_at
    completed_at = raw.get("completed_at")
    if isinstance(completed_at, str) or completed_at is None:
        info["completed_at"] = completed_at
    error = raw.get("error")
    if isinstance(error, str):
        info["error"] = error
    return info


def coerce_download_list(raw: object) -> list[BrowserDownloadInfo]:
    """Parse a JSON list of downloads from browser-server."""
    if not isinstance(raw, list):
        return []
    out: list[BrowserDownloadInfo] = []
    for item in raw:
        parsed = coerce_download_info(item)
        if parsed is not None:
            out.append(parsed)
    return out


def format_downloads_snapshot_block(downloads: list[BrowserDownloadInfo]) -> str:
    """Format session downloads as a concise block appended to browser snapshots."""
    if not downloads:
        return ""
    lines = [
        "[Browser downloads — call browser_get_download(download_id=...) to save a file as an attachment]"
    ]
    for item in downloads:
        parts = [
            f"id={item['download_id']}",
            f"file={item['suggested_filename']}",
            f"state={item['state']}",
        ]
        size_bytes = item.get("size_bytes")
        if isinstance(size_bytes, int):
            parts.append(f"size={size_bytes}B")
        mime_type = item.get("mime_type")
        if mime_type:
            parts.append(f"type={mime_type}")
        error = item.get("error")
        if error:
            parts.append(f"error={error}")
        lines.append("- " + " ".join(parts))
    return "\n".join(lines)


def _copy_stream(
    src_path: str, dest_path: str, *, max_bytes: int
) -> tuple[int, str, bytes]:
    size = 0
    head = bytearray()
    digest = hashlib.sha256()
    with open(src_path, "rb") as src, open(dest_path, "wb") as dst:
        while True:
            chunk = src.read(_COPY_CHUNK_BYTES)
            if not chunk:
                break
            size += len(chunk)
            if size > max_bytes:
                raise ValueError(f"download exceeds max file size ({max_bytes} bytes)")
            if len(head) < 4096:
                head.extend(chunk[: 4096 - len(head)])
            digest.update(chunk)
            dst.write(chunk)
    return size, digest.hexdigest(), bytes(head)


def _copy_bounded(
    src_path: str, dest_path: str, *, max_bytes: int
) -> tuple[int, str, bytes]:
    try:
        return _copy_stream(src_path, dest_path, max_bytes=max_bytes)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(dest_path)
        raise


@dataclass
class _LocalDownloadEntry:
    info: BrowserDownloadInfo
    path: str | None = None
    done_event: asyncio.Event = field(default_factory=asyncio.Event)


def _clone_download_info(info: BrowserDownloadInfo) -> BrowserDownloadInfo:
    cloned: BrowserDownloadInfo = {
        "download_id": info["download_id"],
        "suggested_filename": info["suggested_filename"],
        "state": info["state"],
    }
    if "url_redacted" in info:
        cloned["url_redacted"] = info["url_redacted"]
    if "size_bytes" in info:
        cloned["size_bytes"] = info["size_bytes"]
    if "mime_type" in info:
        cloned["mime_type"] = info["mime_type"]
    if "sha256" in info:
        cloned["sha256"] = info["sha256"]
    if "created_at" in info:
        cloned["created_at"] = info["created_at"]
    if "completed_at" in info:
        cloned["completed_at"] = info["completed_at"]
    if "error" in info:
        cloned["error"] = info["error"]
    return cloned


class LocalDownloadStore:
    """Captures and stores Playwright downloads for a local ``BrowserSession``."""

    def __init__(self) -> None:
        self._dir: str | None = None
        self._entries: dict[str, _LocalDownloadEntry] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._new_event = asyncio.Event()
        self._closed = False

    def _ensure_dir(self) -> str:
        if self._dir is None:
            self._dir = tempfile.mkdtemp(prefix="fa_browser_downloads_")
        return self._dir

    def list_downloads(self) -> list[BrowserDownloadInfo]:
        return [_clone_download_info(entry.info) for entry in self._entries.values()]

    def get_download(self, download_id: str) -> BrowserDownloadInfo | None:
        entry = self._entries.get(download_id)
        if entry is None:
            return None
        return _clone_download_info(entry.info)

    async def wait_for_new_download(
        self, before_count: int, *, wait_seconds: float = 1.0
    ) -> bool:
        if len(self._entries) > before_count:
            return True
        deadline = asyncio.get_running_loop().time() + wait_seconds
        while len(self._entries) <= before_count:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return False
            self._new_event.clear()
            if len(self._entries) > before_count:
                return True
            try:
                await asyncio.wait_for(self._new_event.wait(), timeout=remaining)
            except TimeoutError:
                return len(self._entries) > before_count
        return True

    async def get_content(
        self, download_id: str, *, wait_seconds: float = DEFAULT_DOWNLOAD_WAIT_SECONDS
    ) -> tuple[BrowserDownloadInfo, bytes]:
        entry = self._entries.get(download_id)
        if entry is None:
            raise KeyError(f"Unknown download_id: {download_id}")
        if entry.info["state"] == "in_progress" and wait_seconds > 0:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(entry.done_event.wait(), timeout=wait_seconds)
        entry = self._entries.get(download_id)
        if entry is None:
            raise KeyError(f"Unknown download_id: {download_id}")
        if entry.info["state"] == "in_progress":
            raise RuntimeError(
                "Download is still in progress; retry with a longer wait_seconds."
            )
        if entry.info["state"] == "failed":
            raise RuntimeError(
                f"Download failed: {entry.info.get('error') or 'unknown error'}"
            )
        if not entry.path:
            raise FileNotFoundError(
                f"Downloaded file for {download_id} is no longer available"
            )
        content = await asyncio.to_thread(self._read_file, entry.path)
        return _clone_download_info(entry.info), content

    @staticmethod
    def _read_file(path: str) -> bytes:
        with open(path, "rb") as handle:
            return handle.read()

    def start_download(self, download: Download) -> None:
        if self._closed or len(self._entries) >= LOCAL_DOWNLOAD_MAX_COUNT:
            cancel_task = asyncio.create_task(self._cancel_quietly(download))
            self._tasks.add(cancel_task)
            cancel_task.add_done_callback(self._tasks.discard)
            return
        download_id = f"dl_{uuid4().hex}"
        safe_name = sanitize_download_filename(download.suggested_filename)
        info: BrowserDownloadInfo = {
            "download_id": download_id,
            "suggested_filename": safe_name,
            "url_redacted": redact_download_url(download.url),
            "state": "in_progress",
            "created_at": datetime.now(UTC).isoformat(),
        }
        entry = _LocalDownloadEntry(info=info)
        self._entries[download_id] = entry
        self._new_event.set()
        task = asyncio.create_task(
            self._finalize_download(download_id, entry, download)
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @staticmethod
    async def _cancel_quietly(download: Download) -> None:
        with contextlib.suppress(Exception):
            await download.cancel()

    async def _finalize_download(
        self, download_id: str, entry: _LocalDownloadEntry, download: Download
    ) -> None:
        dest_holder: list[str] = []
        try:
            await self._finalize_download_body(
                download_id, entry, download, dest_holder
            )
        except asyncio.CancelledError:
            self._unlink_quietly(dest_holder)
            entry.done_event.set()
            raise
        except Exception as exc:
            self._unlink_quietly(dest_holder)
            if self._entries.get(download_id) is entry and not self._closed:
                self._mark_failed(entry, str(exc)[:500])

    @staticmethod
    def _unlink_quietly(dest_holder: list[str]) -> None:
        for path in dest_holder:
            with contextlib.suppress(OSError):
                os.unlink(path)

    @staticmethod
    def _mark_failed(entry: _LocalDownloadEntry, error: str) -> None:
        entry.info["state"] = "failed"
        entry.info["error"] = error
        entry.info["completed_at"] = datetime.now(UTC).isoformat()
        entry.done_event.set()

    async def _finalize_download_body(
        self,
        download_id: str,
        entry: _LocalDownloadEntry,
        download: Download,
        dest_holder: list[str],
    ) -> None:
        failure = await download.failure()
        if self._entries.get(download_id) is not entry or self._closed:
            return
        if failure:
            self._mark_failed(entry, str(failure)[:500])
            return
        src_path = await download.path()
        if self._entries.get(download_id) is not entry or self._closed:
            return
        if not src_path:
            self._mark_failed(entry, "download file path unavailable")
            return
        dest = os.path.join(self._ensure_dir(), download_id)
        dest_holder.append(dest)
        try:
            size_bytes, sha256_hex, head = await asyncio.to_thread(
                _copy_bounded,
                str(src_path),
                dest,
                max_bytes=LOCAL_DOWNLOAD_MAX_BYTES,
            )
        except ValueError as exc:
            self._mark_failed(entry, str(exc))
            return
        finally:
            with contextlib.suppress(Exception):
                await download.delete()

        if self._entries.get(download_id) is not entry or self._closed:
            self._unlink_quietly(dest_holder)
            return
        _, mime_type = await asyncio.to_thread(
            resolve_download_mime_and_filename,
            entry.info["suggested_filename"],
            None,
            head,
        )
        entry.path = dest
        entry.info["state"] = "completed"
        entry.info["size_bytes"] = size_bytes
        entry.info["mime_type"] = mime_type
        entry.info["sha256"] = sha256_hex
        entry.info["completed_at"] = datetime.now(UTC).isoformat()
        entry.done_event.set()

    async def cleanup(self) -> None:
        self._closed = True
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for entry in self._entries.values():
            entry.done_event.set()
        self._entries.clear()
        if self._dir is not None:
            target = self._dir
            self._dir = None
            await asyncio.to_thread(shutil.rmtree, target, True)
