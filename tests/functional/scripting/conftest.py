"""Shared fixtures for scripting tests."""

from collections.abc import Callable
from functools import partial
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from family_assistant.scripting.monty_engine import MontyEngine
from family_assistant.storage.database import Database
from family_assistant.tools.types import ToolExecutionContext


@pytest.fixture
def engine_class() -> Callable[..., MontyEngine]:
    """Fixture that yields a MontyEngine constructor with default timezone.

    Returns a partial that always supplies a default timezone so that the
    time API (enabled by default) doesn't raise due to missing timezone context.
    """
    return partial(MontyEngine, default_timezone=ZoneInfo("Australia/Sydney"))


@pytest.fixture
def tool_context(db_engine: AsyncEngine) -> ToolExecutionContext:
    """A fresh UTC execution context for scripts that call tools."""
    return ToolExecutionContext(
        interface_type="test",
        conversation_id="test-123",
        user_name="Test User",
        turn_id="turn-1",
        db_context=Database(engine=db_engine),
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )
