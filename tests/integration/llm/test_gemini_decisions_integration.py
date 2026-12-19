"""Replayed integration tests for Google's Gemini Decisions API.

The unit tests assert the request ``GeminiDecisionClient`` intends to send and
parse canned answers; these record what the real ``/v1beta/decisions`` endpoint
accepts and returns for the application's decision tasks: typed questions, turn
relevance, Auto tier routing, and image judging.

Recording needs ``GEMINI_API_KEY``; replay does not, and the cassette holds no
``x-goog-api-key`` header (see ``vcr_config``'s ``filter_headers``).
"""

from __future__ import annotations

import io
import os

import pytest
from PIL import Image

from family_assistant.config_models import DEFAULT_DECISION_MODELS
from family_assistant.llm.decisions import (
    ChoiceQuestion,
    DecisionImage,
    NoulQuestion,
)
from family_assistant.llm.gemini_decisions import GeminiDecisionClient
from family_assistant.llm.messages import AssistantMessage, UserMessage
from family_assistant.llm.model_routing import DecisionModelRouter
from family_assistant.llm.model_selection import ModelTierEligibility, ModelTierOption
from family_assistant.processing.history_relevance import DecisionTurnRelevance

from .vcr_helpers import sanitize_response

GEMINI_DECISION_MODEL = DEFAULT_DECISION_MODELS["google"]
TIMEOUT_SECONDS = 30.0

ELIGIBILITY = ModelTierEligibility(
    default_tier="standard",
    selectable=(
        ModelTierOption(
            id="standard",
            label="Standard",
            description="Everyday requests: lookups, reminders, short answers.",
        ),
        ModelTierOption(
            id="deep",
            label="Deep",
            description="Multi-step reasoning, planning, careful judgement calls.",
        ),
    ),
    auto=frozenset({"standard", "deep"}),
)


def _client() -> GeminiDecisionClient:
    return GeminiDecisionClient(
        api_key=os.getenv("GEMINI_API_KEY") or "test-gemini-key",
        model=GEMINI_DECISION_MODEL,
        timeout_seconds=TIMEOUT_SECONDS,
    )


def _solid_red_jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (320, 320), color=(220, 20, 20)).save(buf, format="JPEG")
    return buf.getvalue()


@pytest.mark.no_db
@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.llm_integration
@pytest.mark.vcr(before_record_response=sanitize_response)
async def test_gemini_decisions_answers_typed_questions() -> None:
    client = _client()
    try:
        answers = await client.ask(
            {"message": "The washing machine is leaking all over the laundry floor."},
            {
                "urgent": NoulQuestion(
                    instructions="The message describes something needing prompt action",
                    true_criteria="Damage is happening or imminent.",
                    false_criteria="Nothing needs doing soon.",
                ),
                "category": ChoiceQuestion(
                    instructions="Which part of household life is this about?",
                    options={
                        "home_maintenance": "Repairs, appliances, the house itself",
                        "finance": "Money, bills, budgets",
                        "health": "Illness, appointments, medication",
                    },
                ),
            },
        )
    finally:
        await client.close()

    assert answers.model == GEMINI_DECISION_MODEL
    assert answers.nouls["urgent"] > 0.5
    category = answers.choices["category"]
    assert set(category) == {"home_maintenance", "finance", "health"}
    assert max(category, key=lambda option: category[option]) == "home_maintenance"
    assert sum(category.values()) == pytest.approx(1.0, abs=0.02)
    assert answers.output_tokens == 0


@pytest.mark.no_db
@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.llm_integration
@pytest.mark.vcr(before_record_response=sanitize_response)
async def test_gemini_decisions_ranks_the_turn_a_follow_up_continues() -> None:
    client = _client()
    relevance = DecisionTurnRelevance(
        client, mode="active", threshold=0.5, timeout_seconds=TIMEOUT_SECONDS
    )
    try:
        outcome = await relevance.assess(
            request="And what did the second plumber quote for the hot water system?",
            turns=[
                (
                    "plumbers",
                    "Can you find me two plumber quotes for replacing the hot water system?",
                    "Bayside Plumbing quoted $2,400 and Rapid Pipes quoted $2,150, "
                    "both including installation.",
                ),
                (
                    "weather",
                    "What's the weather this weekend?",
                    "Saturday is sunny and 24 degrees; Sunday has showers.",
                ),
            ],
        )
    finally:
        await client.close()

    assert outcome.outcome == "decided"
    assert outcome.active
    assert outcome.probabilities["plumbers"] > outcome.probabilities["weather"]
    assert outcome.relevant_keys == frozenset({"plumbers"})


@pytest.mark.no_db
@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.llm_integration
@pytest.mark.vcr(before_record_response=sanitize_response)
async def test_gemini_decisions_chooses_an_auto_tier() -> None:
    client = _client()
    router = DecisionModelRouter(
        client, timeout_seconds=TIMEOUT_SECONDS, history_messages=6
    )
    try:
        decision = await router.route(
            eligibility=ELIGIBILITY,
            guidance="Use deep for anything that needs a plan weighed across "
            "several constraints; standard for everything else.",
            history=[
                UserMessage(content="We're thinking about refinancing."),
                AssistantMessage(content="Happy to help think it through."),
            ],
            request_text=(
                "Compare keeping our 6.1% fixed loan against refinancing to a "
                "5.4% variable with a $3,000 break fee, given we might sell in "
                "three years, and recommend one."
            ),
            attachment_summary=[],
        )
    finally:
        await client.close()

    assert decision.outcome == "decided"
    assert decision.probabilities is not None
    assert set(decision.probabilities) == {"standard", "deep"}
    assert decision.tier == "deep"


@pytest.mark.no_db
@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.llm_integration
@pytest.mark.vcr(before_record_response=sanitize_response)
async def test_gemini_decisions_judges_an_image_in_state() -> None:
    client = _client()
    jpeg_bytes = _solid_red_jpeg()
    try:
        answers = await client.ask(
            {"frame": "camera-frame-1"},
            {
                "is_red": NoulQuestion(
                    "Look at the image `frame`. Is the image predominantly red?"
                ),
                "is_blue": NoulQuestion(
                    "Look at the image `frame`. Is the image predominantly blue?"
                ),
            },
            images={
                "camera-frame-1": DecisionImage(jpeg_bytes, "jpeg", resolution="low")
            },
        )
    finally:
        await client.close()

    assert answers.nouls["is_red"] > 0.5
    assert answers.nouls["is_blue"] < 0.5
