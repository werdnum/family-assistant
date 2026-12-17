"""Tests for iterating an async stream under a span without spanning a yield."""

import asyncio
import contextvars
import logging
from collections.abc import AsyncIterator

import pytest
from opentelemetry import trace
from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags

from family_assistant.utils.otel_streams import iterate_in_span

SPAN = NonRecordingSpan(
    SpanContext(trace_id=0x1, span_id=0x2, is_remote=False, trace_flags=TraceFlags(0))
)


@pytest.mark.no_db
async def test_span_is_current_only_while_the_source_produces() -> None:
    seen_in_source: list[trace.Span] = []

    async def source() -> AsyncIterator[int]:
        for item in (1, 2):
            seen_in_source.append(trace.get_current_span())
            yield item

    seen_in_consumer: list[trace.Span] = []
    async for _item in iterate_in_span(SPAN, source()):
        seen_in_consumer.append(trace.get_current_span())

    assert seen_in_source == [SPAN, SPAN]
    assert all(span is not SPAN for span in seen_in_consumer)


@pytest.mark.no_db
async def test_close_from_another_context_is_quiet_and_closes_the_source(
    caplog: pytest.LogCaptureFixture,
) -> None:
    source_closed = False

    async def source() -> AsyncIterator[int]:
        nonlocal source_closed
        try:
            yield 1
            yield 2
        finally:
            source_closed = True

    stream = iterate_in_span(SPAN, source())
    assert await anext(stream) == 1

    with caplog.at_level(logging.ERROR, logger="opentelemetry.context"):
        await asyncio.create_task(stream.aclose(), context=contextvars.Context())

    assert not [r for r in caplog.records if r.name == "opentelemetry.context"]
    assert source_closed
