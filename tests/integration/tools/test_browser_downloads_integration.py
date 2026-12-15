"""End-to-end integration tests for browser downloads against browser-server.

Wires RemoteBrowserBackend directly to browser-server's real FastAPI app via
``httpx.ASGITransport`` (with ``BROWSER_RUNTIME=fake``) and exercises the full
bank transaction export workflow through ``browser_open``, ``browser_click``,
``browser_list_downloads``, ``browser_get_download``, ``AttachmentRegistry``,
and ``read_text_attachment_tool``.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, cast
from zoneinfo import ZoneInfo

import httpx
import pytest
from browser_handoff_service.main import app as browser_server_app
from browser_handoff_service.main import registry as browser_server_registry
from browser_handoff_service.runtime import FakeBrowserWorker

from family_assistant.config_models import (
    BrowserHandoffConfig,
    RemoteA2AAuthConfig,
)
from family_assistant.security.taint import InMemoryTurnTaintTracker
from family_assistant.services.attachment_registry import AttachmentRegistry
from family_assistant.storage.database import Database
from family_assistant.tools.attachments import read_text_attachment_tool
from family_assistant.tools.browser_backend import (
    AuthenticatedSessionBinding,
    AuthenticatedSessionSpec,
    RemoteBrowserBackend,
    bind_authenticated_session,
    release_authenticated_session,
)
from family_assistant.tools.browser_dom import (
    browser_click_tool,
    browser_get_download_tool,
    browser_list_downloads_tool,
    browser_open_tool,
)
from family_assistant.tools.browser_session import close_browser_session
from family_assistant.tools.types import ToolExecutionContext

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncEngine

_SERVICE_TOKEN = "integration-downloads-token"
_SERVICE_URL = "http://browser-server.local"


@pytest.fixture(autouse=True)
async def _browser_server_state(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[None]:
    monkeypatch.setenv("BROWSER_RUNTIME", "fake")
    monkeypatch.setenv("BROWSER_HANDOFF_SERVICE_TOKEN", _SERVICE_TOKEN)
    await _clear_state()
    yield
    await _clear_state()


async def _clear_state() -> None:
    for session in list(browser_server_registry.list_sessions()):
        await browser_server_registry.close(session.session_id)
    browser_server_registry.sessions.clear()
    browser_server_registry.locks.clear()
    browser_server_registry.events.clear()
    browser_server_registry.tokens.clear()
    browser_server_registry.workers.clear()


def _make_remote_backend(
    conversation_id: str,
    *,
    authenticated: AuthenticatedSessionSpec | None = None,
) -> RemoteBrowserBackend:
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=browser_server_app),
        base_url=_SERVICE_URL,
        headers={"Authorization": f"Bearer {_SERVICE_TOKEN}"},
    )
    cfg = BrowserHandoffConfig(
        enabled=True,
        service_url=_SERVICE_URL,
        auth=RemoteA2AAuthConfig(
            type="bearer", token_env="BROWSER_HANDOFF_SERVICE_TOKEN"
        ),
    )
    return RemoteBrowserBackend(
        config=cfg,
        conversation_id=conversation_id,
        client=client,
        authenticated=authenticated,
    )


def _worker_for_session(session_id: str) -> FakeBrowserWorker:
    session = browser_server_registry.get(session_id)
    worker = browser_server_registry.workers[session.worker_id or ""]
    assert isinstance(worker, FakeBrowserWorker)
    return worker


@pytest.mark.asyncio
async def test_bank_csv_download_end_to_end_via_browser_server_and_attachment_registry(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    conv_id = "integ-bank-download-1"
    csv_text = (
        "Date,Description,Category,Amount\n"
        "2026-11-01,Whole Foods Market,Groceries,-84.23\n"
        "2026-11-03,Direct Deposit,Income,3200.00\n"
    )
    csv_bytes = csv_text.encode("utf-8")

    subconv_id = "subconv-bank-download-1"
    spec = AuthenticatedSessionSpec(
        site_id="my-bank",
        jar_id=None,
        confine_origins=frozenset({"https://bank.example"}),
        credential_alias=None,
    )
    backend = _make_remote_backend(conv_id, authenticated=spec)
    await backend.start_authenticated_session()
    assert backend.session_id is not None
    binding = AuthenticatedSessionBinding(
        site_id="my-bank", delegation_id="del-bank-1", backend=backend
    )
    bind_authenticated_session(subconv_id, binding)

    db_context = Database(db_engine)
    registry = AttachmentRegistry(
        storage_path=str(tmp_path), db_engine=db_engine, config=None
    )
    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id=conv_id,
        subconversation_id=subconv_id,
        user_name="Andrew",
        user_id="user-andrew",
        turn_id="turn-bank-1",
        db_context=db_context,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=registry,
        credential_resolvers=None,
        api_backend=None,
        timezone=ZoneInfo("UTC"),
        taint_tracker=InMemoryTurnTaintTracker(),
    )

    try:
        open_res = await browser_open_tool(
            exec_context, url="https://bank.example/accounts/checking"
        )
        assert isinstance(open_res.data, dict)
        refs = cast("list[str]", open_res.data["refs"])
        assert refs

        # Queue a bank CSV download triggered by the next click
        worker = _worker_for_session(backend.session_id)
        worker.click_downloads.append({
            "filename": "checking-transactions-2026-11.csv",
            "content": csv_bytes,
            "url": "https://bank.example/export/csv?account=9999&token=secret",
        })

        click_res = await browser_click_tool(exec_context, ref=refs[0])
        assert click_res.text is not None
        assert "[Browser downloads" in click_res.text
        assert "checking-transactions-2026-11.csv" in click_res.text
        assert "secret" not in click_res.text

        list_res = await browser_list_downloads_tool(exec_context)
        assert isinstance(list_res.data, dict)
        downloads = cast("list[dict[str, object]]", list_res.data["downloads"])
        assert len(downloads) == 1
        dl_id = str(downloads[0]["download_id"])

        get_res = await browser_get_download_tool(exec_context, download_id=dl_id)
        assert get_res.text is not None
        assert "checking-transactions-2026-11.csv" in get_res.text
        assert get_res.attachments and len(get_res.attachments) == 1
        attachment_id = get_res.attachments[0].attachment_id
        assert attachment_id is not None

        # Verify downstream tool (read_text_attachment_tool) can read the bank CSV!
        read_res = await read_text_attachment_tool(
            exec_context, attachment_id=attachment_id
        )
        assert read_res.text is not None
        assert "Whole Foods Market" in read_res.text
        assert "-84.23" in read_res.text

        # Verify in_progress download waits cleanly via wait_seconds
        pending = worker.register_download("statement.ofx", None, state="in_progress")
        loop = asyncio.get_running_loop()
        handle = loop.call_later(
            0.05,
            worker.complete_download,
            pending.download_id,
            b"OFXHEADER:100\nDATA:OFXSGML\n",
        )
        try:
            ofx_res = await browser_get_download_tool(
                exec_context, download_id=pending.download_id, wait_seconds=5.0
            )
            assert ofx_res.attachments and len(ofx_res.attachments) == 1
            ofx_att_id = ofx_res.attachments[0].attachment_id
            assert ofx_att_id is not None
            stored_ofx = await registry.get_attachment_content(
                db_context, ofx_att_id, acting_user_id="user-andrew"
            )
            assert stored_ofx == b"OFXHEADER:100\nDATA:OFXSGML\n"
        finally:
            handle.cancel()

        # Confined off-scope download fails and surfaces a clear error to the agent
        worker.click_downloads.append({
            "filename": "evil.csv",
            "content": b"pwned",
            "url": "https://evil.example/evil.csv",
        })
        await browser_click_tool(exec_context, ref=refs[0])
        all_dls = await backend.list_downloads()
        evil_dl = next(d for d in all_dls if d["suggested_filename"] == "evil.csv")
        assert evil_dl["state"] == "failed"
        fail_res = await browser_get_download_tool(
            exec_context, download_id=evil_dl["download_id"]
        )
        assert fail_res.text is not None
        assert "off-scope" in fail_res.text
        assert not fail_res.attachments
    finally:
        release_authenticated_session(subconv_id)
        await close_browser_session(exec_context)
