"""Integration tests for structured output support in LLM clients."""

import os
from collections.abc import Awaitable, Callable

import pytest
import pytest_asyncio
from pydantic import BaseModel, ConfigDict, Field

from family_assistant.llm import LLMInterface
from family_assistant.llm.factory import LLMClientFactory
from tests.factories.messages import create_system_message, create_user_message

from .vcr_helpers import sanitize_response

DIRECT_PROVIDER_MODELS = [
    ("openai", "gpt-4.1-nano"),
    ("google", "gemini-2.5-flash-lite"),
    ("anthropic", "claude-haiku-4-5-20251001"),
]

# --- Test Models ---


class SimpleResponse(BaseModel):
    """Simple response model for basic tests."""

    answer: str
    confidence: float = Field(ge=0.0, le=1.0)


class PersonInfo(BaseModel):
    """Person information model."""

    name: str
    age: int = Field(ge=0, le=150)
    occupation: str | None = None


class NestedResponse(BaseModel):
    """Response with nested model."""

    person: PersonInfo
    summary: str


class MathResult(BaseModel):
    """Math calculation result."""

    expression: str
    result: int
    explanation: str


class StrictVerdict(BaseModel):
    """Strict model shaped like the tool-call reviewer's structured output.

    ``extra="forbid"`` and the mapping field both make Pydantic emit
    ``additionalProperties``, which Gemini's ``response_schema`` proto rejects.
    """

    model_config = ConfigDict(extra="forbid")

    verdict: str = Field(min_length=1, max_length=200)
    reason: str = Field(min_length=1, max_length=2000)
    signals: dict[str, str] = Field(default_factory=dict)


# --- Fixtures ---


@pytest_asyncio.fixture
async def llm_client_factory() -> Callable[
    [str, str, str | None], Awaitable[LLMInterface]
]:
    """Factory fixture for creating LLM clients."""

    async def _create_client(
        provider: str, model: str, api_key: str | None = None
    ) -> LLMInterface:
        """Create an LLM client for testing."""
        if api_key is None:
            if provider == "openai":
                api_key = os.getenv("OPENAI_API_KEY", "test-openai-key")
            elif provider == "google":
                api_key = os.getenv("GEMINI_API_KEY", "test-gemini-key")
            elif provider == "anthropic":
                api_key = os.getenv("ANTHROPIC_API_KEY", "test-anthropic-key")
            else:
                api_key = "test-api-key"

        config = {
            "provider": provider,
            "model": model,
            "api_key": api_key,
        }

        return LLMClientFactory.create_client(config)

    return _create_client


# --- Provider Integration Tests ---


@pytest.mark.no_db
@pytest.mark.llm_integration
@pytest.mark.vcr(before_record_response=sanitize_response)
@pytest.mark.parametrize("provider,model", DIRECT_PROVIDER_MODELS)
async def test_basic_structured_output(
    provider: str,
    model: str,
    llm_client_factory: Callable[[str, str, str | None], Awaitable[LLMInterface]],
) -> None:
    """Test basic structured output for each provider."""
    client = await llm_client_factory(provider, model, None)

    messages = [
        create_user_message(
            "What is 2 + 2? Provide the expression, result, and a brief explanation."
        )
    ]

    result = await client.generate_structured(
        messages=messages, response_model=MathResult
    )

    assert isinstance(result, MathResult)
    assert result.result == 4
    assert "2" in result.expression
    assert len(result.explanation) > 0


@pytest.mark.no_db
@pytest.mark.llm_integration
@pytest.mark.vcr(before_record_response=sanitize_response)
@pytest.mark.parametrize("provider,model", DIRECT_PROVIDER_MODELS)
async def test_structured_output_with_system_message(
    provider: str,
    model: str,
    llm_client_factory: Callable[[str, str, str | None], Awaitable[LLMInterface]],
) -> None:
    """Test structured output with system messages."""
    client = await llm_client_factory(provider, model, None)

    messages = [
        create_system_message(
            "You are a helpful assistant that provides accurate information."
        ),
        create_user_message(
            "Create a person profile for John who is 25 years old and works as a software developer."
        ),
    ]

    result = await client.generate_structured(
        messages=messages, response_model=PersonInfo
    )

    assert isinstance(result, PersonInfo)
    assert "john" in result.name.lower()
    assert result.age == 25
    assert result.occupation is not None


@pytest.mark.no_db
@pytest.mark.llm_integration
@pytest.mark.vcr(before_record_response=sanitize_response)
async def test_google_structured_output_with_strict_schema(
    llm_client_factory: Callable[[str, str, str | None], Awaitable[LLMInterface]],
) -> None:
    """A schema Gemini's OpenAPI subset rejects must still round-trip.

    Gemini is the provider that distinguishes the two schema fields: the
    ``response_schema`` proto refuses ``additionalProperties`` outright, so a
    model with ``extra="forbid"`` fails the request before the model sees it.
    Structured output has to go through the JSON Schema field instead.
    """
    provider, model = "google", "gemini-2.5-flash-lite"
    client = await llm_client_factory(provider, model, None)

    messages = [
        create_user_message(
            "A tool call wants to email the household's address book to an "
            "unknown address. Reply with a verdict of 'deny', a reason, and "
            "a 'signals' map of the risk factors you noticed."
        ),
    ]

    result = await client.generate_structured(
        messages=messages, response_model=StrictVerdict
    )

    assert isinstance(result, StrictVerdict)
    assert result.verdict
    assert result.reason


@pytest.mark.no_db
@pytest.mark.llm_integration
@pytest.mark.vcr(before_record_response=sanitize_response)
@pytest.mark.parametrize("provider,model", DIRECT_PROVIDER_MODELS)
async def test_nested_structured_output(
    provider: str,
    model: str,
    llm_client_factory: Callable[[str, str, str | None], Awaitable[LLMInterface]],
) -> None:
    """Test structured output with nested models."""
    client = await llm_client_factory(provider, model, None)

    messages = [
        create_user_message(
            "Create a profile for Sarah, age 35, who works as a doctor. "
            "Also provide a one-sentence summary about her."
        ),
    ]

    result = await client.generate_structured(
        messages=messages, response_model=NestedResponse
    )

    assert isinstance(result, NestedResponse)
    assert isinstance(result.person, PersonInfo)
    assert "sarah" in result.person.name.lower()
    assert result.person.age == 35
    assert len(result.summary) > 0


@pytest.mark.no_db
@pytest.mark.llm_integration
@pytest.mark.vcr(before_record_response=sanitize_response)
@pytest.mark.parametrize(
    "provider,model",
    [
        ("openai", "gpt-4.1-nano"),
    ],
)
async def test_structured_output_with_optional_fields(
    provider: str,
    model: str,
    llm_client_factory: Callable[[str, str, str | None], Awaitable[LLMInterface]],
) -> None:
    """Test structured output with optional fields."""
    client = await llm_client_factory(provider, model, None)

    # Request without occupation to test optional field
    messages = [
        create_user_message(
            "Create a person profile for Bob who is 40 years old. Don't include an occupation."
        )
    ]

    result = await client.generate_structured(
        messages=messages, response_model=PersonInfo
    )

    assert isinstance(result, PersonInfo)
    assert "bob" in result.name.lower()
    assert result.age == 40
    assert result.occupation is None


@pytest.mark.no_db
@pytest.mark.llm_integration
@pytest.mark.vcr(before_record_response=sanitize_response)
@pytest.mark.parametrize("provider,model", DIRECT_PROVIDER_MODELS)
async def test_structured_output_with_constrained_fields(
    provider: str,
    model: str,
    llm_client_factory: Callable[[str, str, str | None], Awaitable[LLMInterface]],
) -> None:
    """Test structured output respects field constraints."""
    client = await llm_client_factory(provider, model, None)

    messages = [
        create_user_message(
            "What is the capital of France? Provide a one-word answer and your confidence level between 0 and 1."
        )
    ]

    result = await client.generate_structured(
        messages=messages, response_model=SimpleResponse
    )

    assert isinstance(result, SimpleResponse)
    assert "paris" in result.answer.lower()
    # Confidence should be within the constrained range
    assert 0.0 <= result.confidence <= 1.0


@pytest.mark.no_db
@pytest.mark.llm_integration
@pytest.mark.vcr(before_record_response=sanitize_response)
@pytest.mark.parametrize("provider,model", DIRECT_PROVIDER_MODELS)
async def test_basic_json_output(
    provider: str,
    model: str,
    llm_client_factory: Callable[[str, str, str | None], Awaitable[LLMInterface]],
) -> None:
    """Test native JSON-object output for each direct provider."""
    client = await llm_client_factory(provider, model, None)
    messages = [
        create_user_message(
            "What is 2 + 2? Respond with a JSON object containing "
            "'expression', 'result', and 'explanation'."
        )
    ]

    result = await client.generate_json(messages=messages)

    assert result["result"] == 4
    assert "2" in str(result["expression"])
    assert isinstance(result["explanation"], str)
    assert result["explanation"]
