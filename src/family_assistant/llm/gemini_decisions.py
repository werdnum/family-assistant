"""A client for Google's Gemini Decisions API.

Evaluates typed yes/no (``noul``) and multiple-choice (``choice``) questions
over shared text and image input in a single prefill pass with zero output
tokens via ``POST /v1beta/decisions`` through the ``google-genai`` SDK.

The client never retries (``attempts=1``): callers have deterministic fallbacks
for a failed or slow answer, and retrying would spend the latency budget that
fallback protects.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, cast

import httpx
from google.genai import types

from family_assistant.llm.decisions import (
    ChoiceQuestion,
    DecisionAnswers,
    DecisionImage,
    DecisionModelError,
    NoulQuestion,
    record_decision_call,
    validate_probability,
)
from family_assistant.llm.genai_sdk import GEMINI_API_VERSION, new_genai_client

if TYPE_CHECKING:
    from google import genai

logger = logging.getLogger(__name__)

_IMAGE_MIME_TYPES: dict[str, str] = {
    "jpeg": "image/jpeg",
    "png": "image/png",
}


class GeminiDecisionError(DecisionModelError):
    """Gemini Decisions did not return a usable answer."""


def _image_block(image: DecisionImage) -> dict[str, object]:
    block: dict[str, object] = {
        "type": "image",
        "data": base64.b64encode(image.data).decode("ascii"),
        "mime_type": _IMAGE_MIME_TYPES[image.format],
    }
    if image.resolution is not None:
        block["resolution"] = image.resolution
    return block


def _build_input(
    state: str | Mapping[str, object],
    images: Mapping[str, DecisionImage],
) -> str | list[dict[str, object]]:
    is_mapping = not isinstance(state, str)
    text = json.dumps(state) if is_mapping else state
    if not images:
        if not text:
            raise GeminiDecisionError("Gemini Decisions input cannot be empty")
        return text

    # Map each token that can appear in *text* back to its image key. When
    # *state* was a mapping serialized as JSON, a standalone string value like
    # ``{"frame": "<ref>"}`` appears quoted as ``"<ref>"``; matching the quoted
    # form first keeps the surrounding JSON clean while still handling bare
    # keys embedded inside longer strings.
    token_to_key: dict[str, str] = {}
    for key in images:
        if is_mapping:
            token_to_key[json.dumps(key)] = key
        token_to_key[key] = key

    # Longest tokens first so quoted forms win over bare keys and overlapping
    # keys match unambiguously.
    pattern = re.compile(
        "|".join(
            re.escape(token) for token in sorted(token_to_key, key=len, reverse=True)
        )
    )

    blocks: list[dict[str, object]] = []
    referenced: set[str] = set()
    cursor = 0
    for match in pattern.finditer(text):
        prefix = text[cursor : match.start()]
        if prefix:
            blocks.append({"type": "text", "text": prefix})
        image_key = token_to_key[match.group(0)]
        referenced.add(image_key)
        blocks.append(_image_block(images[image_key]))
        cursor = match.end()

    suffix = text[cursor:]
    if suffix:
        blocks.append({"type": "text", "text": suffix})

    for key, image in images.items():
        if key not in referenced:
            if blocks:
                blocks.append({"type": "text", "text": f"\n{key}: "})
            blocks.append(_image_block(image))

    return blocks


def _build_questions(
    questions: Mapping[str, NoulQuestion | ChoiceQuestion],
) -> dict[str, dict[str, object]]:
    built: dict[str, dict[str, object]] = {}
    for key, question in questions.items():
        if isinstance(question, NoulQuestion):
            entry: dict[str, object] = {
                "type": "noul",
                "instructions": question.instructions,
            }
            criteria: dict[str, str] = {}
            if question.true_criteria is not None:
                criteria["true_description"] = question.true_criteria
            if question.false_criteria is not None:
                criteria["false_description"] = question.false_criteria
            if criteria:
                entry["criteria"] = criteria
            built[key] = entry
        else:
            instructions = (
                question.instructions
                if isinstance(question.instructions, str)
                else json.dumps(question.instructions)
            )
            built[key] = {
                "type": "choice",
                "instructions": instructions,
                "criteria": {
                    str(option): "" if rubric is None else rubric
                    for option, rubric in question.options.items()
                },
            }
    return built


class GeminiDecisionClient:
    """Calls Gemini ``POST /v1beta/decisions`` and implements :class:`DecisionModelClient`."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        timeout_seconds: float,
        base_url: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._model = model
        self._owned_http_client = (
            httpx.AsyncClient(transport=transport, timeout=timeout_seconds)
            if transport is not None
            else None
        )
        http_options = types.HttpOptions(
            api_version=GEMINI_API_VERSION,
            base_url=base_url,
            timeout=max(1, round(timeout_seconds * 1000)),
            retry_options=types.HttpRetryOptions(attempts=1),
            httpx_async_client=self._owned_http_client,
        )
        self._client: genai.Client = new_genai_client(
            api_key=api_key,
            http_options=http_options,
        )

    @property
    def provider(self) -> str:
        return "google"

    @property
    def model(self) -> str:
        return self._model

    async def close(self) -> None:
        await self._client.aio.aclose()
        if self._owned_http_client is not None:
            await self._owned_http_client.aclose()

    async def ask(
        self,
        state: str | Mapping[str, object],
        questions: Mapping[str, NoulQuestion | ChoiceQuestion],
        *,
        images: Mapping[str, DecisionImage] | None = None,
    ) -> DecisionAnswers:
        """Evaluate *questions* against *state*. Raises :class:`GeminiDecisionError`."""
        started = time.monotonic()
        try:
            answers = await self._ask(state, questions, images or {})
        except GeminiDecisionError as error:
            record_decision_call(
                provider=self.provider,
                model=self._model,
                started=started,
                outcome="error",
                error_type=type(error).__name__,
                answers=None,
            )
            raise
        except asyncio.CancelledError:
            record_decision_call(
                provider=self.provider,
                model=self._model,
                started=started,
                outcome="cancelled",
                error_type=None,
                answers=None,
            )
            raise
        record_decision_call(
            provider=self.provider,
            model=self._model,
            started=started,
            outcome="success",
            error_type=None,
            answers=answers,
        )
        return answers

    async def _ask(
        self,
        state: str | Mapping[str, object],
        questions: Mapping[str, NoulQuestion | ChoiceQuestion],
        images: Mapping[str, DecisionImage],
    ) -> DecisionAnswers:
        decision_input = _build_input(state, images)
        decision_questions = _build_questions(questions)
        try:
            response = await self._client.aio.decisions.create(
                model=self._model,
                input=cast("Any", decision_input),
                questions=cast("Any", decision_questions),
            )
        except Exception as error:
            raise GeminiDecisionError(
                f"Gemini Decisions request failed: {error}"
            ) from error
        return _parse_response(response, questions, model=self._model)


def _parse_response(
    response: object,
    questions: Mapping[str, NoulQuestion | ChoiceQuestion],
    *,
    model: str,
) -> DecisionAnswers:
    prompt_feedback = getattr(response, "prompt_feedback", None)
    block_reason = getattr(prompt_feedback, "block_reason", None)
    if block_reason:
        block_message = getattr(prompt_feedback, "block_reason_message", None)
        detail = f": {block_message}" if block_message else ""
        raise GeminiDecisionError(
            f"Gemini Decisions blocked the prompt ({block_reason}){detail}"
        )

    raw_answers = getattr(response, "answers", None)
    if not isinstance(raw_answers, Mapping):
        raise GeminiDecisionError(f"Gemini Decisions returned no answers: {response!r}")

    nouls: dict[str, float] = {}
    choices: dict[str, dict[str, float]] = {}
    for key, question in questions.items():
        answer = raw_answers.get(key)
        if answer is None:
            raise GeminiDecisionError(
                f"Gemini Decisions returned no answer for {key!r}"
            )
        answer_type = getattr(answer, "type", None)
        if isinstance(question, NoulQuestion):
            if answer_type != "noul":
                raise GeminiDecisionError(
                    f"Gemini Decisions returned {answer_type!r} for noul question {key!r}"
                )
            nouls[key] = validate_probability(
                getattr(answer, "noul", None),
                key,
                error_cls=GeminiDecisionError,
                label="Gemini Decisions",
            )
        else:
            if answer_type != "choice":
                raise GeminiDecisionError(
                    f"Gemini Decisions returned {answer_type!r} for choice question {key!r}"
                )
            probabilities = getattr(answer, "probabilities", None)
            if not isinstance(probabilities, Mapping):
                raise GeminiDecisionError(
                    f"Gemini Decisions answer for {key!r} has no distribution"
                )
            distribution = {
                str(option): validate_probability(
                    value,
                    key,
                    error_cls=GeminiDecisionError,
                    label="Gemini Decisions",
                )
                for option, value in probabilities.items()
            }
            if set(distribution) != set(question.options):
                raise GeminiDecisionError(
                    f"Gemini Decisions answer for {key!r} does not cover exactly the "
                    f"offered options: {sorted(distribution)}"
                )
            choices[key] = distribution

    usage = getattr(response, "usage", None)
    raw_input = getattr(usage, "total_input_tokens", None)
    raw_output = getattr(usage, "total_output_tokens", None)
    input_tokens = (
        raw_input
        if isinstance(raw_input, int) and not isinstance(raw_input, bool)
        else None
    )
    output_tokens = (
        raw_output
        if isinstance(raw_output, int) and not isinstance(raw_output, bool)
        else None
    )
    return DecisionAnswers(
        model=model,
        nouls=nouls,
        choices=choices,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
    )
