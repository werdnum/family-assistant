"""
Functional tests verifying Telegram attachments are passed to LLM.

Tests use real AttachmentRegistry and ProcessingService, faking only the LLM,
and check the message RuleBasedMockLLMClient recorded.

These tests verify that video, audio, and document attachments sent via Telegram
are correctly passed to the LLM, not just images.

Uses telegram-bot-api-mock for realistic HTTP-level testing - no mocking of
get_file or other Telegram API methods.
"""

from typing import TYPE_CHECKING, cast

import pytest
from telegram import Update
from telegram.ext import ContextTypes

from tests.mocks.mock_llm import (
    RuleBasedMockLLMClient,
    extract_text_from_content,
    get_message_media,
    get_message_role,
)

from .conftest import TelegramHandlerTestFixture

if TYPE_CHECKING:
    from family_assistant.llm import LLMMessage
    from tests.mocks.telegram_test_server import TestServerResponse


async def _user_message_for(
    fix: TelegramHandlerTestFixture,
    sent: "TestServerResponse",
) -> "LLMMessage":
    """Handle the sent message and return the user message the one LLM call was given."""
    assert sent.get("ok") is True, f"Failed to send: {sent}"
    update = Update.de_json(data=sent.get("result", {}), bot=fix.bot)
    context = ContextTypes.DEFAULT_TYPE(
        application=fix.application, chat_id=123, user_id=12345
    )

    await fix.handler.message_handler(update, context)

    [call] = cast("RuleBasedMockLLMClient", fix.mock_llm).get_calls()
    return next(
        msg for msg in call["kwargs"]["messages"] if get_message_role(msg) == "user"
    )


class TestTelegramVideoToLLM:
    """Test video attachments are passed to LLM."""

    @pytest.mark.asyncio
    async def test_video_passed_to_llm(
        self, telegram_handler_fixture: TelegramHandlerTestFixture
    ) -> None:
        """Video attachment should appear in LLM content parts as data URI."""
        fix = telegram_handler_fixture
        video_bytes = (
            b"\x00\x00\x00\x18"  # box size (24 bytes)
            b"ftyp"  # box type
            b"mp42"  # major brand
            b"\x00\x00\x00\x00"  # minor version
            b"mp42"  # compatible brand 1
            b"isom"  # compatible brand 2
        ) + b"\x00" * 100  # padding

        message = await _user_message_for(
            fix,
            await fix.telegram_client.send_video(
                video_content=video_bytes,
                filename="test_video.mp4",
                caption="What's happening in this video?",
            ),
        )

        assert get_message_media(message, "video/mp4") == [video_bytes]

    @pytest.mark.asyncio
    async def test_video_with_caption_both_passed(
        self, telegram_handler_fixture: TelegramHandlerTestFixture
    ) -> None:
        """Video + caption should reach the LLM in the same user message."""
        fix = telegram_handler_fixture
        video_bytes = b"\x00" * 100

        message = await _user_message_for(
            fix,
            await fix.telegram_client.send_video(
                video_content=video_bytes,
                filename="cat_video.mp4",
                caption="Check out my cat doing something funny!",
            ),
        )

        assert "Check out my cat doing something funny!" in extract_text_from_content(
            message.content
        )
        assert get_message_media(message, "video/mp4") == [video_bytes]


class TestTelegramAudioToLLM:
    """Test audio attachments are passed to LLM."""

    @pytest.mark.asyncio
    async def test_audio_passed_to_llm(
        self, telegram_handler_fixture: TelegramHandlerTestFixture
    ) -> None:
        """Audio attachment should appear in LLM content parts."""
        fix = telegram_handler_fixture
        audio_bytes = b"ID3" + b"\x00" * 100  # Fake MP3 header

        message = await _user_message_for(
            fix,
            await fix.telegram_client.send_audio(
                audio_content=audio_bytes,
                filename="test_audio.mp3",
                caption="What song is this?",
            ),
        )

        assert get_message_media(message, "audio/mpeg") == [audio_bytes]


class TestTelegramDocumentToLLM:
    """Test document attachments are passed to LLM."""

    @pytest.mark.asyncio
    async def test_pdf_passed_to_llm(
        self, telegram_handler_fixture: TelegramHandlerTestFixture
    ) -> None:
        """PDF document should appear in LLM content parts."""
        fix = telegram_handler_fixture
        pdf_bytes = b"%PDF-1.4\n%mock PDF content"

        message = await _user_message_for(
            fix,
            await fix.telegram_client.send_document(
                document_content=pdf_bytes,
                filename="report.pdf",
                caption="Summarize this document",
                mime_type="application/pdf",
            ),
        )

        assert get_message_media(message, "application/pdf") == [pdf_bytes]


class TestTelegramImageStillWorks:
    """Ensure images still work after adding video/audio support."""

    @pytest.mark.asyncio
    async def test_image_passed_to_llm(
        self, telegram_handler_fixture: TelegramHandlerTestFixture
    ) -> None:
        """Image attachment should still be passed to LLM correctly."""
        fix = telegram_handler_fixture
        # Simple test image data (1x1 PNG)
        photo_bytes = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08"
            b"\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc```\x00\x00\x00\x04"
            b"\x00\x01\xdd\x8d\xb4\x1c\x00\x00\x00\x00IEND\xaeB`\x82"
        )

        message = await _user_message_for(
            fix,
            await fix.telegram_client.send_photo(
                photo_content=photo_bytes,
                filename="test_image.png",
                caption="What's in this photo?",
            ),
        )

        assert get_message_media(message, "image/jpeg") == [photo_bytes]
