"""Functional tests for video attachment thumbnail generation and serving."""

from __future__ import annotations

import shutil
import subprocess
from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from family_assistant.security.taint import TurnTaintState
from family_assistant.services.attachment_registry import AttachmentRegistry
from family_assistant.services.video_thumbnails import thumbnail_path_for
from family_assistant.storage.database import Database
from family_assistant.web.dependencies import (
    get_attachment_registry,
    get_current_user,
    get_db,
)
from family_assistant.web.routers.attachments_api import attachments_api_router

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncEngine


def _make_tiny_mp4(tmp_path: Path) -> bytes:
    """Generate a minimal valid MP4 file using ffmpeg."""
    ffmpeg_bin = shutil.which("ffmpeg")
    assert ffmpeg_bin is not None, "ffmpeg must be installed for video thumbnail tests"
    out_file = tmp_path / "sample.mp4"
    result = subprocess.run(
        [
            ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=320x240:d=0.5",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(out_file),
        ],
        capture_output=True,
        check=False,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    return out_file.read_bytes()


def _build_test_app(
    db_engine: AsyncEngine,
    registry: AttachmentRegistry,
    user_id: str,
) -> FastAPI:
    app = FastAPI()
    app.include_router(attachments_api_router, prefix="/api/attachments")
    app.dependency_overrides[get_db] = lambda: Database(engine=db_engine)
    app.dependency_overrides[get_attachment_registry] = lambda: registry
    app.dependency_overrides[get_current_user] = lambda: {"user_identifier": user_id}
    return app


@pytest.mark.asyncio
async def test_video_thumbnail_generated_cached_and_cleaned_up(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    """Video thumbnail endpoint returns a cached JPEG, enforces ownership, and cleans up on delete."""
    storage_dir = tmp_path / "attachments"
    registry = AttachmentRegistry(
        storage_path=str(storage_dir), db_engine=db_engine, config=None
    )
    mp4_bytes = _make_tiny_mp4(tmp_path)
    db = Database(engine=db_engine)
    record = await registry.store_and_register_tool_attachment(
        file_content=mp4_bytes,
        filename="elf.mp4",
        content_type="video/mp4",
        tool_name="generate_video",
        description="Generated video",
        conversation_id="conv-video",
        owner_user_id="alice",
        taint_state=TurnTaintState.empty(),
        db_context=db,
    )

    alice_app = _build_test_app(db_engine, registry, user_id="alice")
    async with AsyncClient(
        transport=ASGITransport(app=alice_app), base_url="http://test"
    ) as client:
        resp = await client.get(f"/api/attachments/{record.attachment_id}/thumbnail")
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "image/jpeg"
        assert resp.headers["cache-control"] == "private, no-store"
        assert resp.headers["x-content-type-options"] == "nosniff"
        # JPEG SOI marker
        assert resp.content.startswith(b"\xff\xd8")

        thumb_file = thumbnail_path_for(storage_dir, record.attachment_id)
        assert thumb_file.is_file()
        first_mtime = thumb_file.stat().st_mtime_ns

        # Second request hits cached thumbnail directly without regenerating.
        resp2 = await client.get(f"/api/attachments/{record.attachment_id}/thumbnail")
        assert resp2.status_code == 200
        assert resp2.content == resp.content
        assert thumb_file.stat().st_mtime_ns == first_mtime

    # Another user must not be able to read alice's thumbnail.
    bob_app = _build_test_app(db_engine, registry, user_id="bob")
    async with AsyncClient(
        transport=ASGITransport(app=bob_app), base_url="http://test"
    ) as client:
        resp_other = await client.get(
            f"/api/attachments/{record.attachment_id}/thumbnail"
        )
        assert resp_other.status_code == 404

    # Deleting the attachment also deletes the cached thumbnail.
    deleted = await registry.delete_attachment(
        db, record.attachment_id, acting_user_id="alice"
    )
    assert deleted is True
    assert not thumbnail_path_for(storage_dir, record.attachment_id).exists()


@pytest.mark.asyncio
async def test_thumbnail_rejected_for_non_video_and_invalid_id(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    """Non-video attachments return 404 and malformed IDs return 400."""
    storage_dir = tmp_path / "attachments"
    registry = AttachmentRegistry(
        storage_path=str(storage_dir), db_engine=db_engine, config=None
    )
    db = Database(engine=db_engine)
    pdf_record = await registry.register_user_attachment(
        db_context=db,
        content=b"%PDF-1.4\n%%EOF\n",
        filename="report.pdf",
        mime_type="application/pdf",
        conversation_id="conv-pdf",
        user_id="alice",
        description="Monthly report",
    )

    alice_app = _build_test_app(db_engine, registry, user_id="alice")
    async with AsyncClient(
        transport=ASGITransport(app=alice_app), base_url="http://test"
    ) as client:
        resp_pdf = await client.get(
            f"/api/attachments/{pdf_record.attachment_id}/thumbnail"
        )
        assert resp_pdf.status_code == 404

        resp_bad = await client.get("/api/attachments/not-a-uuid/thumbnail")
        assert resp_bad.status_code == 400
