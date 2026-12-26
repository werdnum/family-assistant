"""The Reolink camera plugin: where its cameras come from and how tools reach them."""

import json
import logging
import traceback
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import create_autospec
from zoneinfo import ZoneInfo

import pytest
from reolink_aio.api import Host

from family_assistant.config_loader import load_config
from family_assistant.config_models import AppConfig
from family_assistant.plugins.config import PluginsConfig
from family_assistant.plugins.reolink import backend as reolink_backend
from family_assistant.plugins.reolink.backend import (
    ReolinkBackend,
    ReolinkCameraConfig,
)
from family_assistant.plugins.reolink.config import (
    ReolinkCameraItemConfig,
    ReolinkConfig,
)
from family_assistant.plugins.reolink.instance import ReolinkInstance
from family_assistant.plugins.reolink.plugin import REOLINK_PLUGIN
from family_assistant.plugins.reolink.tools import list_cameras_tool
from family_assistant.plugins.runtime import PluginRuntime, ProfilePlugins
from family_assistant.storage.base import create_engine_with_sqlite_optimizations
from family_assistant.storage.database import Database
from family_assistant.tools.catalog import LOCAL_TOOL_METADATA_BY_NAME
from family_assistant.tools.types import ToolExecutionContext
from tests.mocks.fake_camera import FakeCameraBackend

CAMERA = {"host": "192.168.1.100", "username": "admin", "password": "cam-secret"}


def _load(tmp_path: Path) -> AppConfig:
    return load_config(
        defaults_file_path=str(tmp_path / "missing_defaults.yaml"),
        config_file_path=str(tmp_path / "missing_config.yaml"),
        prompts_file_path=str(tmp_path / "missing_prompts.yaml"),
        load_dotenv_file=False,
    )


def _context(plugins: ProfilePlugins) -> ToolExecutionContext:
    return ToolExecutionContext(
        interface_type="test",
        conversation_id="conv",
        user_name="user",
        turn_id=None,
        db_context=Database(
            create_engine_with_sqlite_optimizations("sqlite+aiosqlite:///:memory:")
        ),
        processing_service=None,
        clock=None,
        plugins=plugins,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )


class TestConfigSources:
    def test_environment_supplies_the_default_instance_cameras(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """How production runs: REOLINK_CAMERAS holds the cameras as JSON."""
        monkeypatch.setenv("REOLINK_CAMERAS", json.dumps({"coop": CAMERA}))
        config = _load(tmp_path)

        coop = config.plugins.reolink["default"].cameras["coop"]
        assert coop.host == "192.168.1.100"
        assert coop.password.get_secret_value() == "cam-secret"
        assert "cam-secret" not in json.dumps(config.model_dump(mode="json"))

    @pytest.mark.parametrize("value", ["{not json", "[]"])
    def test_a_value_that_is_not_a_json_object_is_logged_and_ignored(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        value: str,
    ) -> None:
        monkeypatch.setenv("REOLINK_CAMERAS", value)
        with caplog.at_level(logging.ERROR, logger="family_assistant.config_loader"):
            config = _load(tmp_path)

        assert config.plugins.reolink == {}
        assert "REOLINK_CAMERAS" in caplog.text

    def test_an_unknown_camera_field_is_a_startup_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(
            "REOLINK_CAMERAS", json.dumps({"coop": {**CAMERA, "rtsp_port": 554}})
        )
        with pytest.raises(ValueError, match="rtsp_port"):
            _load(tmp_path)

    def test_a_validation_error_does_not_echo_the_password(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        camera = {key: value for key, value in CAMERA.items() if key != "host"}
        monkeypatch.setenv("REOLINK_CAMERAS", json.dumps({"coop": camera}))
        with (
            caplog.at_level(logging.ERROR, logger="family_assistant.config_loader"),
            pytest.raises(ValueError, match="host") as raised,
        ):
            _load(tmp_path)

        assert "cam-secret" not in str(raised.value)
        assert "cam-secret" not in caplog.text


class TestRuntime:
    def test_an_instance_without_cameras_is_left_out(self) -> None:
        runtime = PluginRuntime(PluginsConfig(reolink={"default": ReolinkConfig()}))
        assert runtime.for_profile({}).get(ReolinkInstance) is None

    def test_configured_cameras_start_a_reolink_backend(self) -> None:
        runtime = PluginRuntime(
            PluginsConfig(
                reolink={
                    "default": ReolinkConfig(
                        cameras={"coop": ReolinkCameraItemConfig.model_validate(CAMERA)}
                    )
                }
            )
        )
        instance = runtime.for_profile({}).get(ReolinkInstance)
        assert instance is not None
        assert isinstance(instance.backend, ReolinkBackend)
        assert runtime.for_profile({"reolink": None}).get(ReolinkInstance) is None

    @pytest.mark.asyncio
    async def test_tools_reach_the_profile_instance_backend(self) -> None:
        backend = FakeCameraBackend()
        backend.add_camera("coop", "Coop")
        with_cameras = _context(ProfilePlugins((ReolinkInstance(backend),)))

        listed = (await list_cameras_tool(with_cameras)).get_data()
        without = (await list_cameras_tool(_context(ProfilePlugins()))).get_data()

        assert isinstance(listed, dict)
        assert listed["count"] == 1
        assert isinstance(without, dict)
        assert "not configured" in without["error"]


def test_camera_tools_keep_their_names_and_tags() -> None:
    assert [tool.name for tool in REOLINK_PLUGIN.tools] == [
        "list_cameras",
        "search_camera_events",
        "get_camera_frame",
        "get_camera_frames_batch",
        "get_camera_recordings",
        "get_live_camera_snapshot",
        "scan_camera_frames",
        "find_camera_change",
    ]
    assert {tag.value for tag in LOCAL_TOOL_METADATA_BY_NAME["list_cameras"].tags} == {
        "read_only",
        "sensitive_data",
        "camera",
        "output_trusted",
    }
    for tool in REOLINK_PLUGIN.tools[1:]:
        assert {tag.value for tag in tool.tags} == {
            "read_only",
            "sensitive_data",
            "camera",
            "media",
            "output_trusted",
        }


TOKEN = "synthetic-camera-token"
STREAM_URL = f"https://camera.invalid/api?start=20260105120000&token={TOKEN}"


@pytest.mark.parametrize(
    ("ending", "error", "outcome"),
    [
        pytest.param("exit 8", RuntimeError, "sh exited with status 8", id="failed"),
        pytest.param("exec sleep 30", TimeoutError, "sh timed out", id="timed-out"),
    ],
)
def test_a_media_command_failure_gives_the_reason_without_the_token(
    ending: str, error: type[Exception], outcome: str
) -> None:
    script = f'echo "cannot open $0: 401 Unauthorized" >&2; {ending}'

    with pytest.raises(error, match=outcome) as raised:
        reolink_backend._run_media_command(
            ["sh", "-c", script, STREAM_URL], timeout_seconds=1
        )

    report = "".join(traceback.format_exception(raised.value))
    assert "token=REDACTED" in report
    assert "401 Unauthorized" in report
    assert TOKEN not in report


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("playback_output", "expected"),
    [
        pytest.param(b"playback", b"playback", id="frame"),
        pytest.param(b"", b"downloaded", id="empty"),
    ],
)
async def test_an_empty_playback_frame_falls_back_to_the_download(
    monkeypatch: pytest.MonkeyPatch, playback_output: bytes, expected: bytes
) -> None:
    timestamp = datetime(2026, 1, 5, 12, 1, tzinfo=UTC)
    recording = SimpleNamespace(
        file_name="clip.mp4",
        start_time=timestamp - timedelta(minutes=1),
        end_time=timestamp + timedelta(minutes=1),
    )
    host = create_autospec(Host, instance=True, spec_set=True)
    host.request_vod_files.return_value = ([], [recording])
    host.get_vod_source.return_value = ("video/mp4", STREAM_URL)

    async def connect(backend: ReolinkBackend, camera_id: str) -> Host:
        return host

    async def download(*args: object) -> bytes:
        return b"downloaded"

    def run_ffmpeg(cmd: list[str], timeout_seconds: int) -> bytes:
        Path(cmd[-1]).write_bytes(playback_output)
        return b""

    monkeypatch.setattr(ReolinkBackend, "_connect", connect)
    monkeypatch.setattr(ReolinkBackend, "_extract_frame_download", download)
    monkeypatch.setattr(reolink_backend, "_run_media_command", run_ffmpeg)
    backend = ReolinkBackend({
        "coop": ReolinkCameraConfig(
            host="camera.invalid", username="user", password="password"
        )
    })

    assert await backend.get_frame("coop", timestamp) == expected
