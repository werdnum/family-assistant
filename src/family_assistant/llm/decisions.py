"""Provider-neutral interface for calibrated decision models.

Decision models evaluate typed questions (yes/no ``noul`` and multiple-choice
``choice``) against a shared ``state`` in a single forward pass with calibrated
probabilities and no tool calls. Whatever ``state`` contains can only move
probabilities between the answers the caller offered.

Providers (TypeSafe Jev, Gemini Decisions API) implement
:class:`DecisionModelClient` and raise :class:`DecisionModelError` on any
transport, safety, timeout, or schema failure so callers can take their
deterministic fallback without knowing which provider is behind the interface.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol

from family_assistant.observability.metrics import (
    current_call_attribution,
    record_llm_call,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from family_assistant.llm.messages import MessageReasoningInfo

__all__ = [
    "ChoiceQuestion",
    "DecisionAnswers",
    "DecisionImage",
    "DecisionModelClient",
    "DecisionModelError",
    "NoulQuestion",
    "record_decision_call",
    "validate_probability",
]


class DecisionModelError(Exception):
    """A decision model did not return a usable answer."""


@dataclass(frozen=True, slots=True)
class NoulQuestion:
    """A yes/no question; the answer is the probability of yes."""

    instructions: str
    true_criteria: str | None = None
    false_criteria: str | None = None


@dataclass(frozen=True, slots=True)
class ChoiceQuestion:
    """A choice among options, each with an optional rubric."""

    instructions: str | Mapping[str, object]
    options: Mapping[str, str | None]


@dataclass(frozen=True, slots=True)
class DecisionImage:
    """An image the request's state refers to by its key in ``images``.

    Callers embed the key in ``state`` (for example ``{"frame": ref}``) and
    pass ``images={ref: DecisionImage(...)}``. Each provider translates that
    binding into its own wire format (asset substitution for TypeSafe Jev;
    interleaved content blocks for Gemini Decisions).
    """

    data: bytes
    format: Literal["jpeg", "png"]
    resolution: Literal["low", "medium", "high", "ultra_high"] | None = None


@dataclass(frozen=True, slots=True)
class DecisionAnswers:
    """Answers by question key: a probability for a noul, a distribution for a choice."""

    model: str
    nouls: dict[str, float]
    choices: dict[str, dict[str, float]]
    input_tokens: int | None
    output_tokens: int | None = None


class DecisionModelClient(Protocol):
    """Evaluates typed yes/no and choice questions against shared state."""

    @property
    def provider(self) -> str:
        """Provider identifier for metrics and judge attribution (e.g. ``typesafe``, ``google``)."""
        ...

    @property
    def model(self) -> str:
        """Configured model identifier."""
        ...

    async def ask(
        self,
        state: str | Mapping[str, object],
        questions: Mapping[str, NoulQuestion | ChoiceQuestion],
        *,
        images: Mapping[str, DecisionImage] | None = None,
    ) -> DecisionAnswers:
        """Evaluate *questions* against *state*. Raises :class:`DecisionModelError`."""
        ...

    async def close(self) -> None:
        """Release underlying HTTP client resources."""
        ...


def validate_probability(
    value: object,
    key: str,
    *,
    error_cls: type[DecisionModelError] = DecisionModelError,
    label: str = "Decision model",
) -> float:
    """*value* as a probability in ``[0, 1]``, or *error_cls* if it is not one.

    A value outside the 0-1 scale is a broken answer, not an emphatic one, and
    must take the caller's fallback rather than clear any threshold. ``bool``
    is excluded explicitly because it is an ``int`` to Python.
    """
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not math.isfinite(value)
        or not 0.0 <= value <= 1.0
    ):
        raise error_cls(f"{label} answer for {key!r} is not a probability: {value!r}")
    return float(value)


def record_decision_call(
    *,
    provider: str,
    model: str,
    started: float,
    outcome: str,
    error_type: str | None,
    answers: DecisionAnswers | None,
) -> None:
    """Record a decision model call in the shared LLM call and token metrics."""
    usage: MessageReasoningInfo | None = None
    if answers is not None:
        usage = {}
        if answers.input_tokens is not None:
            usage["prompt_tokens"] = answers.input_tokens
        if answers.output_tokens is not None:
            usage["completion_tokens"] = answers.output_tokens
    record_llm_call(
        attribution=current_call_attribution(),
        provider=provider,
        model=model,
        resolved_model=answers.model if answers is not None else None,
        operation="classify",
        outcome=outcome,
        error_type=error_type,
        duration_seconds=time.monotonic() - started,
        time_to_first_output_seconds=None,
        reasoning_info=usage,
    )
