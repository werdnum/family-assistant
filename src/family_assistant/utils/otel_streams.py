"""Iterating an async stream under an OpenTelemetry span without spanning a ``yield``.

``with trace.use_span(span):`` attaches a ``ContextVar`` token and resets it on
exit, and a token can only be reset in the ``Context`` that created it. An async
generator that yields inside that block keeps the token across the ``yield``. If
the generator is then closed from somewhere else -- most often asyncio's
finalizer for a generator nobody closed, which runs ``aclose()`` as a task of its
own -- the reset happens in a different ``Context`` and OpenTelemetry logs
``Failed to detach context`` instead.

:func:`iterate_in_span` keeps the span current only while the source produces
each item, which is where the work that wants the span as its parent (provider
HTTP calls, child spans) actually happens, and hands the item on with nothing
attached.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterable
from typing import TYPE_CHECKING

from opentelemetry import trace

if TYPE_CHECKING:
    from opentelemetry.trace import Span

__all__ = ["iterate_in_span"]


async def iterate_in_span[T](
    span: Span,
    source: AsyncIterable[T],
    *,
    record_exception: bool = True,
    set_status_on_exception: bool = True,
) -> AsyncGenerator[T]:
    """Yield *source*'s items, with *span* current only while each is awaited.

    The iterator over *source* is closed when this generator is, so a consumer that stops early
    does not leave it for the garbage collector to finalize. The two flags mean
    what they mean on :func:`opentelemetry.trace.use_span`, and apply to an
    exception the source raises.
    """
    iterator = aiter(source)
    try:
        while True:
            with trace.use_span(
                span,
                end_on_exit=False,
                record_exception=record_exception,
                set_status_on_exception=set_status_on_exception,
            ):
                try:
                    item = await anext(iterator)
                except StopAsyncIteration:
                    return
            yield item
    finally:
        aclose = getattr(iterator, "aclose", None)
        if aclose is not None:
            with trace.use_span(
                span,
                end_on_exit=False,
                record_exception=record_exception,
                set_status_on_exception=set_status_on_exception,
            ):
                await aclose()
