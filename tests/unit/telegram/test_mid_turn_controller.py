import datetime

import pytest
from telegram import Chat, Message, Update

from family_assistant.processing.types import MidTurnUserInput
from family_assistant.telegram.handler import TelegramMidTurnController
from family_assistant.telegram.types import AttachmentData


def _update_with_message(update_id: int, message_id: int) -> Update:
    message = Message(
        message_id=message_id,
        date=datetime.datetime(2026, 12, 14, tzinfo=datetime.UTC),
        chat=Chat(id=123, type="private"),
    )
    return Update(update_id=update_id, message=message)


@pytest.mark.asyncio
async def test_drained_text_only_mid_turn_update_is_not_replayed() -> None:
    controller = TelegramMidTurnController()
    update = Update(update_id=1)
    user_input = MidTurnUserInput(content="use this instead")

    await controller.add_update(update, None, user_input)

    assert await controller.drain_pending_mid_turn_inputs() == [user_input]
    assert await controller.pop_unconsumed_batch() == []


@pytest.mark.asyncio
async def test_attachment_mid_turn_update_runs_only_as_a_follow_up() -> None:
    """An update held without steering text is never injected into the running
    turn, and is replayed exactly once after it."""
    controller = TelegramMidTurnController()
    update = Update(update_id=2)
    attachment = AttachmentData(
        content=b"image-bytes",
        filename="photo.jpg",
        mime_type="image/jpeg",
    )

    await controller.add_update(update, [attachment], None)

    assert await controller.drain_pending_mid_turn_inputs() == []
    assert await controller.pop_unconsumed_batch() == [(update, [attachment])]


@pytest.mark.asyncio
async def test_undrained_mid_turn_update_is_replayed_after_turn_finishes() -> None:
    controller = TelegramMidTurnController()
    update = Update(update_id=3)
    user_input = MidTurnUserInput(content="one more thing")

    await controller.add_update(update, None, user_input)

    assert await controller.pop_unconsumed_batch() == [(update, None)]


@pytest.mark.asyncio
async def test_reaction_callbacks_track_queued_seen_and_discarded() -> None:
    events: list[tuple[str, int]] = []

    async def on_queued(message_id: int) -> None:
        events.append(("queued", message_id))

    async def on_seen(message_ids: list[int]) -> None:
        for message_id in message_ids:
            events.append(("seen", message_id))

    async def on_discarded(message_ids: list[int]) -> None:
        for message_id in message_ids:
            events.append(("discarded", message_id))

    controller = TelegramMidTurnController(
        on_queued=on_queued,
        on_seen=on_seen,
        on_discarded=on_discarded,
    )

    # First message is drained mid-turn: queued -> seen.
    await controller.add_update(
        _update_with_message(10, 101),
        None,
        MidTurnUserInput(content="steer 1"),
    )
    assert events == [("queued", 101)]
    await controller.drain_pending_mid_turn_inputs()
    assert events == [("queued", 101), ("seen", 101)]

    # Second message is held until follow-up batch: queued -> seen on pop.
    await controller.add_update(
        _update_with_message(11, 102),
        None,
        MidTurnUserInput(content="steer 2"),
    )
    assert events == [("queued", 101), ("seen", 101), ("queued", 102)]
    popped = await controller.pop_unconsumed_batch()
    assert len(popped) == 1
    assert events == [("queued", 101), ("seen", 101), ("queued", 102), ("seen", 102)]

    # Third message is discarded (e.g. /interrupt): queued -> discarded.
    await controller.add_update(
        _update_with_message(12, 103),
        None,
        MidTurnUserInput(content="steer 3"),
    )
    await controller.discard_unconsumed()
    assert events == [
        ("queued", 101),
        ("seen", 101),
        ("queued", 102),
        ("seen", 102),
        ("queued", 103),
        ("discarded", 103),
    ]
