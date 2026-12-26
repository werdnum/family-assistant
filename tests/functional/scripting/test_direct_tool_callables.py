"""
Tests for direct tool callable functionality in scripts.

This module tests that tools can be called directly as functions in scripts,
without going through the tools_execute() wrapper.
"""

from typing import Any
from zoneinfo import ZoneInfo

import pytest

from family_assistant.scripting.config import ScriptConfig
from family_assistant.scripting.errors import ScriptExecutionError
from family_assistant.scripting.monty_engine import MontyEngine
from family_assistant.tools.types import ToolDefinition, ToolExecutionContext

from .test_tools_api import MockToolsProvider

# Script prelude: name_error(call) runs call() and returns the NameError message if
# the name it calls was never injected into the script, or None if the call ran.
_NAME_ERROR_PROBE = """
def name_error(call):
    try:
        call()
    except NameError as e:
        return str(e)
    return None
"""


class GreetingMockToolsProvider(MockToolsProvider):
    """The mock echo and add_numbers tools, plus one with an optional parameter."""

    def get_raw_tool_definitions(self) -> list[ToolDefinition]:
        return [
            *super().get_raw_tool_definitions(),
            {
                "type": "function",
                "function": {
                    "name": "greet_user",
                    "description": "Greet a user by name",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "name": {
                                "type": "string",
                                "description": "User's name",
                            },
                            "formal": {
                                "type": "boolean",
                                "description": "Use formal greeting",
                                "default": False,
                            },
                        },
                        "required": ["name"],
                    },
                },
            },
        ]

    async def execute_tool(
        self,
        name: str,
        # ast-grep-ignore: no-dict-any - tool arguments from external LLM tool call
        arguments: dict[str, Any],
        context: ToolExecutionContext,
        call_id: str | None = None,
    ) -> str:
        if name != "greet_user":
            return await super().execute_tool(name, arguments, context, call_id)
        user_name = arguments.get("name", "")
        if arguments.get("formal", False):
            return f"Good day, {user_name}!"
        return f"Hello, {user_name}!"


@pytest.mark.asyncio
async def test_direct_tool_callable(
    tool_context: ToolExecutionContext, caplog: pytest.LogCaptureFixture
) -> None:
    """Test calling tools directly as functions."""
    tools_provider = GreetingMockToolsProvider()

    engine = MontyEngine(
        tools_provider=tools_provider, default_timezone=ZoneInfo("Australia/Sydney")
    )

    # Test script that calls tools directly
    script = """
# Call echo tool directly
result1 = echo(message="Hello, World!")

# Call add_numbers tool directly  
result2 = add_numbers(a=5, b=3)

# Call greet_user with optional parameter
result3 = greet_user(name="Alice", formal=True)

# Store results for verification
results = [result1, result2, result3]
results  # Return the results
"""

    with caplog.at_level("INFO", logger="family_assistant.scripting.monty_engine"):
        result = await engine.evaluate_async(script, execution_context=tool_context)

    # Verify results
    assert result == [
        "Echo: Hello, World!",
        "Result: 8",
        "Good day, Alice!",
    ]
    assert "'greet_user' from Monty (async) with argument keys" in caplog.text
    assert "Alice" not in caplog.text


@pytest.mark.asyncio
async def test_tool_prefix_fallback(tool_context: ToolExecutionContext) -> None:
    """Test that tools can also be called with tool_ prefix."""
    tools_provider = GreetingMockToolsProvider()

    engine = MontyEngine(
        tools_provider=tools_provider, default_timezone=ZoneInfo("Australia/Sydney")
    )

    # Test script that calls tools with tool_ prefix
    script = """
# Call tools using tool_ prefix
result1 = tool_echo(message="Testing prefix")
result2 = tool_add_numbers(a=10, b=20)

# Mix direct and prefixed calls
result3 = echo(message="Direct call")
result4 = tool_greet_user(name="Bob")

results = [result1, result2, result3, result4]
results  # Return the results
"""

    result = await engine.evaluate_async(script, execution_context=tool_context)

    # Verify results
    assert result == [
        "Echo: Testing prefix",
        "Result: 30",
        "Echo: Direct call",
        "Hello, Bob!",
    ]


@pytest.mark.asyncio
async def test_direct_callable_with_security(
    tool_context: ToolExecutionContext,
) -> None:
    """Test that security controls still apply to direct callables."""
    tools_provider = GreetingMockToolsProvider()

    config = ScriptConfig(allowed_tools={"echo"})
    engine = MontyEngine(
        tools_provider=tools_provider,
        config=config,
        default_timezone=ZoneInfo("Australia/Sydney"),
    )

    script = (
        _NAME_ERROR_PROBE
        + """
{
    "allowed": echo(message="Allowed tool"),
    "denied": {
        "add_numbers": name_error(lambda: add_numbers(a=1, b=2)),
        "tool_add_numbers": name_error(lambda: tool_add_numbers(a=1, b=2)),
        "greet_user": name_error(lambda: greet_user(name="Alice")),
    },
    "available": tools_list(),
}
"""
    )

    result = await engine.evaluate_async(script, execution_context=tool_context)

    assert result["allowed"] == "Echo: Allowed tool"
    assert set(result["denied"]) == {"add_numbers", "tool_add_numbers", "greet_user"}
    for name, error in result["denied"].items():
        assert isinstance(error, str) and name in error
    assert result["available"] == [
        {
            "name": "echo",
            "description": "Echo back the input message",
            "parameters": {
                "type": "object",
                "properties": {
                    "message": {
                        "type": "string",
                        "description": "Message to echo",
                    }
                },
                "required": ["message"],
            },
        }
    ]


@pytest.mark.asyncio
async def test_direct_callable_surfaces_tool_parameter_error(
    tool_context: ToolExecutionContext,
) -> None:
    """A parameter error raised by the tool fails the script with the tool's message."""

    class ValidatingMockToolsProvider(GreetingMockToolsProvider):
        async def execute_tool(
            self,
            name: str,
            # ast-grep-ignore: no-dict-any - tool arguments from external LLM tool call
            arguments: dict[str, Any],
            context: ToolExecutionContext,
            call_id: str | None = None,
        ) -> str:
            """Execute a mock tool with validation."""
            if name == "echo":
                if "message" not in arguments:
                    raise ValueError("Required parameter 'message' is missing")
                return f"Echo: {arguments.get('message', '')}"
            return await super().execute_tool(name, arguments, context, call_id)

    tools_provider = ValidatingMockToolsProvider()

    engine = MontyEngine(
        tools_provider=tools_provider, default_timezone=ZoneInfo("Australia/Sydney")
    )

    with pytest.raises(
        ScriptExecutionError,
        match=r"ValueError: Required parameter 'message' is missing",
    ):
        await engine.evaluate_async("echo()", execution_context=tool_context)


@pytest.mark.asyncio
async def test_tools_api_still_works(tool_context: ToolExecutionContext) -> None:
    """Test that the old tools API still works alongside direct callables."""
    tools_provider = GreetingMockToolsProvider()

    engine = MontyEngine(
        tools_provider=tools_provider, default_timezone=ZoneInfo("Australia/Sydney")
    )

    # Test script that uses both old and new APIs
    script = """
# Use old tools API
old_result = tools_execute("echo", message="Old API")

# Use new direct callable
new_result = echo(message="New API")

# Get tool info using old API
tool_info = tools_get("echo")

# List tools using old API
all_tools = tools_list()

results = {
    "old": old_result,
    "new": new_result,
    "info_name": tool_info["name"],
    "tool_count": len(all_tools)
}
results  # Return the results
"""

    result = await engine.evaluate_async(script, execution_context=tool_context)

    # Verify both APIs work
    assert result["old"] == "Echo: Old API"
    assert result["new"] == "Echo: New API"
    assert result["info_name"] == "echo"
    assert result["tool_count"] == 3


@pytest.mark.asyncio
async def test_no_tools_when_denied(tool_context: ToolExecutionContext) -> None:
    """Test that no direct callables are created when all tools are denied."""
    tools_provider = GreetingMockToolsProvider()

    config = ScriptConfig(deny_all_tools=True)
    engine = MontyEngine(
        tools_provider=tools_provider,
        config=config,
        default_timezone=ZoneInfo("Australia/Sydney"),
    )

    script = (
        _NAME_ERROR_PROBE
        + """
{
    "echo": name_error(lambda: echo(message="x")),
    "tool_echo": name_error(lambda: tool_echo(message="x")),
    "add_numbers": name_error(lambda: add_numbers(a=1, b=2)),
    "tool_add_numbers": name_error(lambda: tool_add_numbers(a=1, b=2)),
    "tools": tools_list(),
}
"""
    )

    result = await engine.evaluate_async(script, execution_context=tool_context)

    assert result["tools"] == []
    for name in ("echo", "tool_echo", "add_numbers", "tool_add_numbers"):
        error = result[name]
        assert isinstance(error, str) and name in error


class _InScriptProbeToolsProvider:
    """Tools provider whose single tool records context.in_script when called."""

    def __init__(self) -> None:
        self.in_script_seen: bool | None = None

    async def get_tool_definitions(self) -> list[ToolDefinition]:
        return self.get_raw_tool_definitions()

    def get_raw_tool_definitions(self) -> list[ToolDefinition]:
        return [
            {
                "type": "function",
                "function": {
                    "name": "probe",
                    "description": "Record whether the execution context is in-script",
                    "parameters": {"type": "object", "properties": {}, "required": []},
                },
            }
        ]

    async def execute_tool(
        self,
        name: str,
        # ast-grep-ignore: no-dict-any - tool arguments from external LLM tool call
        arguments: dict[str, Any],
        context: ToolExecutionContext,
        call_id: str | None = None,
    ) -> str:
        _ = (name, arguments, call_id)
        self.in_script_seen = context.in_script
        return "ok"

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_engine_marks_context_in_script(
    tool_context: ToolExecutionContext,
) -> None:
    """MontyEngine.evaluate_async marks the context in_script for every caller.

    The marking lives in the single script entry point, so both the execute_script
    tool and scheduled automation scripts (which build MontyEngine directly) are
    covered, and context-sensitive tools such as delegate_to_service behave
    synchronously inside scripts.
    """
    tools_provider = _InScriptProbeToolsProvider()

    assert tool_context.in_script is False

    engine = MontyEngine(
        tools_provider=tools_provider, default_timezone=ZoneInfo("UTC")
    )
    await engine.evaluate_async("probe()", execution_context=tool_context)

    assert tools_provider.in_script_seen is True
