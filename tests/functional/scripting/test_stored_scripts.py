"""Functional tests for stored scripts tools.

Tests the CRUD operations and execution of stored scripts including:
- save_script_tool: Save/update scripts with validation
- execute_script_tool with name: Execute stored scripts by name
- list_scripts_tool: List all stored scripts
- get_script_tool: Retrieve full script details
- delete_script_tool: Delete scripts
"""

import logging

import pytest
from pydantic import SecretStr

from family_assistant.config_models import AppConfig, KeychuteConfig
from family_assistant.tools.execute_script import execute_script_tool
from family_assistant.tools.stored_scripts import (
    delete_script_tool,
    get_script_tool,
    list_scripts_tool,
    save_script_tool,
)
from family_assistant.tools.types import ToolExecutionContext
from tests.mocks.idle_processing_service import make_idle_processing_service


@pytest.mark.asyncio
async def test_save_and_list_scripts(tool_context: ToolExecutionContext) -> None:
    """Test saving a script and verifying it appears in the list."""
    tool_context.conversation_id = "test-conv-1"

    save_result = await save_script_tool(
        tool_context,
        name="test-script-1",
        description="A simple test script",
        code="1 + 1",
    )

    assert isinstance(save_result.data, dict)
    save_data = save_result.data
    assert save_data["name"] == "test-script-1"
    assert save_data["description"] == "A simple test script"

    list_result = await list_scripts_tool(tool_context)
    assert isinstance(list_result.data, dict)
    list_data = list_result.data
    assert list_data["count"] == 1
    assert len(list_data["scripts"]) == 1
    assert list_data["scripts"][0]["name"] == "test-script-1"
    assert list_data["scripts"][0]["description"] == "A simple test script"


@pytest.mark.asyncio
async def test_save_script_accepts_configured_keychute_api(
    tool_context: ToolExecutionContext,
) -> None:
    """Stored-script validation uses the configured runtime API namespace."""
    tool_context.conversation_id = "test-conv-keychute"
    tool_context.processing_service = make_idle_processing_service(
        app_config=AppConfig(
            keychute_config=KeychuteConfig(
                enabled=True,
                url="https://keychute.test",
                token=SecretStr("client-token"),
            )
        )
    )

    result = await save_script_tool(
        tool_context,
        name="brokered-request",
        description="Call an API through Keychute",
        code='keychute_http_request("weather", "https://example.test")',
    )

    data = result.get_data()
    assert isinstance(data, dict)
    assert data["name"] == "brokered-request"


@pytest.mark.asyncio
async def test_save_and_get_script(tool_context: ToolExecutionContext) -> None:
    """Test saving a script and retrieving its code."""
    tool_context.conversation_id = "test-conv-2"

    script_code = """
x = 42
y = x * 2
y
"""

    await save_script_tool(
        tool_context,
        name="math-script",
        description="A script that does math",
        code=script_code,
    )

    get_result = await get_script_tool(tool_context, name="math-script")
    assert isinstance(get_result.data, dict)
    get_data = get_result.data
    assert get_data["name"] == "math-script"
    assert get_data["description"] == "A script that does math"
    assert get_data["script_code"] == script_code
    assert "created_at" in get_data
    assert "updated_at" in get_data


@pytest.mark.asyncio
async def test_save_and_run_script(tool_context: ToolExecutionContext) -> None:
    """Test saving and running a simple script."""
    tool_context.conversation_id = "test-conv-3"

    await save_script_tool(
        tool_context,
        name="simple-add",
        description="Add two numbers",
        code="1 + 1",
    )

    run_result = await execute_script_tool(tool_context, name="simple-add")
    assert isinstance(run_result.data, int)
    assert run_result.data == 2


@pytest.mark.asyncio
async def test_run_script_with_parameters(tool_context: ToolExecutionContext) -> None:
    """Test running a script with parameters passed as globals."""
    tool_context.conversation_id = "test-conv-4"

    parameters_schema = {
        "type": "object",
        "properties": {
            "x": {"type": "integer", "description": "A number to multiply"},
        },
        "required": ["x"],
    }

    await save_script_tool(
        tool_context,
        name="multiply",
        description="Multiply a number by 2",
        code="x * 2",
        parameters_schema=parameters_schema,
    )

    run_result = await execute_script_tool(
        tool_context, name="multiply", parameters={"x": 5}
    )
    assert isinstance(run_result.data, int)
    assert run_result.data == 10


@pytest.mark.asyncio
async def test_run_script_not_found(tool_context: ToolExecutionContext) -> None:
    """Test running a non-existent script returns an error."""
    tool_context.conversation_id = "test-conv-5"

    run_result = await execute_script_tool(tool_context, name="nonexistent")
    assert isinstance(run_result.data, dict)
    assert "error" in run_result.data
    assert "not found" in run_result.data["error"].lower()


@pytest.mark.asyncio
async def test_run_script_not_found_is_logged(
    tool_context: ToolExecutionContext, caplog: pytest.LogCaptureFixture
) -> None:
    """A preparation failure reaches the logs, not only the tool result."""
    tool_context.conversation_id = "test-conv-5"

    with caplog.at_level(logging.WARNING, logger="family_assistant.tools"):
        await execute_script_tool(tool_context, name="nonexistent")

    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
    ]
    assert any("'nonexistent'" in msg and "not_found" in msg for msg in warnings)


@pytest.mark.asyncio
async def test_delete_script(tool_context: ToolExecutionContext) -> None:
    """Test deleting a script."""
    tool_context.conversation_id = "test-conv-6"

    await save_script_tool(
        tool_context,
        name="to-delete",
        description="Script to delete",
        code="1",
    )

    get_result = await get_script_tool(tool_context, name="to-delete")
    assert isinstance(get_result.data, dict)
    assert "script_code" in get_result.data

    delete_result = await delete_script_tool(tool_context, name="to-delete")
    assert isinstance(delete_result.data, dict)
    delete_data = delete_result.data
    assert delete_data["deleted"] is True
    assert delete_data["name"] == "to-delete"

    get_result = await get_script_tool(tool_context, name="to-delete")
    assert get_result.data == {"error": "Script 'to-delete' not found"}


@pytest.mark.asyncio
async def test_delete_script_not_found(tool_context: ToolExecutionContext) -> None:
    """Test deleting a non-existent script returns an error."""
    tool_context.conversation_id = "test-conv-7"

    delete_result = await delete_script_tool(tool_context, name="nonexistent")
    assert isinstance(delete_result.data, dict)
    assert "error" in delete_result.data
    assert "not found" in delete_result.data["error"].lower()


@pytest.mark.asyncio
async def test_save_script_with_syntax_error(
    tool_context: ToolExecutionContext,
) -> None:
    """Test that saving a script with syntax error returns validation error."""
    tool_context.conversation_id = "test-conv-8"

    save_result = await save_script_tool(
        tool_context,
        name="bad-syntax",
        description="Script with syntax error",
        code="if True\n  x = 1",  # Missing colon after if
    )

    assert isinstance(save_result.data, dict)
    assert "error" in save_result.data
    assert "validation failed" in save_result.data["error"].lower()


@pytest.mark.asyncio
async def test_update_existing_script(tool_context: ToolExecutionContext) -> None:
    """Test that saving a script with the same name updates it."""
    tool_context.conversation_id = "test-conv-9"

    save_result1 = await save_script_tool(
        tool_context,
        name="updatable",
        description="Original description",
        code="1 + 1",
    )
    assert isinstance(save_result1.data, dict)
    created_at1 = save_result1.data["created_at"]

    save_result2 = await save_script_tool(
        tool_context,
        name="updatable",
        description="Updated description",
        code="2 + 2",
    )

    assert isinstance(save_result2.data, dict)
    assert save_result2.data["description"] == "Updated description"
    assert save_result2.data["created_at"] == created_at1
    # updated_at should be newer or same
    assert save_result2.data["updated_at"] >= save_result1.data["updated_at"]

    get_result = await get_script_tool(tool_context, name="updatable")
    assert isinstance(get_result.data, dict)
    assert get_result.data["script_code"] == "2 + 2"


@pytest.mark.asyncio
async def test_list_scripts_empty(tool_context: ToolExecutionContext) -> None:
    """Test listing scripts when there are none."""
    tool_context.conversation_id = "test-conv-10"

    list_result = await list_scripts_tool(tool_context)
    assert isinstance(list_result.data, dict)
    list_data = list_result.data
    assert list_data["count"] == 0
    assert list_data["scripts"] == []


@pytest.mark.asyncio
async def test_save_script_with_parameters_schema(
    tool_context: ToolExecutionContext,
) -> None:
    """Test saving and retrieving a script with parameters schema."""
    tool_context.conversation_id = "test-conv-11"

    parameters_schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "A person's name"},
            "age": {"type": "integer", "description": "Age in years"},
        },
        "required": ["name"],
    }

    save_result = await save_script_tool(
        tool_context,
        name="greet",
        description="Greet someone",
        code="f'Hello, {name}!'",
        parameters_schema=parameters_schema,
    )

    assert isinstance(save_result.data, dict)
    assert save_result.data["parameters_schema"] == parameters_schema

    list_result = await list_scripts_tool(tool_context)
    assert isinstance(list_result.data, dict)
    assert list_result.data["scripts"][0]["parameters_schema"] == parameters_schema

    get_result = await get_script_tool(tool_context, name="greet")
    assert isinstance(get_result.data, dict)
    assert get_result.data["parameters_schema"] == parameters_schema


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "required",
    [
        pytest.param([["nested", "list"]], id="non-string-entry"),
        pytest.param("x", id="not-a-list"),
    ],
)
async def test_save_script_malformed_required_field(
    tool_context: ToolExecutionContext, required: object
) -> None:
    """A malformed required list is rejected and the script is not saved."""
    tool_context.conversation_id = "test-conv-malformed"

    bad_schema = {
        "type": "object",
        "properties": {"x": {"type": "integer"}},
        "required": required,
    }
    save_result = await save_script_tool(
        tool_context,
        name="bad-schema",
        description="Bad schema test",
        code="1",
        parameters_schema=bad_schema,
    )
    assert isinstance(save_result.data, dict)
    assert "error" in save_result.data
    assert "parameters_schema" in save_result.data["error"].lower()

    get_result = await get_script_tool(tool_context, name="bad-schema")
    assert get_result.data == {"error": "Script 'bad-schema' not found"}


@pytest.mark.asyncio
async def test_save_script_with_required_only_schema(
    tool_context: ToolExecutionContext,
) -> None:
    """Schema with 'required' but no 'properties' should still accept those names."""
    tool_context.conversation_id = "test-conv-required-only"

    # Schema declares x as required without listing it in properties
    schema = {"type": "object", "required": ["x"]}
    save_result = await save_script_tool(
        tool_context,
        name="required-only",
        description="Uses x without properties declaration",
        code="x * 2",
        parameters_schema=schema,
    )
    assert isinstance(save_result.data, dict)
    assert "error" not in save_result.data, f"Unexpected save error: {save_result.data}"

    run_result = await execute_script_tool(
        tool_context, name="required-only", parameters={"x": 7}
    )
    assert run_result.data == 14
