"""Controllable decision model client for unit and functional tests."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from family_assistant.llm.decisions import (
    ChoiceQuestion,
    DecisionAnswers,
    DecisionImage,
    DecisionModelError,
    NoulQuestion,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping


class FakeDecisionModelClient:
    """Implements :class:`DecisionModelClient` for tests.

    Returns an answer (fixed, or computed by ``respond`` from the state or by
    ``respond_to_images`` from the images), fails with ``DecisionModelError``,
    or waits until the caller cancels it.
    """

    def __init__(
        self,
        answers: DecisionAnswers | None = None,
        *,
        provider: str = "typesafe",
        model: str = "jev-test",
        fail: bool = False,
        stall: bool = False,
        respond: Callable[
            [str | Mapping[str, object], Mapping[str, NoulQuestion | ChoiceQuestion]],
            DecisionAnswers,
        ]
        | None = None,
        respond_to_images: Callable[
            [Mapping[str, DecisionImage], Mapping[str, NoulQuestion | ChoiceQuestion]],
            DecisionAnswers,
        ]
        | None = None,
    ) -> None:
        self._provider = provider
        self._model = model
        self.answers = answers
        self.fail = fail
        self.stall = stall
        self.respond = respond
        self.respond_to_images = respond_to_images
        self.gate = asyncio.Event()
        self.closed = False
        self.close_count = 0
        self.calls: list[
            tuple[
                str | Mapping[str, object], Mapping[str, NoulQuestion | ChoiceQuestion]
            ]
        ] = []
        self.image_calls: list[dict[str, DecisionImage]] = []

    @property
    def provider(self) -> str:
        return self._provider

    @property
    def model(self) -> str:
        return self._model

    async def close(self) -> None:
        self.closed = True
        self.close_count += 1

    async def ask(
        self,
        state: str | Mapping[str, object],
        questions: Mapping[str, NoulQuestion | ChoiceQuestion],
        *,
        images: Mapping[str, DecisionImage] | None = None,
    ) -> DecisionAnswers:
        self.calls.append((state, questions))
        self.image_calls.append(dict(images or {}))
        if self.stall:
            await self.gate.wait()
        if self.fail:
            raise DecisionModelError("provider unavailable")
        if self.respond_to_images is not None:
            return self.respond_to_images(images or {}, questions)
        if self.respond is not None:
            return self.respond(state, questions)
        assert self.answers is not None
        return self.answers
