"""Unit tests for browser download helpers, DOM tools, and visual notifications."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast
from zoneinfo import ZoneInfo

import pytest

from family_assistant.security.taint import InMemoryTurnTaintTracker
from family_assistant.services.attachment_registry import AttachmentRegistry
from family_assistant.storage.database import Database
from family_assistant.tools.browser_backend import (
    BrowserBackendError,
    LocalPlaywrightBackend,
)
from family_assistant.tools.browser_dom import (
    browser_get_download_tool,
    browser_list_downloads_tool,
    browser_snapshot_tool,
)
from family_assistant.tools.browser_downloads import (
    BrowserDownloadInfo,
    format_downloads_snapshot_block,
    redact_download_url,
    resolve_download_mime_and_filename,
    sanitize_download_filename,
)
from family_assistant.tools.browser_session import (
    BrowserSession,
    close_browser_session,
)
from family_assistant.tools.computer_use import computer_use_click
from family_assistant.tools.types import ToolExecutionContext

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncEngine


def test_sanitize_and_redact_download_helpers() -> None:
    assert sanitize_download_filename("../../etc/passwd") == "passwd"
    assert sanitize_download_filename(r"C:\Temp\bank-nov.csv") == "bank-nov.csv"
    assert sanitize_download_filename("...") == "download"
    assert sanitize_download_filename("") == "download"

    assert (
        redact_download_url("https://bank.example/export.csv?token=abc#frag")
        == "https://bank.example/export.csv"
    )
    assert (
        redact_download_url("blob:https://bank.example/1234-5678")
        == "blob:https://bank.example"
    )
    assert redact_download_url("data:text/csv;base64,Zm9v") == "data:"


def test_resolve_download_mime_and_filename() -> None:
    assert resolve_download_mime_and_filename(
        "transactions.csv", "text/csv", b"Date,Amount\n2026-11-01,-10.00\n"
    ) == ("transactions.csv", "text/csv")
    assert resolve_download_mime_and_filename(
        "statement.ofx", None, b"OFXHEADER:100\n"
    ) == ("statement.ofx", "application/x-ofx")
    assert resolve_download_mime_and_filename("ledger.qif", None, b"!Type:Bank\n") == (
        "ledger.qif",
        "application/x-qif",
    )
    # Real PDF signature overrides misleading .txt filename
    assert resolve_download_mime_and_filename(
        "statement.txt", "text/plain", b"%PDF-1.7\n1 0 obj\n"
    ) == ("statement.pdf", "application/pdf")
    # XLSX (ZIP-based Office format) keeps .xlsx extension and MIME
    assert resolve_download_mime_and_filename(
        "report.xlsx", None, b"PK\x03\x04dummy-xlsx"
    ) == (
        "report.xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


def test_format_downloads_snapshot_block() -> None:
    block = format_downloads_snapshot_block([
        {
            "download_id": "dl_" + "a" * 32,
            "suggested_filename": "nov.csv",
            "state": "completed",
            "size_bytes": 128,
            "mime_type": "text/csv",
        }
    ])
    assert "[Browser downloads" in block
    assert "nov.csv" in block
    assert "size=128B" in block
    assert "type=text/csv" in block


class _StubBackend:
    """Minimal BrowserBackend stub exercising download tools and notifications."""

    def __init__(self) -> None:
        self.current_url = "https://bank.example/accounts"
        self.backend_kind = "remote"
        self.screen_width = 1280
        self.screen_height = 720
        self.last_screenshot = None
        self.last_screenshot_invalidation_reason = None
        self.downloads: list[BrowserDownloadInfo] = []
        self.contents: dict[str, bytes] = {}
        self.recent: list[BrowserDownloadInfo] = []
        self.get_calls: list[tuple[str, float]] = []

    def invalidate_screenshot(self, reason: str = "page changed") -> None:
        self.last_screenshot_invalidation_reason = reason

    async def raw_snapshot(self, next_ref: int) -> dict[str, object]:
        result: dict[str, object] = {
            "url": self.current_url,
            "title": "Bank Accounts",
            "forms": 0,
            "elements": 1,
            "next_ref": next_ref + 1,
            "roots": [{"ref": f"e{next_ref}", "role": "button", "name": "Export CSV"}],
        }
        if self.downloads:
            result["downloads"] = list(self.downloads)
        return result

    async def mouse_click(
        self, x: float, y: float, *, button: str = "left", click_count: int = 1
    ) -> None:
        return None

    async def screenshot_png(self) -> bytes:
        return b"\x89PNG\r\n\x1a\n" + b"\x00" * 16

    async def list_downloads(self) -> list[BrowserDownloadInfo]:
        return list(self.downloads)

    async def get_download_content(
        self, download_id: str, *, wait_seconds: float = 15.0
    ) -> tuple[BrowserDownloadInfo, bytes]:
        self.get_calls.append((download_id, wait_seconds))
        for item in self.downloads:
            if item["download_id"] == download_id:
                if item["state"] != "completed":
                    raise BrowserBackendError(f"Download {download_id} failed")
                return item, self.contents[download_id]
        raise BrowserBackendError(f"Download {download_id} not found")

    def consume_recent_downloads(self) -> list[BrowserDownloadInfo]:
        out = list(self.recent)
        self.recent.clear()
        return out


@pytest.mark.asyncio
async def test_browser_get_download_stores_owner_scoped_tainted_attachment_and_deduplicates(
    db_engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conv_id = "unit-dl-conv-1"
    stub = _StubBackend()
    csv_bytes = b"Date,Merchant,Amount\n2026-11-05,Bakery,-8.50\n"
    dl_id = "dl_" + "1" * 32
    dl_info: BrowserDownloadInfo = {
        "download_id": dl_id,
        "suggested_filename": "checking-nov.csv",
        "url_redacted": "https://bank.example/export.csv",
        "state": "completed",
        "size_bytes": len(csv_bytes),
        "mime_type": "text/csv",
        "sha256": "abc123",
    }
    stub.downloads.append(dl_info)
    stub.contents[dl_id] = csv_bytes

    async def _fake_get_backend(_ctx: ToolExecutionContext) -> _StubBackend:
        return stub

    monkeypatch.setattr(
        "family_assistant.tools.browser_dom.get_browser_backend", _fake_get_backend
    )

    db_context = Database(db_engine)
    registry = AttachmentRegistry(
        storage_path=str(tmp_path), db_engine=db_engine, config=None
    )
    tracker = InMemoryTurnTaintTracker()
    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id=conv_id,
        user_name="Alice",
        user_id="user-alice",
        turn_id="turn-1",
        db_context=db_context,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=registry,
        credential_resolvers=None,
        api_backend=None,
        timezone=ZoneInfo("UTC"),
        taint_tracker=tracker,
    )

    try:
        # Snapshot surfaces [Browser downloads] block
        snap_res = await browser_snapshot_tool(exec_context)
        assert snap_res.text is not None
        assert "[Browser downloads" in snap_res.text
        assert dl_id in snap_res.text

        # List downloads returns structured metadata
        list_res = await browser_list_downloads_tool(exec_context)
        assert isinstance(list_res.data, dict)
        assert len(cast("list[object]", list_res.data["downloads"])) == 1

        # Fetch download with omitted download_id picks the latest download
        get_res = await browser_get_download_tool(exec_context)
        assert get_res.text is not None
        assert "checking-nov.csv" in get_res.text
        assert get_res.attachments and len(get_res.attachments) == 1
        att = get_res.attachments[0]
        assert att.attachment_id is not None
        # Small CSV includes inline content for LLM preview
        assert att.content == csv_bytes
        assert att.mime_type == "text/csv"

        # Stored in AttachmentRegistry as owner-scoped to user-alice
        stored = await registry.get_attachment(
            db_context, att.attachment_id, acting_user_id="user-alice"
        )
        assert stored is not None
        assert stored.owner_user_id == "user-alice"
        assert stored.mime_type == "text/csv"
        stored_bytes = await registry.get_attachment_content(
            db_context, att.attachment_id, acting_user_id="user-alice"
        )
        assert stored_bytes == csv_bytes

        # Another user cannot read Alice's downloaded bank file
        denied = await registry.get_attachment(
            db_context, att.attachment_id, acting_user_id="user-bob"
        )
        assert denied is None

        # Re-fetching the same download_id reuses the existing attachment (no second fetch)
        assert len(stub.get_calls) == 1
        reused_res = await browser_get_download_tool(exec_context, download_id=dl_id)
        assert len(stub.get_calls) == 1
        assert isinstance(reused_res.data, dict)
        assert reused_res.data["attachment_id"] == att.attachment_id
        assert reused_res.data["reused"] is True
    finally:
        await close_browser_session(exec_context)


@pytest.mark.asyncio
async def test_computer_use_click_surfaces_recent_downloads_once(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conv_id = "unit-dl-visual-1"
    stub = _StubBackend()
    dl_info: BrowserDownloadInfo = {
        "download_id": "dl_" + "2" * 32,
        "suggested_filename": "export.csv",
        "state": "completed",
        "size_bytes": 42,
        "mime_type": "text/csv",
    }
    stub.recent.append(dl_info)

    async def _fake_get_backend(_ctx: ToolExecutionContext) -> _StubBackend:
        return stub

    monkeypatch.setattr(
        "family_assistant.tools.computer_use.get_browser_backend", _fake_get_backend
    )

    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id=conv_id,
        user_name="Alice",
        user_id="user-alice",
        turn_id="turn-1",
        db_context=Database(db_engine),
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        credential_resolvers=None,
        api_backend=None,
        timezone=ZoneInfo("UTC"),
    )

    try:
        res1 = await computer_use_click(exec_context, x=500, y=500)
        assert isinstance(res1.data, dict)
        assert res1.data["downloads"] == [dl_info]

        # Next click with no new downloads does not repeat stale downloads
        res2 = await computer_use_click(exec_context, x=100, y=100)
        assert isinstance(res2.data, dict)
        assert "downloads" not in res2.data
    finally:
        await close_browser_session(exec_context)


@pytest.mark.asyncio
async def test_local_playwright_backend_empty_downloads() -> None:
    session = BrowserSession()
    backend = LocalPlaywrightBackend(session)
    assert await backend.list_downloads() == []
    assert backend.consume_recent_downloads() == []
    with pytest.raises(BrowserBackendError, match="Unknown download_id"):
        await backend.get_download_content("dl_" + "0" * 32)
    await backend.close()
