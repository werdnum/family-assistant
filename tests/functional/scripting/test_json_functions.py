"""Test JSON functions in scripting engines."""

import logging

import pytest

from family_assistant.scripting.errors import ScriptExecutionError


class TestJSONFunctions:
    """Test JSON encode/decode functions in both engines."""

    @pytest.mark.asyncio
    async def test_json_encode_decode(self, engine_class: type) -> None:
        """Test that json_encode and json_decode work correctly."""
        engine = engine_class()

        script = """
data = {"name": "Alice", "age": 30, "items": [1, 2, 3]}
encoded = json_encode(data)
encoded
"""
        result = await engine.evaluate_async(script)
        assert result == '{"name": "Alice", "age": 30, "items": [1, 2, 3]}'

        script2 = """
json_str = '{"name": "Bob", "count": 42, "tags": ["python", "monty"]}'
decoded = json_decode(json_str)
decoded["name"] + " has " + str(decoded["count"]) + " items"
"""
        result2 = await engine.evaluate_async(script2)
        assert result2 == "Bob has 42 items"

    @pytest.mark.asyncio
    async def test_json_roundtrip(self, engine_class: type) -> None:
        """Test encoding and then decoding preserves data."""
        engine = engine_class()

        script = """
original = {
    "string": "hello",
    "number": 123,
    "float": 45.67,
    "bool": True,
    "null": None,
    "list": [1, 2, 3],
    "nested": {"a": 1, "b": 2}
}
encoded = json_encode(original)
decoded = json_decode(encoded)

tests = [
    decoded["string"] == "hello",
    decoded["number"] == 123,
    decoded["float"] == 45.67,
    decoded["bool"] == True,
    decoded["null"] == None,
    decoded["list"] == [1, 2, 3],
    decoded["nested"]["a"] == 1,
    decoded["nested"]["b"] == 2
]
all(tests)
"""
        result = await engine.evaluate_async(script)
        assert result is True

    @pytest.mark.asyncio
    async def test_json_decode_error_handling(self, engine_class: type) -> None:
        """Test that json_decode surfaces a JSONDecodeError for invalid JSON."""
        engine = engine_class()

        script = """
json_decode("not valid json")
"""
        with pytest.raises(ScriptExecutionError, match="JSONDecodeError"):
            await engine.evaluate_async(script)

    @pytest.mark.asyncio
    async def test_json_decode_error_quotes_the_input(self, engine_class: type) -> None:
        """A decode error shows what the script was given, such as a tool's error string."""
        engine = engine_class()

        script = """
json_decode("Error: Home Assistant API error - 502 Bad Gateway")
"""
        with pytest.raises(
            ScriptExecutionError,
            match=r"input starts 'Error: Home Assistant API error - 502 Bad Gateway'",
        ):
            await engine.evaluate_async(script)

    @pytest.mark.asyncio
    async def test_json_decode_error_is_catchable(self, engine_class: type) -> None:
        """Scripts can still catch a failed decode as a ValueError."""
        engine = engine_class()

        script = """
try:
    json_decode("Error: Home Assistant API error")
    outcome = "decoded"
except ValueError:
    outcome = "caught"
outcome
"""
        assert await engine.evaluate_async(script) == "caught"

    @pytest.mark.asyncio
    async def test_caught_decode_error_is_not_logged_as_host_failure(
        self, engine_class: type, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A script that guards its own json_decode leaves nothing in the error log."""
        engine = engine_class()

        script = """
try:
    json_decode("Error: Home Assistant API error - 502 Bad Gateway")
    outcome = "decoded"
except ValueError:
    outcome = "caught"
outcome
"""
        with caplog.at_level(logging.ERROR):
            assert await engine.evaluate_async(script) == "caught"
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    @pytest.mark.asyncio
    async def test_json_decode_already_decoded_dict(self, engine_class: type) -> None:
        """Test that json_decode passes through dicts unchanged."""
        engine = engine_class()

        script = """
data = {"name": "Alice", "age": 30}
result = json_decode(data)
result["name"] + " is " + str(result["age"])
"""
        result = await engine.evaluate_async(script)
        assert result == "Alice is 30"

    @pytest.mark.asyncio
    async def test_json_decode_already_decoded_list(self, engine_class: type) -> None:
        """Test that json_decode passes through lists unchanged."""
        engine = engine_class()

        script = """
data = [1, 2, 3]
result = json_decode(data)
result
"""
        result = await engine.evaluate_async(script)
        assert result == [1, 2, 3]

    @pytest.mark.asyncio
    async def test_json_decode_primitives(self, engine_class: type) -> None:
        """Test that json_decode passes through int, float, bool, None."""
        engine = engine_class()

        script = """
results = [
    json_decode(42),
    json_decode(3.14),
    json_decode(True),
    json_decode(False),
    json_decode(None),
]
results
"""
        result = await engine.evaluate_async(script)
        assert result == [42, 3.14, True, False, None]

    @pytest.mark.asyncio
    async def test_json_with_tools_mock(self, engine_class: type) -> None:
        """Test using JSON functions with mock tool results."""
        engine = engine_class()

        script = """
def process_search_results():
    mock_result = '[{"id": 1, "title": "Note 1"}, {"id": 2, "title": "Note 2"}]'
    notes = json_decode(mock_result)
    titles = []
    for note in notes:
        titles.append(note["title"])
    return titles

process_search_results()
"""
        result = await engine.evaluate_async(script)
        assert result == ["Note 1", "Note 2"]
