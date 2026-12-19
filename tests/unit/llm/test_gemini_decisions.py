"""Gemini Decisions API HTTP contract, multimodal input, and error handling."""

from __future__ import annotations

import json
import uuid

import httpx
import pytest
from prometheus_client import REGISTRY

from family_assistant.llm.call_context import (
    reset_processing_profile,
    set_processing_profile,
)
from family_assistant.llm.decisions import (
    ChoiceQuestion,
    DecisionImage,
    NoulQuestion,
)
from family_assistant.llm.gemini_decisions import (
    GeminiDecisionClient,
    GeminiDecisionError,
)


def _client_answering(
    body: object, *, status: int = 200, model: str = "gemini-decision-2"
) -> GeminiDecisionClient:
    return GeminiDecisionClient(
        api_key="test-gemini-key",
        model=model,
        timeout_seconds=1,
        transport=httpx.MockTransport(lambda _: httpx.Response(status, json=body)),
    )


async def test_request_body_serializes_state_and_typed_questions() -> None:
    captured: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            json={
                "answers": {
                    "followup": {"type": "noul", "noul": 0.8, "confidence": 0.8},
                    "tier": {
                        "type": "choice",
                        "choice": "deep",
                        "probabilities": {"standard": 0.1, "deep": 0.9},
                        "confidence": 0.9,
                    },
                    "plain": {"type": "noul", "noul": 0.3, "confidence": 0.7},
                },
                "usage": {
                    "total_input_tokens": 88,
                    "total_output_tokens": 0,
                    "total_tokens": 88,
                },
            },
        )

    client = GeminiDecisionClient(
        api_key="test-gemini-key",
        model="gemini-decision-2",
        timeout_seconds=1,
        transport=httpx.MockTransport(respond),
    )
    try:
        answers = await client.ask(
            {"request": "Explain more"},
            {
                "followup": NoulQuestion(
                    "Continues?",
                    true_criteria="Same topic",
                    false_criteria="Other topic",
                ),
                "tier": ChoiceQuestion(
                    {"routing_guidance": "Use deep", "question": "Which tier?"},
                    options={"standard": None, "deep": "Complex"},
                ),
                "plain": NoulQuestion("Simple check?"),
            },
        )
    finally:
        await client.close()

    assert len(captured) == 1
    assert captured[0].method == "POST"
    assert captured[0].url.path == "/v1beta/decisions"
    assert captured[0].headers["x-goog-api-key"] == "test-gemini-key"
    assert json.loads(captured[0].content) == {
        "model": "gemini-decision-2",
        "input": json.dumps({"request": "Explain more"}),
        "questions": {
            "followup": {
                "type": "noul",
                "instructions": "Continues?",
                "criteria": {
                    "true_description": "Same topic",
                    "false_description": "Other topic",
                },
            },
            "tier": {
                "type": "choice",
                "instructions": json.dumps({
                    "routing_guidance": "Use deep",
                    "question": "Which tier?",
                }),
                "criteria": {"standard": "", "deep": "Complex"},
            },
            "plain": {
                "type": "noul",
                "instructions": "Simple check?",
            },
        },
    }
    assert answers.model == "gemini-decision-2"
    assert answers.nouls == {"followup": 0.8, "plain": 0.3}
    assert answers.choices == {"tier": {"standard": 0.1, "deep": 0.9}}
    assert answers.input_tokens == 88
    assert answers.output_tokens == 0


async def test_partial_noul_criteria_omits_unset_description() -> None:
    captured: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            json={"answers": {"q": {"type": "noul", "noul": 0.9, "confidence": 0.9}}},
        )

    client = GeminiDecisionClient(
        api_key="test-gemini-key",
        model="gemini-decision-2",
        timeout_seconds=1,
        transport=httpx.MockTransport(respond),
    )
    try:
        await client.ask(
            "The garage door is open.",
            {"q": NoulQuestion("Needs action?", true_criteria="Act soon")},
        )
    finally:
        await client.close()

    assert json.loads(captured[0].content)["questions"]["q"] == {
        "type": "noul",
        "instructions": "Needs action?",
        "criteria": {"true_description": "Act soon"},
    }


async def test_images_in_mapping_state_interleave_as_content_blocks() -> None:
    captured: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            json={"answers": {"q": {"type": "noul", "noul": 0.75, "confidence": 0.75}}},
        )

    client = GeminiDecisionClient(
        api_key="test-gemini-key",
        model="gemini-decision-2",
        timeout_seconds=1,
        transport=httpx.MockTransport(respond),
    )
    try:
        await client.ask(
            {"frame": "ref-1"},
            {"q": NoulQuestion("Is there a person in `frame`?")},
            images={"ref-1": DecisionImage(b"jpeg", "jpeg", resolution="low")},
        )
    finally:
        await client.close()

    assert json.loads(captured[0].content)["input"] == [
        {"type": "text", "text": '{"frame": '},
        {
            "type": "image",
            "data": "anBlZw==",
            "mime_type": "image/jpeg",
            "resolution": "low",
        },
        {"type": "text", "text": "}"},
    ]


async def test_images_in_string_state_and_unreferenced_images_are_sent() -> None:
    captured: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            json={"answers": {"q": {"type": "noul", "noul": 0.5, "confidence": 0.5}}},
        )

    client = GeminiDecisionClient(
        api_key="test-gemini-key",
        model="gemini-decision-2",
        timeout_seconds=1,
        transport=httpx.MockTransport(respond),
    )
    try:
        await client.ask(
            "Photo: ref-a",
            {"q": NoulQuestion("Matches?")},
            images={
                "ref-a": DecisionImage(b"img-a", "png"),
                "extra": DecisionImage(b"img-b", "jpeg"),
            },
        )
    finally:
        await client.close()

    assert json.loads(captured[0].content)["input"] == [
        {"type": "text", "text": "Photo: "},
        {"type": "image", "data": "aW1nLWE=", "mime_type": "image/png"},
        {"type": "text", "text": "\nextra: "},
        {"type": "image", "data": "aW1nLWI=", "mime_type": "image/jpeg"},
    ]


async def test_empty_text_input_raises_without_calling_api() -> None:
    calls = 0

    def respond(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={})

    client = GeminiDecisionClient(
        api_key="test-gemini-key",
        model="gemini-decision-2",
        timeout_seconds=1,
        transport=httpx.MockTransport(respond),
    )
    try:
        with pytest.raises(GeminiDecisionError, match="empty"):
            await client.ask("", {"q": NoulQuestion("Is it?")})
    finally:
        await client.close()

    assert calls == 0


@pytest.mark.parametrize("status", [400, 429, 500])
async def test_http_failure_raises_without_retrying(status: int) -> None:
    calls = 0

    def respond(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            status,
            json={"error": {"code": "safety", "message": "request failed"}},
        )

    client = GeminiDecisionClient(
        api_key="test-gemini-key",
        model="gemini-decision-2",
        timeout_seconds=1,
        transport=httpx.MockTransport(respond),
    )
    try:
        with pytest.raises(
            GeminiDecisionError, match="Gemini Decisions request failed"
        ):
            await client.ask("state", {"q": NoulQuestion("Relevant?")})
    finally:
        await client.close()

    assert calls == 1


async def test_prompt_feedback_block_raises_gemini_decision_error() -> None:
    client = _client_answering({
        "answers": {},
        "prompt_feedback": {
            "block_reason": "safety",
            "block_reason_message": "harmful content",
        },
    })
    try:
        with pytest.raises(GeminiDecisionError, match="blocked the prompt"):
            await client.ask("state", {"q": NoulQuestion("Relevant?")})
    finally:
        await client.close()


@pytest.mark.parametrize(
    ("body", "message"),
    [({}, "no answers"), ({"answers": {}}, "no answer for 'q'")],
)
async def test_missing_answer_raises_gemini_decision_error(
    body: dict[str, object], message: str
) -> None:
    client = _client_answering(body)
    try:
        with pytest.raises(GeminiDecisionError, match=message):
            await client.ask("state", {"q": NoulQuestion("Relevant?")})
    finally:
        await client.close()


async def test_mismatched_answer_type_is_refused() -> None:
    client = _client_answering({
        "answers": {
            "q": {
                "type": "choice",
                "choice": "a",
                "probabilities": {"a": 1.0},
                "confidence": 1.0,
            }
        }
    })
    try:
        with pytest.raises(GeminiDecisionError, match="noul question 'q'"):
            await client.ask("state", {"q": NoulQuestion("Relevant?")})
    finally:
        await client.close()


@pytest.mark.parametrize("value", [2.0, -0.1])
async def test_out_of_range_noul_probability_is_refused(value: float) -> None:
    client = _client_answering({
        "answers": {"q": {"type": "noul", "noul": value, "confidence": 1.0}}
    })
    try:
        with pytest.raises(GeminiDecisionError, match="not a probability"):
            await client.ask("state", {"q": NoulQuestion("Is it?")})
    finally:
        await client.close()


@pytest.mark.parametrize(
    "probabilities",
    [{"a": 1.0}, {"a": 0.5, "b": 0.3, "c": 0.2}, {"a": 0.5, "z": 0.5}],
)
async def test_choice_answer_not_covering_offered_options_is_refused(
    probabilities: dict[str, float],
) -> None:
    client = _client_answering({
        "answers": {
            "q": {
                "type": "choice",
                "choice": next(iter(probabilities)),
                "probabilities": probabilities,
                "confidence": 0.5,
            }
        }
    })
    try:
        with pytest.raises(GeminiDecisionError, match="offered options"):
            await client.ask(
                "state", {"q": ChoiceQuestion("Which?", options={"a": None, "b": None})}
            )
    finally:
        await client.close()


def _sample(name: str, labels: dict[str, str]) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


async def test_call_and_error_metrics_recorded_under_google_provider() -> None:
    profile = f"gemini_decision_profile_{uuid.uuid4().hex[:8]}"
    ok_client = _client_answering({
        "answers": {"q": {"type": "noul", "noul": 0.6, "confidence": 0.6}},
        "usage": {
            "total_input_tokens": 150,
            "total_output_tokens": 0,
            "total_tokens": 150,
        },
    })
    err_client = _client_answering({}, status=429)
    token = set_processing_profile(profile)
    try:
        await ok_client.ask("state", {"q": NoulQuestion("Is it?")})
        with pytest.raises(GeminiDecisionError):
            await err_client.ask("state", {"q": NoulQuestion("Is it?")})
    finally:
        reset_processing_profile(token)
        await ok_client.close()
        await err_client.close()

    base_labels = {
        "profile": profile,
        "tier": "none",
        "provider": "google",
        "model": "gemini-decision-2",
        "resolved_model": "gemini-decision-2",
        "operation": "classify",
        "service_tier": "standard",
    }
    assert (
        _sample(
            "family_assistant_llm_calls_total",
            {**base_labels, "outcome": "success", "error_type": ""},
        )
        == 1
    )
    assert (
        _sample(
            "family_assistant_llm_tokens_total",
            {**base_labels, "kind": "input_uncached"},
        )
        == 150
    )
    assert (
        _sample(
            "family_assistant_llm_calls_total",
            {
                **base_labels,
                "outcome": "error",
                "error_type": "GeminiDecisionError",
            },
        )
        == 1
    )
