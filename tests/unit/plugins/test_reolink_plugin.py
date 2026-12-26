"""The Reolink camera plugin: where its cameras come from and how tools reach them."""

import json
import logging
import subprocess
import traceback
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from family_assistant.config_loader import load_config
from family_assistant.config_models import AppConfig
from family_assistant.plugins.config import PluginsConfig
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


MARKER = "synthetic-camera-token"
STDERR = (
    f"Error opening input file https://camera.invalid/api?a=1&token={MARKER}.\n"
    "Error opening input files: 401 Unauthorized\n"
).encode()
FRAME_TIME = datetime(2026, 1, 5, 12, 1, tzinfo=UTC)

NO_OUTPUT = "ffmpeg produced no output"

type CommandResult = subprocess.CompletedProcess[bytes]
type FakeCommand = Callable[[list[str], float], CommandResult]


def _exits(returncode: int, *, frame: bytes = b"", stdout: bytes = b"") -> FakeCommand:
    """A command that ends with *returncode*, repeating its input on stderr."""

    def run(cmd: list[str], timeout: float) -> CommandResult:
        if cmd[0] == "ffmpeg":
            Path(cmd[-1]).write_bytes(frame)
        return subprocess.CompletedProcess(cmd, returncode, stdout, STDERR)

    return run


def _times_out(cmd: list[str], timeout: float) -> CommandResult:
    raise subprocess.TimeoutExpired([*cmd, MARKER], timeout, stderr=STDERR)


class _FakeHost:
    """A camera session holding one recording around FRAME_TIME."""

    _token = MARKER

    async def request_vod_files(
        self,
        channel: int,
        start: datetime,
        end: datetime,
        *,
        stream: str,
        split_time: timedelta,
    ) -> tuple[list[object], list[SimpleNamespace]]:
        recording = SimpleNamespace(
            file_name="clip.mp4",
            start_time=FRAME_TIME - timedelta(minutes=1),
            end_time=FRAME_TIME + timedelta(minutes=1),
        )
        return [], [recording]

    async def get_vod_source(
        self, channel: int, filename: str, stream: str, request_type: object
    ) -> tuple[str, str]:
        url = f"https://camera.invalid/api?start=20260105120000&token={self._token}"
        return "video/mp4", url


async def _connect_fake_host(backend: ReolinkBackend, camera_id: str) -> _FakeHost:
    return _FakeHost()


async def _no_wait(delay: float) -> None:
    """Skip the pauses that give a real camera time to recover."""


class TestFrameExtraction:
    @pytest.fixture(autouse=True)
    def _capture_every_log(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.DEBUG)

    @staticmethod
    def _backend(
        monkeypatch: pytest.MonkeyPatch,
        *commands: FakeCommand,
        prefer_download: bool = False,
    ) -> tuple[ReolinkBackend, list[str]]:
        """A backend whose subprocesses are *commands* in order, and the programs run."""
        remaining = iter(commands)
        programs: list[str] = []

        def run(
            cmd: list[str], *, capture_output: bool, timeout: float, check: bool
        ) -> CommandResult:
            programs.append(cmd[0])
            return next(remaining)(cmd, timeout)

        monkeypatch.setattr(subprocess, "run", run)
        monkeypatch.setattr(ReolinkBackend, "_connect", _connect_fake_host)
        monkeypatch.setattr("asyncio.sleep", _no_wait)
        config = ReolinkCameraConfig(
            host="camera.invalid",
            username="user",
            password="password",
            prefer_download=prefer_download,
        )
        return ReolinkBackend({"coop": config}), programs

    @pytest.mark.asyncio
    async def test_a_playback_frame_is_returned_without_downloading(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        backend, programs = self._backend(monkeypatch, _exits(0, frame=b"jpeg"))

        assert await backend.get_frame("coop", FRAME_TIME) == b"jpeg"
        assert programs == ["ffmpeg"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("playback", "reason"),
        [
            pytest.param(_exits(1), "ffmpeg exited with status 1", id="failed"),
            pytest.param(_times_out, "ffmpeg timed out", id="timed-out"),
            pytest.param(_exits(0), NO_OUTPUT, id="empty"),
        ],
    )
    async def test_a_playback_without_a_frame_falls_back_to_the_download(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        playback: FakeCommand,
        reason: str,
    ) -> None:
        backend, programs = self._backend(
            monkeypatch,
            playback,
            _exits(0, stdout=b"video"),
            _exits(0, frame=b"jpeg"),
        )

        assert await backend.get_frame("coop", FRAME_TIME) == b"jpeg"
        assert programs == ["ffmpeg", "curl", "ffmpeg"]
        assert reason in caplog.text
        assert ("401 Unauthorized" in caplog.text) == (reason != NO_OUTPUT)
        assert MARKER not in caplog.text

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("commands", "programs_run", "reason"),
        [
            pytest.param(
                [_exits(28)] * 3,
                ["curl"] * 3,
                "curl exited with status 28",
                id="download-failed",
            ),
            pytest.param(
                [_times_out], ["curl"], "curl timed out", id="download-timed-out"
            ),
            pytest.param(
                [_exits(0, stdout=b"video"), _exits(1)] * 3,
                ["curl", "ffmpeg"] * 3,
                "ffmpeg exited with status 1",
                id="extraction-failed",
            ),
        ],
    )
    async def test_a_failed_download_does_not_disclose_its_input(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        commands: list[FakeCommand],
        programs_run: list[str],
        reason: str,
    ) -> None:
        backend, programs = self._backend(monkeypatch, *commands, prefer_download=True)

        with pytest.raises(RuntimeError, match=reason) as raised:
            await backend.get_frame("coop", FRAME_TIME)

        assert programs == programs_run
        assert "401 Unauthorized" in str(raised.value)
        assert MARKER not in "".join(traceback.format_exception(raised.value))
        assert MARKER not in caplog.text
