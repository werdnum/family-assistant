"""Tests for video generation backends and backend selection."""

from __future__ import annotations

import base64
from types import SimpleNamespace, TracebackType
from typing import TYPE_CHECKING, Literal, Self, cast
from unittest.mock import patch

import pytest
from pydantic import SecretStr

from family_assistant.config_models import AppConfig
from family_assistant.tools.video_backends import (
    GeminiOmniVideoBackend,
    MockVideoBackend,
    VideoGenerationError,
    VideoGenerationRequest,
    VideoReferenceImage,
)
from family_assistant.tools.video_generation import (
    _create_video_backend,  # noqa: PLC2701 - testing internal backend selection
)
from tests.mocks.recording_async_call import RecordingAsyncCall

if TYPE_CHECKING:
    from collections.abc import Generator

    from family_assistant.tools.types import ToolExecutionContext

_BackendChoice = Literal["gemini_omni", "mock"]


# --------------------------------------------------------------------------- #
# Backend selection
# --------------------------------------------------------------------------- #


def _ctx_with_config(config: AppConfig | None) -> ToolExecutionContext:
    service = SimpleNamespace(app_config=config) if config is not None else None
    return cast("ToolExecutionContext", SimpleNamespace(processing_service=service))


@pytest.mark.parametrize(
    ("backend_choice", "expected"),
    [
        ("gemini_omni", GeminiOmniVideoBackend),
        ("mock", MockVideoBackend),
    ],
)
def test_explicit_backend_choice(
    backend_choice: _BackendChoice, expected: type
) -> None:
    config = AppConfig(
        gemini_api_key=SecretStr("key"), video_generation_backend=backend_choice
    )
    backend = _create_video_backend(_ctx_with_config(config), model_override=None)
    assert isinstance(backend, expected)


def test_explicit_backend_requires_api_key() -> None:
    config = AppConfig(video_generation_backend="gemini_omni")
    with (
        patch.dict("os.environ", {}, clear=True),
        pytest.raises(ValueError, match="GEMINI_API_KEY"),
    ):
        _create_video_backend(_ctx_with_config(config), model_override=None)


def test_auto_select_defaults_to_gemini_omni() -> None:
    config = AppConfig(gemini_api_key=SecretStr("key"))
    backend = _create_video_backend(_ctx_with_config(config), model_override=None)
    assert isinstance(backend, GeminiOmniVideoBackend)
    assert backend.model == "gemini-omni-1.2-flash"


def test_auto_select_passes_model_override_to_omni() -> None:
    config = AppConfig(gemini_api_key=SecretStr("key"))
    backend = _create_video_backend(
        _ctx_with_config(config), model_override="gemini-omni-1.2-flash"
    )
    assert isinstance(backend, GeminiOmniVideoBackend)
    assert backend.model == "gemini-omni-1.2-flash"


def test_auto_select_falls_back_to_mock_without_key() -> None:
    config = AppConfig()
    with patch.dict("os.environ", {}, clear=True):
        backend = _create_video_backend(_ctx_with_config(config), model_override=None)
    assert isinstance(backend, MockVideoBackend)


def test_model_override_applies_to_configured_backend() -> None:
    config = AppConfig(
        gemini_api_key=SecretStr("key"), video_generation_backend="gemini_omni"
    )
    backend = _create_video_backend(
        _ctx_with_config(config), model_override="gemini-omni-flash-custom"
    )
    assert isinstance(backend, GeminiOmniVideoBackend)
    assert backend.model == "gemini-omni-flash-custom"


@pytest.mark.asyncio
async def test_mock_backend_returns_placeholder() -> None:
    backend = MockVideoBackend()
    result = await backend.generate_video(VideoGenerationRequest(prompt="hi"))
    assert result.content.startswith(b"\x00\x00\x00\x18ftyp")
    assert result.mime_type == "video/mp4"


# --------------------------------------------------------------------------- #
# Fake genai client
# --------------------------------------------------------------------------- #


class FakeGenaiClient:
    """Stands in for ``genai.Client`` and the async client its ``.aio`` yields.

    Each SDK coroutine the backends call is a ``RecordingAsyncCall``; a test
    scripts the ones it expects by replacing them, and any call it did not
    script fails.
    """

    def __init__(self) -> None:
        self.files = SimpleNamespace(download=RecordingAsyncCall[bytes]())
        self.interactions = SimpleNamespace(
            create=RecordingAsyncCall[object](), get=RecordingAsyncCall[object]()
        )
        self.api_keys: list[str] = []
        self.open_sessions = 0

    def create(self, api_key: str) -> Self:
        self.api_keys.append(api_key)
        return self

    @property
    def aio(self) -> Self:
        return self

    async def __aenter__(self) -> Self:
        self.open_sessions += 1
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.open_sessions -= 1


async def _no_sleep(_delay: float) -> None:
    return None


@pytest.fixture
def fake_genai() -> Generator[FakeGenaiClient]:
    client = FakeGenaiClient()
    with (
        patch(
            "family_assistant.tools.video_backends._create_genai_client",
            new=client.create,
        ),
        patch("asyncio.sleep", new=_no_sleep),
    ):
        yield client


# --------------------------------------------------------------------------- #
# Gemini Omni Flash backend
# --------------------------------------------------------------------------- #


def _video_output(data: bytes) -> SimpleNamespace:
    """A completed interaction's ``output_video`` block (inline base64 data)."""
    return SimpleNamespace(
        data=base64.b64encode(data).decode("ascii"),
        uri=None,
        mime_type="video/mp4",
    )


def _omni_interaction(
    status: str = "completed", output_video: SimpleNamespace | None = None
) -> SimpleNamespace:
    return SimpleNamespace(id="interaction-1", status=status, output_video=output_video)


@pytest.fixture
def omni_client(fake_genai: FakeGenaiClient) -> FakeGenaiClient:
    fake_genai.interactions.create = RecordingAsyncCall[object](
        _omni_interaction(output_video=_video_output(b"omni-video"))
    )
    return fake_genai


@pytest.mark.asyncio
async def test_omni_returns_video_bytes(omni_client: FakeGenaiClient) -> None:
    backend = GeminiOmniVideoBackend("key")
    result = await backend.generate_video(
        VideoGenerationRequest(prompt="a dancing robot", aspect_ratio="9:16")
    )

    assert result.content == b"omni-video"
    assert result.mime_type == "video/mp4"
    assert result.model == "gemini-omni-1.2-flash"

    kwargs = omni_client.interactions.create.last_call.kwargs
    assert kwargs["model"] == "gemini-omni-1.2-flash"
    assert kwargs["input"] == "a dancing robot"
    assert kwargs["response_format"] == {
        "type": "video",
        "delivery": "uri",
        "aspect_ratio": "9:16",
    }


@pytest.mark.asyncio
async def test_omni_passes_duration_to_response_format(
    omni_client: FakeGenaiClient,
) -> None:
    backend = GeminiOmniVideoBackend("key")
    await backend.generate_video(
        VideoGenerationRequest(prompt="a quick clip", duration_seconds=3)
    )

    kwargs = omni_client.interactions.create.last_call.kwargs
    response_format = kwargs["response_format"]
    assert isinstance(response_format, dict)
    assert response_format["duration"] == "3s"


@pytest.mark.asyncio
async def test_omni_builds_image_input_blocks(omni_client: FakeGenaiClient) -> None:
    backend = GeminiOmniVideoBackend("key")
    await backend.generate_video(
        VideoGenerationRequest(
            prompt="animate this",
            first_frame=VideoReferenceImage(content=b"first", mime_type="image/jpeg"),
            last_frame=VideoReferenceImage(content=b"last", mime_type="image/jpeg"),
            reference_images=[
                VideoReferenceImage(content=b"ref", mime_type="image/png")
            ],
            duration_seconds=8,
        )
    )

    blocks = omni_client.interactions.create.last_call.kwargs["input"]
    assert blocks == [
        {
            "type": "image",
            "data": base64.b64encode(b"first").decode("ascii"),
            "mime_type": "image/jpeg",
        },
        {
            "type": "image",
            "data": base64.b64encode(b"last").decode("ascii"),
            "mime_type": "image/jpeg",
        },
        {
            "type": "image",
            "data": base64.b64encode(b"ref").decode("ascii"),
            "mime_type": "image/png",
        },
        {"type": "text", "text": "animate this"},
    ]


@pytest.mark.asyncio
async def test_omni_polls_until_completed(omni_client: FakeGenaiClient) -> None:
    omni_client.interactions.create = RecordingAsyncCall[object](
        _omni_interaction(status="in_progress")
    )
    omni_client.interactions.get = RecordingAsyncCall[object](
        _omni_interaction(status="in_progress"),
        _omni_interaction(output_video=_video_output(b"polled-video")),
    )

    backend = GeminiOmniVideoBackend("key")
    result = await backend.generate_video(VideoGenerationRequest(prompt="slow video"))

    assert result.content == b"polled-video"
    assert [call.args for call in omni_client.interactions.get.calls] == [
        ("interaction-1",),
        ("interaction-1",),
    ]


@pytest.mark.asyncio
async def test_omni_downloads_uri_when_no_inline_data(
    omni_client: FakeGenaiClient,
) -> None:
    uri_output = SimpleNamespace(
        data=None, uri="https://files/video", mime_type="video/mp4"
    )
    omni_client.interactions.create = RecordingAsyncCall[object](
        _omni_interaction(output_video=uri_output)
    )
    omni_client.files.download = RecordingAsyncCall(b"uri-video")

    backend = GeminiOmniVideoBackend("key")
    result = await backend.generate_video(VideoGenerationRequest(prompt="big video"))

    assert result.content == b"uri-video"
    assert [call.kwargs for call in omni_client.files.download.calls] == [
        {"file": "https://files/video"}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("video_request", "match"),
    [
        (
            VideoGenerationRequest(prompt="exclude rain", negative_prompt="rain"),
            "negative_prompt",
        ),
        (
            VideoGenerationRequest(
                prompt="interpolate",
                last_frame=VideoReferenceImage(content=b"last"),
            ),
            "last_frame requires first_frame",
        ),
        (
            VideoGenerationRequest(
                prompt="interpolate too long",
                first_frame=VideoReferenceImage(content=b"first"),
                last_frame=VideoReferenceImage(content=b"last"),
                duration_seconds=12,
            ),
            "up to 10 seconds",
        ),
    ],
)
async def test_omni_rejects_unsupported_features(
    omni_client: FakeGenaiClient, video_request: VideoGenerationRequest, match: str
) -> None:
    backend = GeminiOmniVideoBackend("key")

    with pytest.raises(VideoGenerationError, match=match):
        await backend.generate_video(video_request)

    assert omni_client.interactions.create.calls == []


@pytest.mark.asyncio
async def test_omni_raises_when_no_video_output(omni_client: FakeGenaiClient) -> None:
    omni_client.interactions.create = RecordingAsyncCall[object](
        _omni_interaction(output_video=None)
    )

    backend = GeminiOmniVideoBackend("key")
    with pytest.raises(VideoGenerationError, match="No video content"):
        await backend.generate_video(VideoGenerationRequest(prompt="text only"))


@pytest.mark.asyncio
async def test_omni_raises_on_failed_status(omni_client: FakeGenaiClient) -> None:
    omni_client.interactions.create = RecordingAsyncCall[object](
        _omni_interaction(status="failed")
    )

    backend = GeminiOmniVideoBackend("key")
    with pytest.raises(VideoGenerationError, match="status 'failed'"):
        await backend.generate_video(VideoGenerationRequest(prompt="doomed"))
