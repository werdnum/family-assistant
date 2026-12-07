"""Tests for engineering diagnostic tools.

Pure logic tests and tests that fake external services (the GitHub API).
Database-dependent tests are in tests/functional/tools/test_engineering_database.py.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from unittest.mock import patch
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy.exc import DBAPIError

from family_assistant.llm.request_buffer import (
    LLMRequestRecord,
    get_request_buffer,
    reset_request_buffer,
)
from family_assistant.storage.database import Database, DatabaseTransaction
from family_assistant.tools.catalog import (
    AVAILABLE_FUNCTIONS,
    LOCAL_TOOL_METADATA_BY_NAME,
)
from family_assistant.tools.engineering import (
    ENGINEERING_TOOLS_DEFINITION,
    _is_select_only,  # noqa: PLC2701  # Testing private validation logic
    _validate_source_path,  # noqa: PLC2701  # Testing private path validation
    create_github_issue,
    get_llm_request_history,
    query_database,
    read_frontend_telemetry,
    read_source_file,
    search_source_code,
)
from family_assistant.tools.metadata import ToolTag
from family_assistant.tools.types import ToolExecutionContext
from family_assistant.web.frontend_telemetry import (
    FrontendTelemetryRecord,
    get_frontend_telemetry_buffer,
    reset_frontend_telemetry_buffer,
)
from tests.mocks.recording_async_call import RecordingAsyncCall

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncEngine

_RealAsyncClient = httpx.AsyncClient


class AtomicSpy:
    """Records the keyword arguments of each ``atomic`` call, then runs it for real."""

    def __init__(self, db: Database) -> None:
        self._atomic = db.atomic
        self.kwargs: list[dict[str, object]] = []

    async def __call__[T](
        self,
        body: Callable[[DatabaseTransaction], Awaitable[T]],
        *,
        log_errors: bool = True,
    ) -> T:
        self.kwargs.append({"log_errors": log_errors})
        return await self._atomic(body, log_errors=log_errors)


class FakeGitHubApi:
    """Serves the GitHub issues endpoint through an httpx mock transport."""

    def __init__(self, response: httpx.Response) -> None:
        self._response = response
        self.requests: list[httpx.Request] = []

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._response

    def client(self, **kwargs: object) -> httpx.AsyncClient:
        assert not kwargs
        return _RealAsyncClient(transport=httpx.MockTransport(self._handle))


@pytest.fixture
def exec_context(db_engine: AsyncEngine) -> ToolExecutionContext:
    """Create a minimal ToolExecutionContext over the test database."""
    return ToolExecutionContext(
        interface_type="test",
        conversation_id="test_conv",
        user_name="test_user",
        turn_id=None,
        db_context=Database(db_engine),
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )


# --- _validate_source_path tests ---


class TestValidateSourcePath:
    def test_valid_relative_path(self) -> None:
        result = _validate_source_path("src/family_assistant/tools/engineering.py")
        assert result.exists()
        assert result.name == "engineering.py"

    def test_path_traversal_denied(self) -> None:
        with pytest.raises(ValueError, match="Path traversal denied"):
            _validate_source_path("../../etc/passwd")

    def test_path_traversal_with_dots_in_middle(self) -> None:
        with pytest.raises(ValueError, match="Path traversal denied"):
            _validate_source_path("src/../../../etc/passwd")

    def test_nonexistent_path_still_validates(self) -> None:
        result = _validate_source_path("src/nonexistent_file.py")
        assert not result.exists()


# --- _is_select_only tests ---


class TestIsSelectOnly:
    def test_simple_select(self) -> None:
        assert _is_select_only("SELECT * FROM users") is True

    def test_select_with_where(self) -> None:
        assert _is_select_only("SELECT id, name FROM users WHERE id = 1") is True

    def test_select_with_join(self) -> None:
        assert (
            _is_select_only(
                "SELECT u.name, o.total FROM users u JOIN orders o ON u.id = o.user_id"
            )
            is True
        )

    def test_select_with_subquery(self) -> None:
        assert (
            _is_select_only(
                "SELECT * FROM users WHERE id IN (SELECT user_id FROM orders)"
            )
            is True
        )

    def test_select_with_trailing_semicolon(self) -> None:
        assert _is_select_only("SELECT * FROM users;") is True

    def test_insert_rejected(self) -> None:
        assert _is_select_only("INSERT INTO users (name) VALUES ('test')") is False

    def test_update_rejected(self) -> None:
        assert _is_select_only("UPDATE users SET name = 'test'") is False

    def test_delete_rejected(self) -> None:
        assert _is_select_only("DELETE FROM users") is False

    def test_drop_rejected(self) -> None:
        assert _is_select_only("DROP TABLE users") is False

    def test_multiple_selects_allowed(self) -> None:
        assert _is_select_only("SELECT 1; SELECT 2;") is True

    def test_select_then_delete_rejected(self) -> None:
        assert _is_select_only("SELECT 1; DELETE FROM users;") is False

    @pytest.mark.parametrize(
        "sql",
        [
            "EXPLAIN SELECT 1",
            "explain select * from users",
            "EXPLAIN ANALYZE SELECT * FROM users",
            "EXPLAIN ANALYSE VERBOSE SELECT * FROM users",
            "EXPLAIN VERBOSE SELECT * FROM users",
            "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) SELECT * FROM users WHERE id = 1",
            "EXPLAIN (ANALYZE true, SETTINGS) SELECT * FROM users;",
            "explain analyze with x as (select 1) select * from x",
            "EXPLAIN QUERY PLAN SELECT * FROM users",
            "EXPLAIN SELECT 1; SELECT 2",
        ],
    )
    def test_explain_of_select_allowed(self, sql: str) -> None:
        assert _is_select_only(sql) is True

    @pytest.mark.parametrize(
        "sql",
        [
            "EXPLAIN ANALYZE DELETE FROM users",
            "EXPLAIN INSERT INTO users (name) VALUES ('x')",
            "EXPLAIN (ANALYZE) UPDATE users SET name = 'x'",
            "EXPLAIN ANALYZE CREATE TABLE t AS SELECT * FROM users",
            "EXPLAIN SELECT 1; DELETE FROM users",
            "EXPLAIN",
            "EXPLAIN EXPLAIN SELECT 1",
            "EXPLAIN (ANALYZE) (SELECT 1); DELETE FROM users",
        ],
    )
    def test_explain_of_non_select_rejected(self, sql: str) -> None:
        assert _is_select_only(sql) is False


class TestQueryDatabase:
    @pytest.mark.asyncio
    async def test_dbapi_error_logged_at_warning_without_exc_info(
        self,
        exec_context: ToolExecutionContext,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level(logging.DEBUG):
            result = await query_database(
                exec_context, "SELECT * FROM no_such_diagnostic_table"
            )

        data = result.get_data()
        assert isinstance(data, dict)
        assert "error" in data
        assert "no_such_diagnostic_table" in data["error"]

        error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert not error_records

        warning_records = [
            r
            for r in caplog.records
            if r.levelno == logging.WARNING
            and r.name == "family_assistant.tools.engineering"
        ]
        assert len(warning_records) == 1
        assert "query_database failed" in warning_records[0].message
        assert warning_records[0].exc_info is None

    @pytest.mark.asyncio
    async def test_dropped_connection_logged_at_error(
        self,
        exec_context: ToolExecutionContext,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        dropped = DBAPIError(
            "SELECT 1",
            {},
            Exception("server closed the connection"),
            connection_invalidated=True,
        )
        with (
            patch.object(
                exec_context.db_context,
                "atomic",
                new=RecordingAsyncCall[list[dict[str, object]]](dropped),
            ),
            caplog.at_level(logging.DEBUG),
        ):
            result = await query_database(exec_context, "SELECT 1")

        data = result.get_data()
        assert isinstance(data, dict)
        assert "server closed the connection" in data["error"]
        error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(error_records) == 1
        assert error_records[0].exc_info is not None

    @pytest.mark.asyncio
    async def test_passes_log_errors_false_to_atomic(
        self,
        exec_context: ToolExecutionContext,
    ) -> None:
        spy = AtomicSpy(exec_context.db_context)
        with patch.object(exec_context.db_context, "atomic", new=spy):
            result = await query_database(exec_context, "SELECT 1 AS val")
        data = result.get_data()
        assert isinstance(data, dict)
        assert data["rows"] == [{"val": 1}]
        assert spy.kwargs == [{"log_errors": False}]

    @pytest.mark.asyncio
    async def test_unexpected_exception_logged_at_error(
        self,
        exec_context: ToolExecutionContext,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        with (
            patch.object(
                exec_context.db_context,
                "atomic",
                new=RecordingAsyncCall[list[dict[str, object]]](
                    RuntimeError("unexpected storage failure")
                ),
            ),
            caplog.at_level(logging.DEBUG),
        ):
            result = await query_database(exec_context, "SELECT 1")

        data = result.get_data()
        assert isinstance(data, dict)
        assert "error" in data
        assert "unexpected storage failure" in data["error"]

        error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(error_records) == 1
        assert error_records[0].exc_info is not None

    def test_empty_string(self) -> None:
        assert _is_select_only("") is False

    def test_create_table_rejected(self) -> None:
        assert _is_select_only("CREATE TABLE test (id INT)") is False


# --- read_source_file tests ---


class TestReadSourceFile:
    @pytest.mark.anyio
    async def test_read_existing_file(self, exec_context: ToolExecutionContext) -> None:
        result = await read_source_file(exec_context, "pyproject.toml")
        data = result.get_data()
        assert isinstance(data, dict)
        assert "content" in data
        assert data["total_lines"] > 0
        assert "[project]" in data["content"]

    @pytest.mark.anyio
    async def test_read_with_line_range(
        self, exec_context: ToolExecutionContext
    ) -> None:
        result = await read_source_file(
            exec_context, "pyproject.toml", start_line=1, end_line=3
        )
        data = result.get_data()
        assert isinstance(data, dict)
        assert data["start_line"] == 1
        assert data["end_line"] == 3

    @pytest.mark.anyio
    async def test_read_nonexistent_file(
        self, exec_context: ToolExecutionContext
    ) -> None:
        result = await read_source_file(exec_context, "nonexistent_file.py")
        data = result.get_data()
        assert isinstance(data, dict)
        assert "error" in data
        assert "File not found" in data["error"]

    @pytest.mark.anyio
    async def test_path_traversal_blocked(
        self, exec_context: ToolExecutionContext
    ) -> None:
        result = await read_source_file(exec_context, "../../etc/passwd")
        data = result.get_data()
        assert isinstance(data, dict)
        assert "error" in data
        assert "Path traversal denied" in data["error"]

    @pytest.mark.anyio
    async def test_read_directory_returns_error(
        self, exec_context: ToolExecutionContext
    ) -> None:
        result = await read_source_file(exec_context, "src")
        data = result.get_data()
        assert isinstance(data, dict)
        assert "error" in data
        assert "Not a file" in data["error"]

    @pytest.mark.anyio
    async def test_os_error_handled(self, exec_context: ToolExecutionContext) -> None:
        """File deleted between exists() check and open() is handled gracefully."""
        with patch(
            "family_assistant.tools.engineering.aiofiles.open",
            autospec=True,
            side_effect=PermissionError("Permission denied"),
        ):
            result = await read_source_file(exec_context, "pyproject.toml")
        data = result.get_data()
        assert isinstance(data, dict)
        assert "error" in data
        assert "Failed to read file" in data["error"]


# --- search_source_code tests ---


class TestSearchSourceCode:
    @pytest.mark.anyio
    async def test_search_finds_pattern(
        self, exec_context: ToolExecutionContext
    ) -> None:
        result = await search_source_code(
            exec_context, "ENGINEERING_TOOLS_DEFINITION", "src/family_assistant/tools"
        )
        data = result.get_data()
        assert isinstance(data, dict)
        assert data["match_count"] > 0

    @pytest.mark.anyio
    async def test_search_no_matches(self, exec_context: ToolExecutionContext) -> None:
        # Scope to src/ so the test file itself isn't found
        result = await search_source_code(
            exec_context, "XYZZY_NONEXISTENT_PATTERN_12345", "src/"
        )
        data = result.get_data()
        assert isinstance(data, dict)
        assert data["match_count"] == 0

    @pytest.mark.anyio
    async def test_search_path_traversal_blocked(
        self, exec_context: ToolExecutionContext
    ) -> None:
        result = await search_source_code(exec_context, "test", "../../etc")
        data = result.get_data()
        assert isinstance(data, dict)
        assert "error" in data
        assert "Path traversal denied" in data["error"]

    @pytest.mark.anyio
    async def test_hyphen_pattern_not_treated_as_option(
        self, exec_context: ToolExecutionContext
    ) -> None:
        """Patterns starting with - should not be treated as rg options."""
        result = await search_source_code(
            exec_context,
            "-e",
            "src/family_assistant/plugins/ai_workers/backends/docker.py",
        )
        data = result.get_data()
        assert isinstance(data, dict)
        assert "error" not in data
        assert data["match_count"] > 0
        assert any('cmd.extend(["-e",' in match for match in data["matches"])


# --- create_github_issue tests ---


class TestCreateGithubIssue:
    @pytest.mark.anyio
    async def test_missing_token_returns_error(
        self, exec_context: ToolExecutionContext
    ) -> None:
        env = {k: v for k, v in __import__("os").environ.items() if k != "GITHUB_TOKEN"}
        with patch.dict("os.environ", env, clear=True):
            result = await create_github_issue(
                exec_context, "Bug report", "Description"
            )
        data = result.get_data()
        assert isinstance(data, dict)
        assert "error" in data
        assert "GITHUB_TOKEN" in data["error"]

    @pytest.mark.anyio
    async def test_successful_issue_creation(
        self, exec_context: ToolExecutionContext
    ) -> None:
        github = FakeGitHubApi(
            httpx.Response(
                201,
                json={
                    "number": 42,
                    "html_url": "https://github.com/test/repo/issues/42",
                },
            )
        )

        with (
            patch.dict(
                "os.environ",
                {"GITHUB_TOKEN": "test-token", "GITHUB_REPOSITORY": "test/repo"},
            ),
            patch(
                "family_assistant.tools.engineering.httpx.AsyncClient",
                new=github.client,
            ),
        ):
            result = await create_github_issue(exec_context, "Bug title", "Bug body")

        data = result.get_data()
        assert isinstance(data, dict)
        assert data["issue_number"] == 42
        assert "github.com" in data["url"]
        assert data["title"] == "Bug title"
        assert len(github.requests) == 1
        request = github.requests[0]
        assert request.method == "POST"
        assert str(request.url) == "https://api.github.com/repos/test/repo/issues"
        assert request.headers["Authorization"] == "Bearer test-token"
        assert json.loads(request.content) == {"title": "Bug title", "body": "Bug body"}

    @pytest.mark.anyio
    async def test_github_api_error_handled(
        self, exec_context: ToolExecutionContext
    ) -> None:
        github = FakeGitHubApi(httpx.Response(403, text="Forbidden"))

        with (
            patch.dict("os.environ", {"GITHUB_TOKEN": "test-token"}),
            patch(
                "family_assistant.tools.engineering.httpx.AsyncClient",
                new=github.client,
            ),
        ):
            result = await create_github_issue(exec_context, "Bug title", "Bug body")

        data = result.get_data()
        assert isinstance(data, dict)
        assert "error" in data
        assert "403" in data["error"]
        assert "Forbidden" in data["error"]


# --- get_llm_request_history tests ---


class TestGetLlmRequestHistory:
    @pytest.fixture(autouse=True)
    def clean_buffer(self) -> None:
        reset_request_buffer()

    @pytest.mark.anyio
    async def test_returns_empty_when_no_records(self) -> None:
        result = await get_llm_request_history()

        data = result.get_data()
        assert isinstance(data, dict)
        assert data["count"] == 0
        assert data["records"] == []

    @pytest.mark.anyio
    async def test_returns_records(self) -> None:
        buffer = get_request_buffer()
        buffer.add(
            LLMRequestRecord(
                timestamp=datetime.now(tz=UTC),
                request_id="req-1",
                model_id="gpt-4",
                messages=[],
                response={"text": "Hello"},
                duration_ms=150,
            )
        )

        result = await get_llm_request_history(limit=10, minutes=30)

        data = result.get_data()
        assert isinstance(data, dict)
        assert data["count"] == 1
        assert data["records"][0]["request_id"] == "req-1"
        assert data["filters"]["limit"] == 10
        assert data["filters"]["minutes"] == 30

    @pytest.mark.anyio
    async def test_limit_clamped_to_max(self) -> None:
        result = await get_llm_request_history(limit=999)

        data = result.get_data()
        assert isinstance(data, dict)
        assert data["filters"]["limit"] == 100

    @pytest.mark.anyio
    async def test_limit_clamped_to_min(self) -> None:
        buffer = get_request_buffer()
        buffer.add(
            LLMRequestRecord(
                timestamp=datetime.now(tz=UTC),
                request_id="req-1",
                model_id="gpt-4",
                messages=[],
                response={"text": "Hello"},
                duration_ms=150,
            )
        )
        buffer.add(
            LLMRequestRecord(
                timestamp=datetime.now(tz=UTC),
                request_id="req-2",
                model_id="gpt-4",
                messages=[],
                response={"text": "World"},
                duration_ms=150,
            )
        )

        result = await get_llm_request_history(limit=0)

        data = result.get_data()
        assert isinstance(data, dict)
        assert data["filters"]["limit"] == 1
        assert data["count"] == 1


# --- read_frontend_telemetry tests ---


class TestReadFrontendTelemetry:
    @pytest.fixture(autouse=True)
    def clean_buffer(self) -> None:
        reset_frontend_telemetry_buffer()

    @pytest.mark.anyio
    async def test_returns_empty_when_no_records(self) -> None:
        result = await read_frontend_telemetry()

        data = result.get_data()
        assert isinstance(data, dict)
        assert data["count"] == 0
        assert data["records"] == []

    @pytest.mark.anyio
    async def test_returns_records(self) -> None:
        buffer = get_frontend_telemetry_buffer()
        buffer.add(
            FrontendTelemetryRecord(
                timestamp=datetime.now(tz=UTC),
                severity="info",
                message="iOS chat sync breadcrumb",
                component_name="Chat.streamDisconnect",
                error_type="component_error",
            )
        )

        result = await read_frontend_telemetry(limit=10, minutes=30)

        data = result.get_data()
        assert isinstance(data, dict)
        assert data["count"] == 1
        assert data["records"][0]["component_name"] == "Chat.streamDisconnect"
        assert data["records"][0]["severity"] == "info"

    @pytest.mark.anyio
    async def test_filters_by_component(self) -> None:
        buffer = get_frontend_telemetry_buffer()
        for component in ("Chat.streamRestart", "Chat.resync"):
            buffer.add(
                FrontendTelemetryRecord(
                    timestamp=datetime.now(tz=UTC),
                    severity="info",
                    message=f"breadcrumb {component}",
                    component_name=component,
                )
            )

        result = await read_frontend_telemetry(component="Chat.resync")

        data = result.get_data()
        assert isinstance(data, dict)
        assert data["count"] == 1
        assert data["records"][0]["component_name"] == "Chat.resync"

    @pytest.mark.anyio
    async def test_limit_clamped_to_max(self) -> None:
        result = await read_frontend_telemetry(limit=9999)

        data = result.get_data()
        assert isinstance(data, dict)
        assert data["filters"]["limit"] == 500

    def test_output_is_marked_untrusted_for_taint(self) -> None:
        # The telemetry lane is fed entirely by the unauthenticated
        # POST /api/errors/, so its results must be treated as an external taint
        # source (OUTPUT_UNTRUSTED), never trusted. Guards against a regression
        # that would let injected breadcrumb text reach the engineer as trusted.
        tags = LOCAL_TOOL_METADATA_BY_NAME["read_frontend_telemetry"].tags
        assert ToolTag.OUTPUT_UNTRUSTED in tags
        assert ToolTag.OUTPUT_TRUSTED not in tags


# --- Tool definitions tests ---


_ENGINEERING_TOOL_NAMES: frozenset[str] = frozenset({
    "read_source_file",
    "search_source_code",
    "query_database",
    "read_error_logs",
    "read_frontend_telemetry",
    "get_llm_request_history",
    "create_github_issue",
    "get_mcp_server_status",
    "reconnect_mcp_server",
    "get_resolved_config",
    "get_profile_config",
    "get_profile_tool_inventory",
    "resolve_tool_policy",
    "get_system_info",
})


class TestToolDefinitions:
    def test_definitions_list_is_complete(self) -> None:
        tool_names = {t["function"]["name"] for t in ENGINEERING_TOOLS_DEFINITION}
        assert tool_names == _ENGINEERING_TOOL_NAMES

    def test_tools_registered_in_available_functions(self) -> None:
        for tool_name in _ENGINEERING_TOOL_NAMES:
            assert tool_name in AVAILABLE_FUNCTIONS, (
                f"{tool_name} not in AVAILABLE_FUNCTIONS"
            )
