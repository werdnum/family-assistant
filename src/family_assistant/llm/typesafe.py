"""A client for TypeSafe's Jev decision model.

Jev answers typed questions about one ``state`` in a single request: a ``noul``
question returns the probability of yes, a ``choice`` question a probability per
option. It has no tools and its answers are schema-constrained, so whatever the
state contains can only move probabilities between the answers the caller
offered. See https://docs.typesafe.ai/api.

The client never retries: its callers have a deterministic fallback for a failed
or slow answer, and a retry would only spend the latency budget that fallback
exists to protect.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from typing import TYPE_CHECKING, Literal

import httpx

from family_assistant.llm.decisions import (
    ChoiceQuestion,
    DecisionAnswers,
    DecisionImage,
    DecisionModelError,
    NoulQuestion,
    record_decision_call,
    validate_probability,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

logger = logging.getLogger(__name__)

TYPESAFE_BASE_URL = "https://api.typesafe.ai"
IMAGES_HEADER = "TypeSafe-Danger-Zone-Images"


class TypeSafeError(DecisionModelError):
    """Jev did not return a usable answer: an HTTP error, a timeout or a bad body."""


def _question_to_json(question: NoulQuestion | ChoiceQuestion) -> dict[str, object]:
    if isinstance(question, NoulQuestion):
        payload: dict[str, object] = {
            "type": "noul",
            "instructions": question.instructions,
        }
        if question.true_criteria is not None or question.false_criteria is not None:
            payload["criteria"] = {
                "true": question.true_criteria,
                "false": question.false_criteria,
            }
        return payload
    return {
        "type": "choice",
        "instructions": question.instructions,
        "criteria": dict(question.options),
    }


def _image_to_json(image: DecisionImage) -> dict[str, object]:
    return {
        "type": "image",
        "format": image.format,
        "data_base64": base64.b64encode(image.data).decode("ascii"),
    }


class JevClient:
    """Calls ``POST /v1/systemone`` and implements :class:`DecisionModelClient`."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        timeout_seconds: float,
        base_url: str = TYPESAFE_BASE_URL,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._model = model
        self._client = httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout_seconds,
            transport=transport,
        )

    @property
    def provider(self) -> str:
        return "typesafe"

    @property
    def model(self) -> str:
        return self._model

    async def close(self) -> None:
        await self._client.aclose()

    async def ask(
        self,
        state: str | Mapping[str, object],
        questions: Mapping[str, NoulQuestion | ChoiceQuestion],
        *,
        images: Mapping[str, DecisionImage] | None = None,
    ) -> DecisionAnswers:
        """Evaluate *questions* against *state*. Raises :class:`TypeSafeError`.

        *images* are sent as assets under TypeSafe's experimental image
        input, which the request opts into only when there are any.

        Every call is counted in the LLM call and token metrics under the
        current attribution, like any provider call, whether it answers, fails
        or is abandoned by its caller's timeout.
        """
        started = time.monotonic()
        try:
            answers = await self._ask(state, questions, images or {})
        except TypeSafeError as error:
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
        body: dict[str, object] = {
            "model": self._model,
            "state": state,
            "questions": {
                key: _question_to_json(question) for key, question in questions.items()
            },
        }
        headers: dict[str, str] = {}
        if images:
            body["assets"] = {
                key: _image_to_json(image) for key, image in images.items()
            }
            headers[IMAGES_HEADER] = "true"
        try:
            response = await self._client.post(
                "/v1/systemone", json=body, headers=headers
            )
            response.raise_for_status()
            parsed = response.json()
        except (httpx.HTTPError, ValueError) as error:
            raise TypeSafeError(f"Jev request failed: {error}") from error
        return _parse_answers(parsed, questions)


def _parse_answers(
    body: object, questions: Mapping[str, NoulQuestion | ChoiceQuestion]
) -> DecisionAnswers:
    if not isinstance(body, dict) or not isinstance(body.get("answers"), dict):
        raise TypeSafeError(f"Jev returned no answers: {body!r}")
    answers: dict[str, object] = body["answers"]
    nouls: dict[str, float] = {}
    choices: dict[str, dict[str, float]] = {}
    for key, question in questions.items():
        answer = answers.get(key)
        if not isinstance(answer, dict):
            raise TypeSafeError(f"Jev returned no answer for {key!r}")
        kind: Literal["noul", "choice"] = (
            "noul" if isinstance(question, NoulQuestion) else "choice"
        )
        if kind == "noul":
            nouls[key] = validate_probability(
                answer.get("noul"), key, error_cls=TypeSafeError, label="Jev"
            )
        else:
            assert isinstance(question, ChoiceQuestion)
            probabilities = answer.get("probabilities")
            if not isinstance(probabilities, dict):
                raise TypeSafeError(f"Jev answer for {key!r} has no distribution")
            distribution = {
                str(option): validate_probability(
                    value, key, error_cls=TypeSafeError, label="Jev"
                )
                for option, value in probabilities.items()
            }
            # The API answers with every offered option and nothing else; any
            # other answer is broken, and a caller must not act on a label it
            # never offered or miss one it did.
            if set(distribution) != set(question.options):
                raise TypeSafeError(
                    f"Jev answer for {key!r} does not cover exactly the offered "
                    f"options: {sorted(distribution)}"
                )
            choices[key] = distribution
    usage = body.get("usage")
    input_tokens = usage.get("input_tokens") if isinstance(usage, dict) else None
    output_tokens = usage.get("output_tokens") if isinstance(usage, dict) else None
    return DecisionAnswers(
        model=str(body.get("model", "")),
        nouls=nouls,
        choices=choices,
        input_tokens=input_tokens if isinstance(input_tokens, int) else None,
        output_tokens=output_tokens if isinstance(output_tokens, int) else None,
    )
