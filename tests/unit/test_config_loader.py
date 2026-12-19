"""Tests for the configuration loading module.

These tests verify the configuration loading hierarchy:
1. Pydantic model field defaults (lowest priority)
2. defaults.yaml file (shipped with app)
3. config.yaml file (operator-provided)
4. Environment variables
5. CLI arguments (highest priority - tested in integration tests)
"""

# ast-grep-ignore-block: no-dict-any - Test utilities for dynamically loaded config dicts

from __future__ import annotations

import ast
import copy
import functools
import inspect
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, get_args, get_origin
from unittest import mock

import pytest
import yaml
from pydantic import BaseModel, SecretStr, ValidationError

from family_assistant import config_loader
from family_assistant.assistant import Assistant
from family_assistant.config_loader import (
    ENV_VAR_MAPPINGS,
    PROFILE_OVERRIDABLE_PROCESSING_KEYS,
    PROFILE_SPECIALLY_HANDLED_PROCESSING_KEYS,
    USER_IDENTITIES_FILE_ENV_VAR,
    JsonObject,
    _log_config,  # noqa: PLC2701 - testing startup logging redaction helper directly
    apply_calendar_env_vars,
    apply_env_var_overrides,
    apply_user_identity_file,
    expand_env_vars_in_dict,
    load_config,
    parse_env_value,
    resolve_all_service_profiles,
    resolve_service_profile,
    set_nested_value,
)
from family_assistant.config_models import (
    AppConfig,
    ModelTierConfig,
    ProcessingConfig,
    RetryConfig,
    RetryModelConfig,
    ServiceProfile,
)
from family_assistant.config_sources import (
    DeepMergedYamlSource,
    deep_merge_dicts,
    load_yaml_file,
)
from family_assistant.delegation_security import DelegationSecurityLevel
from family_assistant.llm.model_tiers import validate_profile_model_tier
from family_assistant.security.taint import (
    SinkClass,
    SourceTrustTier,
    TaintAdjudicateCell,
    TaintPolicyOutcome,
)
from family_assistant.tools.metadata import ToolDescriptor
from family_assistant.tools.policy import PolicyEngine, ToolPolicyDecision


@functools.cache
def _env_vars_read_by_config_loader() -> frozenset[str]:
    """Every environment variable name `config_loader` looks up.

    The names are read out of the module source -- string literals and
    module-level string constants passed to `os.getenv` / `os.environ.get`, or
    tested with `in os.environ` -- plus the mapped ones, which are looked up
    through a loop variable. Deriving them keeps a newly added lookup isolated
    without anyone remembering to list it here.
    """
    names = {mapping.env_var for mapping in ENV_VAR_MAPPINGS}
    for node in ast.walk(ast.parse(inspect.getsource(config_loader))):
        if isinstance(node, ast.Call) and ast.unparse(node.func) in {
            "os.getenv",
            "os.environ.get",
        }:
            name_node = node.args[0] if node.args else None
        elif isinstance(node, ast.Compare) and any(
            ast.unparse(comparator) == "os.environ" for comparator in node.comparators
        ):
            name_node = node.left
        else:
            continue
        if isinstance(name_node, ast.Constant) and isinstance(name_node.value, str):
            names.add(name_node.value)
        elif isinstance(name_node, ast.Name):
            value = getattr(config_loader, name_node.id, None)
            if isinstance(value, str):
                names.add(value)
    return frozenset(names)


@pytest.fixture(autouse=True)
def _isolate_config_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove ambient configuration variables before each test.

    `load_config` gives the environment the last word, so a variable exported by
    the dev container (`DATABASE_URL`) or pulled from a `.env` file by an
    import-time `load_dotenv()` in a dependency would override what a test
    configures. Tests that exercise an override set it themselves.
    """
    for name in _env_vars_read_by_config_loader():
        monkeypatch.delenv(name, raising=False)


class TestDeepMergeDicts:
    """Tests for deep_merge_dicts function."""

    def test_simple_merge(self) -> None:
        """Test merging two simple dicts."""
        base = {"a": 1, "b": 2}
        merge = {"b": 3, "c": 4}
        result = deep_merge_dicts(base, merge)
        assert result == {"a": 1, "b": 3, "c": 4}
        # Original should be unchanged
        assert base == {"a": 1, "b": 2}

    def test_nested_merge(self) -> None:
        """Test merging nested dicts."""
        base = {"a": {"x": 1, "y": 2}, "b": 3}
        merge = {"a": {"y": 20, "z": 30}}
        result = deep_merge_dicts(base, merge)
        assert result == {"a": {"x": 1, "y": 20, "z": 30}, "b": 3}

    def test_deep_nested_merge(self) -> None:
        """Test merging deeply nested dicts."""
        base = {"l1": {"l2": {"l3": {"a": 1, "b": 2}}}}
        merge = {"l1": {"l2": {"l3": {"b": 20, "c": 30}}}}
        result = deep_merge_dicts(base, merge)
        assert result == {"l1": {"l2": {"l3": {"a": 1, "b": 20, "c": 30}}}}

    def test_non_dict_replaces(self) -> None:
        """Test that non-dict values replace rather than merge."""
        base = {"a": {"x": 1}}
        merge = {"a": "replaced"}
        result = deep_merge_dicts(base, merge)
        assert result == {"a": "replaced"}

    def test_dict_replaces_scalar(self) -> None:
        """Test that dict values replace scalar values."""
        base = {"a": "scalar"}
        merge = {"a": {"x": 1}}
        result = deep_merge_dicts(base, merge)
        assert result == {"a": {"x": 1}}

    def test_empty_dicts(self) -> None:
        """Test merging with empty dicts."""
        assert deep_merge_dicts({}, {"a": 1}) == {"a": 1}
        assert deep_merge_dicts({"a": 1}, {}) == {"a": 1}
        assert deep_merge_dicts({}, {}) == {}


class TestNestedValueHelpers:
    """Tests for set_nested_value function."""

    def test_set_simple_path(self) -> None:
        """Test setting a simple path."""
        data: dict[str, Any] = {}
        set_nested_value(data, "key", "value")
        assert data == {"key": "value"}

    def test_set_nested_path(self) -> None:
        """Test setting a nested path."""
        data: dict[str, Any] = {}
        set_nested_value(data, "a.b.c", "value")
        assert data == {"a": {"b": {"c": "value"}}}

    def test_set_nested_path_existing(self) -> None:
        """Test setting a nested path with existing structure."""
        data: dict[str, Any] = {"a": {"b": {"x": 1}}}
        set_nested_value(data, "a.b.c", "value")
        assert data == {"a": {"b": {"x": 1, "c": "value"}}}


class TestParseEnvValue:
    """Tests for parse_env_value function."""

    def test_parse_string(self) -> None:
        """Test parsing string values."""
        assert parse_env_value("hello", str) == "hello"
        result = parse_env_value("", str)
        assert len(result) == 0 and isinstance(result, str)

    def test_parse_int(self) -> None:
        """Test parsing integer values."""
        assert parse_env_value("42", int) == 42
        assert parse_env_value("-10", int) == -10
        with pytest.raises(ValueError):
            parse_env_value("not-a-number", int)

    def test_parse_bool(self) -> None:
        """Test parsing boolean values."""
        for true_val in ["true", "True", "TRUE", "1", "yes", "Yes"]:
            assert parse_env_value(true_val, bool) is True
        for false_val in ["false", "False", "FALSE", "0", "no", "No", "anything"]:
            assert parse_env_value(false_val, bool) is False

    def test_parse_list_integers(self) -> None:
        """Test parsing list of integers."""
        assert parse_env_value("1,2,3", list) == [1, 2, 3]
        assert parse_env_value("1, 2, 3", list) == [1, 2, 3]  # With spaces
        assert parse_env_value("42", list) == [42]  # Single item

    def test_parse_list_strings(self) -> None:
        """Test parsing list of strings (when not all are ints)."""
        assert parse_env_value("a,b,c", list) == ["a", "b", "c"]
        assert parse_env_value("a, b, c", list) == ["a", "b", "c"]

    def test_parse_list_empty_items(self) -> None:
        """Test parsing list with empty items."""
        assert parse_env_value("1,,3", list) == [1, 3]
        assert parse_env_value(",1,2,", list) == [1, 2]

    def test_parse_dict(self) -> None:
        """Test parsing dict values (key:value format)."""
        result = parse_env_value("123:Alice,456:Bob", dict)
        assert result == {123: "Alice", 456: "Bob"}

    def test_parse_dict_with_spaces(self) -> None:
        """Test parsing dict with spaces."""
        result = parse_env_value("123: Alice , 456: Bob", dict)
        assert result == {123: "Alice", 456: "Bob"}

    def test_parse_dict_string_keys(self) -> None:
        """Test parsing dict with string keys (fallback when int conversion fails)."""
        result = parse_env_value("model_a:alias_a,model_b:alias_b", dict)
        assert result == {"model_a": "alias_a", "model_b": "alias_b"}

    def test_parse_dict_mixed_keys_uses_strings(self) -> None:
        """Test that mixed int/string keys all become strings."""
        result = parse_env_value("123:Alice,bob:Bob", dict)
        # Since "bob" can't be int, all keys become strings
        assert result == {"123": "Alice", "bob": "Bob"}

    def test_parse_float(self) -> None:
        """Test parsing float values."""
        assert parse_env_value("0.5", float) == 0.5
        assert parse_env_value("1.0", float) == 1.0
        assert parse_env_value("0.0", float) == 0.0
        with pytest.raises(ValueError):
            parse_env_value("not-a-float", float)

    def test_parse_json_object(self) -> None:
        assert parse_env_value('{"a": {"b": 1}}', JsonObject) == {"a": {"b": 1}}
        with pytest.raises(ValueError, match="JSON object"):
            parse_env_value("[1, 2]", JsonObject)
        with pytest.raises(ValueError):
            parse_env_value("{not json", JsonObject)


class TestLoadYamlFile:
    """Tests for load_yaml_file function."""

    def test_load_valid_yaml(self, tmp_path: Path) -> None:
        """Test loading a valid YAML file."""
        yaml_file = tmp_path / "test.yaml"
        yaml_file.write_text("key: value\nnested:\n  a: 1\n  b: 2")

        result = load_yaml_file(yaml_file)
        assert result == {"key": "value", "nested": {"a": 1, "b": 2}}

    def test_load_missing_file(self, tmp_path: Path) -> None:
        """Test loading a missing file returns empty dict."""
        result = load_yaml_file(tmp_path / "nonexistent.yaml")
        assert result == {}

    def test_load_invalid_yaml(self, tmp_path: Path) -> None:
        """Test loading invalid YAML returns empty dict."""
        yaml_file = tmp_path / "invalid.yaml"
        yaml_file.write_text("this: is: not: valid: yaml: {{}")

        result = load_yaml_file(yaml_file)
        assert result == {}

    def test_load_non_dict_yaml(self, tmp_path: Path) -> None:
        """Test loading YAML that's not a dict returns empty dict."""
        yaml_file = tmp_path / "list.yaml"
        yaml_file.write_text("- item1\n- item2")

        result = load_yaml_file(yaml_file)
        assert result == {}


class TestDeepMergedYamlSource:
    """Tests for DeepMergedYamlSource."""

    def test_single_file(self, tmp_path: Path) -> None:
        """Test loading a single YAML file."""
        yaml_file = tmp_path / "config.yaml"
        yaml_file.write_text(yaml.dump({"model": "test-model", "server_port": 9000}))

        source = DeepMergedYamlSource(AppConfig, [str(yaml_file)])
        result = source()
        assert result["model"] == "test-model"
        assert result["server_port"] == 9000

    def test_two_files_deep_merge(self, tmp_path: Path) -> None:
        """Test that two files are deep-merged (later overrides earlier)."""
        defaults = tmp_path / "defaults.yaml"
        defaults.write_text(
            yaml.dump({
                "model": "default-model",
                "gemini_live_config": {
                    "voice": {"name": "Puck"},
                    "vad": {"automatic": True, "silence_duration_ms": 500},
                },
            })
        )
        config = tmp_path / "config.yaml"
        config.write_text(
            yaml.dump({
                "model": "operator-model",
                "gemini_live_config": {"voice": {"name": "Kore"}},
            })
        )

        source = DeepMergedYamlSource(AppConfig, [str(defaults), str(config)])
        result = source()
        assert result["model"] == "operator-model"
        assert result["gemini_live_config"]["voice"]["name"] == "Kore"
        # VAD settings from defaults should be preserved
        assert result["gemini_live_config"]["vad"]["automatic"] is True
        assert result["gemini_live_config"]["vad"]["silence_duration_ms"] == 500

    def test_missing_files_skipped(self, tmp_path: Path) -> None:
        """Test that missing files are silently skipped."""
        yaml_file = tmp_path / "exists.yaml"
        yaml_file.write_text(yaml.dump({"model": "test"}))

        source = DeepMergedYamlSource(
            AppConfig, [str(tmp_path / "missing.yaml"), str(yaml_file)]
        )
        result = source()
        assert result["model"] == "test"

    def test_empty_files_produce_empty_dict(self, tmp_path: Path) -> None:
        """Test that empty YAML files produce empty dict."""
        yaml_file = tmp_path / "empty.yaml"
        yaml_file.write_text("")

        source = DeepMergedYamlSource(AppConfig, [str(yaml_file)])
        assert source() == {}

    def test_no_files(self) -> None:
        """Test with no files at all."""
        source = DeepMergedYamlSource(AppConfig, [])
        assert source() == {}


class TestMcpConfigDeepMerge:
    """Regression tests for MCP config deep merging.

    This is the motivating use case: config.yaml should be able to add MCP
    servers without losing defaults from defaults.yaml.
    """

    def test_config_yaml_adds_mcp_servers_to_defaults(self, tmp_path: Path) -> None:
        """Adding MCP servers in config.yaml preserves defaults.yaml servers."""
        defaults = tmp_path / "defaults.yaml"
        defaults.write_text(
            yaml.dump({
                "mcp_config": {
                    "mcpServers": {
                        "time": {"command": "uvx", "args": ["mcp-server-time"]},
                        "browser": {"command": "deno", "args": ["run", "-A"]},
                        "brave": {
                            "command": "deno",
                            "args": ["run", "--allow-net"],
                        },
                    }
                }
            })
        )
        config = tmp_path / "config.yaml"
        config.write_text(
            yaml.dump({
                "mcp_config": {
                    "mcpServers": {
                        "custom": {"command": "my-server", "args": ["--port=8080"]},
                    }
                }
            })
        )

        source = DeepMergedYamlSource(AppConfig, [str(defaults), str(config)])
        result = source()
        servers = result["mcp_config"]["mcpServers"]
        assert "time" in servers
        assert "browser" in servers
        assert "brave" in servers
        assert "custom" in servers
        assert len(servers) == 4

    def test_config_yaml_overrides_existing_server_args(self, tmp_path: Path) -> None:
        """config.yaml can override an existing server's configuration."""
        defaults = tmp_path / "defaults.yaml"
        defaults.write_text(
            yaml.dump({
                "mcp_config": {
                    "mcpServers": {
                        "time": {
                            "command": "uvx",
                            "args": ["mcp-server-time", "--tz=UTC"],
                        },
                    }
                }
            })
        )
        config = tmp_path / "config.yaml"
        config.write_text(
            yaml.dump({
                "mcp_config": {
                    "mcpServers": {
                        "time": {
                            "command": "uvx",
                            "args": ["mcp-server-time", "--tz=US/Eastern"],
                        },
                    }
                }
            })
        )

        source = DeepMergedYamlSource(AppConfig, [str(defaults), str(config)])
        result = source()
        assert result["mcp_config"]["mcpServers"]["time"]["args"] == [
            "mcp-server-time",
            "--tz=US/Eastern",
        ]


def test_mcp_config_expands_env_vars_in_http_urls_and_stdio_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MCP interpolation covers remote URLs as well as stdio configuration."""
    monkeypatch.setenv("MCP_HTTP_ORIGIN", "https://mcp.example.com")
    monkeypatch.setenv("MCP_BIN_DIR", "/opt/mcp/bin")
    monkeypatch.setenv("MCP_API_KEY", "secret-key")

    config = {
        "mcpServers": {
            "remote": {
                "transport": "streamable_http",
                "url": "${MCP_HTTP_ORIGIN}/api/mcp",
            },
            "local": {
                "command": "${MCP_BIN_DIR}/server",
                "args": ["--endpoint", "$MCP_HTTP_ORIGIN/status"],
                "env": {"API_KEY": "$MCP_API_KEY"},
            },
        }
    }

    expanded = expand_env_vars_in_dict(config)

    assert expanded["mcpServers"]["remote"]["url"] == (
        "https://mcp.example.com/api/mcp"
    )
    assert expanded["mcpServers"]["local"] == {
        "command": "/opt/mcp/bin/server",
        "args": ["--endpoint", "https://mcp.example.com/status"],
        "env": {"API_KEY": "secret-key"},
    }


class TestNestedConfigPartialOverride:
    """Tests for partial override of nested config via YAML layering."""

    def test_partial_override_preserves_other_fields(self, tmp_path: Path) -> None:
        """Overriding timezone in config.yaml preserves other processing_config fields."""
        defaults = tmp_path / "defaults.yaml"
        defaults.write_text(
            yaml.dump({
                "default_profile_settings": {
                    "processing_config": {
                        "timezone": "UTC",
                        "history_compact_at_tokens": 100_000,
                        "max_iterations": 5,
                    }
                }
            })
        )
        config = tmp_path / "config.yaml"
        config.write_text(
            yaml.dump({
                "default_profile_settings": {
                    "processing_config": {
                        "timezone": "America/New_York",
                    }
                }
            })
        )

        source = DeepMergedYamlSource(AppConfig, [str(defaults), str(config)])
        result = source()
        pc = result["default_profile_settings"]["processing_config"]
        assert pc["timezone"] == "America/New_York"
        assert pc["history_compact_at_tokens"] == 100_000
        assert pc["max_iterations"] == 5


class TestApplyEnvVarOverrides:
    """Tests for apply_env_var_overrides function."""

    def test_applies_simple_env_var(self) -> None:
        """Test applying a simple environment variable."""
        config: dict[str, Any] = {"model": "default-model"}
        with mock.patch.dict(os.environ, {"LLM_MODEL": "new-model"}, clear=False):
            apply_env_var_overrides(config)
        assert config["model"] == "new-model"

    def test_applies_metrics_env_vars(self) -> None:
        """The metrics exporter is configured entirely from the environment."""
        config: dict[str, Any] = {}
        with mock.patch.dict(
            os.environ,
            {
                "METRICS_ENABLED": "true",
                "METRICS_PORT": "9191",
                "METRICS_BIND_HOST": "0.0.0.0",
            },
            clear=False,
        ):
            apply_env_var_overrides(config)
        assert config["metrics_enabled"] is True
        assert config["metrics_port"] == 9191
        assert config["metrics_bind_host"] == "0.0.0.0"

    def test_applies_nested_env_var(self) -> None:
        """Test applying a nested environment variable."""
        config: dict[str, Any] = {"pwa_config": {}}
        with mock.patch.dict(os.environ, {"VAPID_PUBLIC_KEY": "test-key"}, clear=False):
            apply_env_var_overrides(config)
        assert config["pwa_config"]["vapid_public_key"] == "test-key"

    def test_applies_apns_env_vars(self) -> None:
        """APNs configuration is populated from environment variables."""
        config: dict[str, Any] = {"apns": {}}
        with mock.patch.dict(
            os.environ,
            {
                "APNS_TEAM_ID": "TEAM123",
                "APNS_KEY_ID": "KEY456",
                "APNS_BUNDLE_ID": "com.example.app",
                "APNS_USE_SANDBOX": "true",
            },
            clear=False,
        ):
            apply_env_var_overrides(config)
        assert config["apns"]["team_id"] == "TEAM123"
        assert config["apns"]["key_id"] == "KEY456"
        assert config["apns"]["bundle_id"] == "com.example.app"
        assert config["apns"]["use_sandbox"] is True

    def test_applies_int_env_var(self) -> None:
        """Test applying an integer environment variable."""
        config: dict[str, Any] = {"embedding_dimensions": 768}
        with mock.patch.dict(os.environ, {"EMBEDDING_DIMENSIONS": "1536"}, clear=False):
            apply_env_var_overrides(config)
        assert config["embedding_dimensions"] == 1536

    def test_applies_bool_env_var(self) -> None:
        """Test applying a boolean environment variable."""
        config: dict[str, Any] = {"debug_llm_messages": False}
        with mock.patch.dict(os.environ, {"DEBUG_LLM_MESSAGES": "true"}, clear=False):
            apply_env_var_overrides(config)
        assert config["debug_llm_messages"] is True

    def test_applies_list_env_var(self) -> None:
        """Test applying a list environment variable."""
        config: dict[str, Any] = {"allowed_user_ids": []}
        with mock.patch.dict(
            os.environ, {"ALLOWED_USER_IDS": "123,456,789"}, clear=False
        ):
            apply_env_var_overrides(config)
        assert config["allowed_user_ids"] == [123, 456, 789]

    def test_allowed_chat_ids_alias(self) -> None:
        """Test ALLOWED_CHAT_IDS as alias for ALLOWED_USER_IDS."""
        config: dict[str, Any] = {"allowed_user_ids": []}
        with mock.patch.dict(os.environ, {"ALLOWED_CHAT_IDS": "111,222"}, clear=False):
            apply_env_var_overrides(config)
        assert config["allowed_user_ids"] == [111, 222]

    def test_unset_env_var_preserves_default(self) -> None:
        """Test that unset env vars don't change values."""
        config: dict[str, Any] = {"model": "original-model"}
        # Ensure LLM_MODEL is not set
        env = {k: v for k, v in os.environ.items() if k != "LLM_MODEL"}
        with mock.patch.dict(os.environ, env, clear=True):
            apply_env_var_overrides(config)
        assert config["model"] == "original-model"

    def test_package_import_preserves_public_otel_env_vars(self) -> None:
        """Importing the package leaves standard OTel env vars intact."""
        code = (
            "import os; import family_assistant; "
            "print(os.environ.get('OTEL_TRACES_EXPORTER')); "
            "print(os.environ.get('OTEL_METRICS_EXPORTER')); "
            "print(os.environ.get('OTEL_EXPORTER_OTLP_TRACES_PROTOCOL')); "
            "print(os.environ.get('OTEL_PYTHON_METER_PROVIDER')); "
            "print(os.environ.get('OTEL_PYTHON_FASTAPI_EXCLUDED_URLS')); "
            "print(os.environ.get('OTEL_EXPORTER_OTLP_HEADERS'))"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            check=True,
            env={
                **os.environ,
                "OTEL_TRACES_EXPORTER": "otlp",
                "OTEL_METRICS_EXPORTER": "none",
                "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "http/protobuf",
                "OTEL_PYTHON_METER_PROVIDER": "opentelemetry.sdk.metrics.MeterProvider",
                "OTEL_PYTHON_FASTAPI_EXCLUDED_URLS": "/health",
                "OTEL_EXPORTER_OTLP_HEADERS": "authorization=Bearer token",
            },
            capture_output=True,
            text=True,
        )
        assert result.stdout.splitlines() == [
            "otlp",
            "none",
            "http/protobuf",
            "opentelemetry.sdk.metrics.MeterProvider",
            "/health",
            "authorization=Bearer token",
        ]

    def test_applies_mailgun_webhook_signing_key_env_var(self) -> None:
        """Test applying MAILGUN_WEBHOOK_SIGNING_KEY env var."""
        config: dict[str, Any] = {"email_intake": {}}
        with mock.patch.dict(
            os.environ, {"MAILGUN_WEBHOOK_SIGNING_KEY": "test-signing-key"}, clear=False
        ):
            apply_env_var_overrides(config)
        assert (
            config["email_intake"]["mailgun_webhook_signing_key"] == "test-signing-key"
        )


class TestApplyUserIdentityFile:
    """Tests for user identity file overlays."""

    def test_overlays_identity_file_on_configured_users(self, tmp_path: Path) -> None:
        config: dict[str, Any] = {
            "users": [
                {
                    "id": "alice@example.com",
                    "oidc": {"emails": ["alice@example.com"]},
                },
                {
                    "id": "bob@example.com",
                    "email_intake": {"sender_addresses": ["bob@gmail.com"]},
                },
            ]
        }
        identities_file = tmp_path / "users.yaml"
        identities_file.write_text(
            yaml.dump({
                "users": [
                    {
                        "id": "alice@example.com",
                        "telegram": {"user_ids": [123], "developer": True},
                    },
                    {
                        "id": "bob@example.com",
                        "telegram": {"user_ids": [456]},
                    },
                ]
            })
        )

        with mock.patch.dict(
            os.environ,
            {USER_IDENTITIES_FILE_ENV_VAR: str(identities_file)},
            clear=False,
        ):
            apply_user_identity_file(config)

        assert config["users"][0]["oidc"] == {"emails": ["alice@example.com"]}
        assert config["users"][0]["telegram"] == {
            "user_ids": [123],
            "developer": True,
        }
        assert config["users"][1]["email_intake"] == {
            "sender_addresses": ["bob@gmail.com"]
        }
        assert config["users"][1]["telegram"] == {"user_ids": [456]}

    def test_deep_merges_with_existing_user(self, tmp_path: Path) -> None:
        config: dict[str, Any] = {
            "users": [
                {
                    "id": "alice@example.com",
                    "telegram": {"user_ids": [123], "developer": False},
                    "email_intake": {"sender_addresses": ["alice@example.com"]},
                }
            ]
        }
        identities_file = tmp_path / "users.yaml"
        identities_file.write_text(
            yaml.dump([
                {
                    "id": "alice@example.com",
                    "telegram": {"developer": True},
                }
            ])
        )

        with mock.patch.dict(
            os.environ,
            {USER_IDENTITIES_FILE_ENV_VAR: str(identities_file)},
            clear=False,
        ):
            apply_user_identity_file(config)

        assert config["users"][0]["telegram"] == {
            "user_ids": [123],
            "developer": True,
        }
        assert config["users"][0]["email_intake"] == {
            "sender_addresses": ["alice@example.com"]
        }

    def test_can_create_user_from_bare_list_file(self, tmp_path: Path) -> None:
        config: dict[str, Any] = {"users": []}
        identities_file = tmp_path / "users.yaml"
        identities_file.write_text(
            yaml.dump([{"id": "alice@example.com", "telegram": {"user_ids": [123]}}])
        )

        with mock.patch.dict(
            os.environ,
            {USER_IDENTITIES_FILE_ENV_VAR: str(identities_file)},
            clear=False,
        ):
            apply_user_identity_file(config)

        assert config["users"] == [
            {"id": "alice@example.com", "telegram": {"user_ids": [123]}}
        ]

    def test_empty_env_var_is_ignored(self) -> None:
        config: dict[str, Any] = {"users": []}

        with mock.patch.dict(
            os.environ, {USER_IDENTITIES_FILE_ENV_VAR: "   "}, clear=False
        ):
            apply_user_identity_file(config)

        assert config == {"users": []}

    def test_missing_file_raises(self, tmp_path: Path) -> None:
        config: dict[str, Any] = {"users": []}
        identities_file = tmp_path / "missing.yaml"

        with (
            mock.patch.dict(
                os.environ,
                {USER_IDENTITIES_FILE_ENV_VAR: str(identities_file)},
                clear=False,
            ),
            pytest.raises(ValueError, match="file not found"),
        ):
            apply_user_identity_file(config)

    def test_invalid_users_shape_raises(self, tmp_path: Path) -> None:
        config: dict[str, Any] = {"users": []}
        identities_file = tmp_path / "users.yaml"
        identities_file.write_text(yaml.dump({"users": {"alice": {}}}))

        with (
            mock.patch.dict(
                os.environ,
                {USER_IDENTITIES_FILE_ENV_VAR: str(identities_file)},
                clear=False,
            ),
            pytest.raises(ValueError, match="users must be a list"),
        ):
            apply_user_identity_file(config)


class TestApplyCalendarEnvVars:
    """Tests for apply_calendar_env_vars function."""

    def test_applies_caldav_config(self) -> None:
        """Test applying CalDAV configuration from env."""
        config: dict[str, Any] = {"calendar_config": {}}
        env = {
            "CALDAV_USERNAME": "user",
            "CALDAV_PASSWORD": "pass",
            "CALDAV_CALENDAR_URLS": "https://cal1.example.com,https://cal2.example.com",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            apply_calendar_env_vars(config)

        assert config["calendar_config"]["caldav"]["username"] == "user"
        assert config["calendar_config"]["caldav"]["password"] == "pass"
        assert len(config["calendar_config"]["caldav"]["calendar_urls"]) == 2

    def test_applies_ical_config(self) -> None:
        """Test applying iCal configuration from env."""
        config: dict[str, Any] = {"calendar_config": {}}
        env = {"ICAL_URLS": "https://ical1.example.com,https://ical2.example.com"}
        with mock.patch.dict(os.environ, env, clear=False):
            apply_calendar_env_vars(config)

        assert len(config["calendar_config"]["ical"]["urls"]) == 2

    def test_preserves_duplicate_detection(self) -> None:
        """Test that duplicate_detection settings are preserved."""
        config: dict[str, Any] = {
            "calendar_config": {
                "duplicate_detection": {"enabled": True, "threshold": 0.5}
            }
        }
        env = {"ICAL_URLS": "https://ical.example.com"}
        with mock.patch.dict(os.environ, env, clear=False):
            apply_calendar_env_vars(config)

        assert config["calendar_config"]["duplicate_detection"]["enabled"] is True
        assert config["calendar_config"]["duplicate_detection"]["threshold"] == 0.5


class TestValidateTimezone:
    """Tests for timezone validation via Pydantic field_validator on ProcessingConfig."""

    def test_valid_timezone_accepted(self) -> None:
        """Test that valid timezone is accepted by Pydantic validation."""
        config = ProcessingConfig(timezone="America/New_York")
        assert config.timezone == "America/New_York"

    def test_invalid_timezone_raises_error(self) -> None:
        """Test that invalid timezone raises a ValidationError instead of silently defaulting."""
        with pytest.raises(ValidationError, match="Invalid timezone"):
            ProcessingConfig(timezone="Invalid/Timezone")


class TestDelegationSecurityLevel:
    """Tests for delegation security level enum parsing."""

    def test_default_security_level_is_confirm(self) -> None:
        config = ProcessingConfig()
        assert config.delegation_security_level == DelegationSecurityLevel.CONFIRM

    def test_security_level_parses_unrestricted(self) -> None:
        config = ProcessingConfig.model_validate({
            "delegation_security_level": "unrestricted"
        })
        assert config.delegation_security_level == DelegationSecurityLevel.UNRESTRICTED

    def test_legacy_none_security_level_still_parses(self) -> None:
        config = ProcessingConfig.model_validate({"delegation_security_level": "none"})
        assert config.delegation_security_level == DelegationSecurityLevel.NONE

    def test_invalid_security_level_rejected(self) -> None:
        with pytest.raises(ValidationError):
            ProcessingConfig.model_validate({
                "delegation_security_level": "definitely_invalid"
            })


class TestResolveServiceProfile:
    """Tests for resolve_service_profile function."""

    def test_merges_defaults(self) -> None:
        """Test that defaults are applied."""
        default_settings: dict[str, Any] = {
            "processing_config": {
                "prompts": {"system_prompt": "Default prompt"},
                "timezone": "UTC",
                "max_iterations": 10,
            },
            "tools_config": {},
            "chat_id_to_name_map": {},
            "slash_commands": [],
        }
        profile_def = {"id": "test_profile", "description": "Test"}
        result = resolve_service_profile(profile_def, default_settings, {})
        assert result["id"] == "test_profile"
        assert result["processing_config"]["timezone"] == "UTC"
        assert result["processing_config"]["max_iterations"] == 10

    def test_profile_overrides_defaults(self) -> None:
        """Test that profile-specific values override defaults."""
        default_settings: dict[str, Any] = {
            "processing_config": {"timezone": "UTC", "max_iterations": 10},
            "tools_config": {},
            "chat_id_to_name_map": {},
            "slash_commands": [],
        }
        profile_def = {
            "id": "test_profile",
            "processing_config": {"max_iterations": 50, "llm_model": "custom-model"},
        }
        result = resolve_service_profile(profile_def, default_settings, {})
        assert result["processing_config"]["max_iterations"] == 50
        assert result["processing_config"]["llm_model"] == "custom-model"
        # Timezone should still be from defaults
        assert result["processing_config"]["timezone"] == "UTC"

    @pytest.mark.parametrize(
        ("override", "via_prompts_yaml", "expected_docs"),
        [
            pytest.param({}, False, "App help", id="inherits-both"),
            pytest.param({"note_item_format": "- {title}"}, False, "App help"),
            pytest.param({"system_prompt": "Own prompt"}, False, None),
            pytest.param({"system_prompt": "Own prompt"}, True, None),
            pytest.param(
                {"system_prompt": "Own prompt", "system_prompt_docs": "Own docs"},
                False,
                "Own docs",
            ),
        ],
    )
    def test_system_prompt_docs_follow_the_system_prompt(
        self,
        override: dict[str, str],
        via_prompts_yaml: bool,
        expected_docs: str | None,
    ) -> None:
        """A profile replacing the system prompt does not inherit its docs."""
        default_settings: dict[str, Any] = {
            "processing_config": {
                "prompts": {
                    "system_prompt": "Base prompt",
                    "system_prompt_docs": "App help",
                },
            },
            "tools_config": {},
        }
        profile_def: dict[str, Any] = {"id": "test_profile"}
        prompts_yaml_profiles: dict[str, dict[str, Any]] = {}
        if via_prompts_yaml:
            prompts_yaml_profiles["test_profile"] = override
        else:
            profile_def["processing_config"] = {"prompts": override}

        result = resolve_service_profile(
            profile_def, default_settings, prompts_yaml_profiles
        )

        assert (
            result["processing_config"]["prompts"].get("system_prompt_docs")
            == expected_docs
        )

    @pytest.mark.parametrize(
        ("key", "default_value", "override"),
        [
            ("history_compact_at_tokens", 100_000, 0),
            ("history_min_turns", 2, 0),
            ("web_history_compact_at_tokens", 200_000, 0),
            ("web_history_min_turns", 4, 0),
        ],
    )
    def test_history_window_settings_are_overridable(
        self, key: str, default_value: int, override: int
    ) -> None:
        """Profile history settings override inherited defaults, including zero."""
        default_settings: dict[str, Any] = {
            "processing_config": {key: default_value},
            "tools_config": {},
        }
        profile_def = {
            "id": "test_profile",
            "processing_config": {key: override},
        }
        result = resolve_service_profile(profile_def, default_settings, {})
        assert result["processing_config"][key] == override

    def test_declared_model_drops_inherited_retry_config(self) -> None:
        """A profile declaring its own model must not inherit the default retry chain."""
        default_settings: dict[str, Any] = {
            "processing_config": {
                "timezone": "UTC",
                "retry_config": {
                    "primary": {"provider": "google", "model": "gemini-3.8-flash"},
                    "fallback": {"provider": "openai", "model": "gpt-5.5"},
                },
            },
            "tools_config": {},
            "chat_id_to_name_map": {},
            "slash_commands": [],
        }
        profile_def = {
            "id": "test_profile",
            "processing_config": {"provider": "google", "llm_model": "custom-model"},
        }
        result = resolve_service_profile(profile_def, default_settings, {})
        assert result["processing_config"]["retry_config"] is None
        assert result["processing_config"]["llm_model"] == "custom-model"

    def test_declared_retry_config_is_kept_alongside_model(self) -> None:
        """A profile declaring its own retry_config keeps it (complex_tasks pattern)."""
        default_settings: dict[str, Any] = {
            "processing_config": {
                "timezone": "UTC",
                "retry_config": {
                    "primary": {"provider": "google", "model": "gemini-3.8-flash"},
                },
            },
            "tools_config": {},
            "chat_id_to_name_map": {},
            "slash_commands": [],
        }
        own_retry = {"primary": {"provider": "openai", "model": "gpt-5.6-sol"}}
        profile_def = {
            "id": "test_profile",
            "processing_config": {
                "provider": "openai",
                "llm_model": "gpt-5.6-sol",
                "retry_config": own_retry,
            },
        }
        result = resolve_service_profile(profile_def, default_settings, {})
        assert result["processing_config"]["retry_config"] == own_retry

    def test_profile_without_model_inherits_retry_config(self) -> None:
        """A profile declaring no model keeps the inherited default retry chain."""
        default_retry = {
            "primary": {"provider": "google", "model": "gemini-3.8-flash"},
        }
        default_settings: dict[str, Any] = {
            "processing_config": {"timezone": "UTC", "retry_config": default_retry},
            "tools_config": {},
            "chat_id_to_name_map": {},
            "slash_commands": [],
        }
        profile_def = {
            "id": "test_profile",
            "processing_config": {"max_iterations": 50},
        }
        result = resolve_service_profile(profile_def, default_settings, {})
        assert result["processing_config"]["retry_config"] == default_retry

    def test_model_tier_is_overridable_by_a_profile(self) -> None:
        default_settings: dict[str, Any] = {
            "processing_config": {"timezone": "UTC", "model_tier": "standard"},
            "tools_config": {},
            "chat_id_to_name_map": {},
            "slash_commands": [],
        }
        profile_def = {
            "id": "test_profile",
            "processing_config": {"model_tier": "deep"},
        }

        result = resolve_service_profile(profile_def, default_settings, {})

        assert result["processing_config"]["model_tier"] == "deep"

    def test_declared_tier_drops_the_inherited_chain_and_model(self) -> None:
        """A tier is what the profile runs on, so an inherited model cannot win."""
        default_settings: dict[str, Any] = {
            "processing_config": {
                "timezone": "UTC",
                "provider": "google",
                "llm_model": "gemini-3.8-flash",
                "retry_config": {
                    "primary": {"provider": "google", "model": "gemini-3.8-flash"},
                },
            },
            "tools_config": {},
            "chat_id_to_name_map": {},
            "slash_commands": [],
        }
        profile_def = {
            "id": "test_profile",
            "processing_config": {"model_tier": "deep"},
        }

        result = resolve_service_profile(profile_def, default_settings, {})

        assert result["processing_config"]["model_tier"] == "deep"
        assert result["processing_config"]["retry_config"] is None
        assert result["processing_config"]["llm_model"] is None
        assert result["processing_config"]["provider"] is None

    def test_declared_inline_model_drops_the_inherited_tier(self) -> None:
        """`assistant.py` builds from the tier, so it would win over the model."""
        default_settings: dict[str, Any] = {
            "processing_config": {"timezone": "UTC", "model_tier": "standard"},
            "tools_config": {},
            "chat_id_to_name_map": {},
            "slash_commands": [],
        }
        profile_def = {
            "id": "test_profile",
            "processing_config": {
                "provider": "anthropic",
                "llm_model": "claude-opus-5",
            },
        }

        result = resolve_service_profile(profile_def, default_settings, {})

        assert result["processing_config"]["model_tier"] is None
        assert result["processing_config"]["llm_model"] == "claude-opus-5"

    def test_declared_retry_chain_drops_the_inherited_tier(self) -> None:
        default_settings: dict[str, Any] = {
            "processing_config": {"timezone": "UTC", "model_tier": "standard"},
            "tools_config": {},
            "chat_id_to_name_map": {},
            "slash_commands": [],
        }
        own_retry = {"primary": {"provider": "openai", "model": "gpt-5.6-luna"}}
        profile_def = {
            "id": "test_profile",
            "processing_config": {"retry_config": own_retry},
        }

        result = resolve_service_profile(profile_def, default_settings, {})

        assert result["processing_config"]["model_tier"] is None
        assert result["processing_config"]["retry_config"] == own_retry

    def test_declaring_a_tier_and_an_inline_model_together_is_an_error(self) -> None:
        """Both cannot be what the profile runs on, so neither is chosen for it."""
        default_settings: dict[str, Any] = {
            "processing_config": {"timezone": "UTC"},
            "tools_config": {},
            "chat_id_to_name_map": {},
            "slash_commands": [],
        }
        profile_def = {
            "id": "test_profile",
            "processing_config": {
                "model_tier": "deep",
                "llm_model": "claude-opus-5",
            },
        }

        with pytest.raises(ValueError, match="either a tier or an inline model"):
            resolve_service_profile(profile_def, default_settings, {})

    def test_allowed_model_tiers_are_replaced_not_merged(self) -> None:
        """An eligibility list must narrow, so a merge could only widen it."""
        default_settings: dict[str, Any] = {
            "processing_config": {"timezone": "UTC", "model_tier": "standard"},
            "tools_config": {},
            "chat_id_to_name_map": {},
            "slash_commands": [],
            "allowed_model_tiers": ["standard", "deep", "frontier"],
        }
        profile_def = {
            "id": "test_profile",
            "allowed_model_tiers": ["standard"],
        }

        result = resolve_service_profile(profile_def, default_settings, {})

        assert result["allowed_model_tiers"] == ["standard"]

    def test_inherited_allowed_model_tiers_drop_with_an_inline_model(self) -> None:
        """Tier eligibility means nothing to a profile pinned to one model."""
        default_settings: dict[str, Any] = {
            "processing_config": {"timezone": "UTC", "model_tier": "standard"},
            "tools_config": {},
            "chat_id_to_name_map": {},
            "slash_commands": [],
            "allowed_model_tiers": ["standard", "deep"],
        }
        profile_def = {
            "id": "test_profile",
            "processing_config": {"llm_model": "claude-opus-5"},
        }

        result = resolve_service_profile(profile_def, default_settings, {})

        assert result["allowed_model_tiers"] is None

    def test_inherited_auto_model_tiers_drop_with_an_inline_model(self) -> None:
        """Both eligibility lists follow the same rule, not just the first."""
        default_settings: dict[str, Any] = {
            "processing_config": {"timezone": "UTC", "model_tier": "standard"},
            "tools_config": {},
            "chat_id_to_name_map": {},
            "slash_commands": [],
            "allowed_model_tiers": ["standard", "deep"],
            "auto_model_tiers": ["standard", "deep"],
        }
        profile_def = {
            "id": "test_profile",
            "processing_config": {"llm_model": "claude-opus-5"},
        }

        result = resolve_service_profile(profile_def, default_settings, {})

        assert result["auto_model_tiers"] is None

    def test_auto_model_tiers_are_replaced_not_merged(self) -> None:
        """The tiers a model may select on its own must narrow, never widen."""
        default_settings: dict[str, Any] = {
            "processing_config": {"timezone": "UTC", "model_tier": "standard"},
            "tools_config": {},
            "chat_id_to_name_map": {},
            "slash_commands": [],
            "auto_model_tiers": ["standard", "deep"],
        }
        profile_def = {
            "id": "test_profile",
            "auto_model_tiers": ["standard"],
        }

        result = resolve_service_profile(profile_def, default_settings, {})

        assert result["auto_model_tiers"] == ["standard"]

    def test_profile_taint_policy_overrides_are_preserved(self) -> None:
        """Profile-level runtime taint policy must survive profile resolution."""
        default_settings: dict[str, Any] = {
            "processing_config": {"timezone": "UTC", "max_iterations": 10},
            "tools_config": {},
            "taint_policy": {
                "mode": "observe",
                "matrix_overrides": {"unknown_external": {"sandbox_network": "deny"}},
            },
            "chat_id_to_name_map": {},
            "slash_commands": [],
        }
        profile_def = {
            "id": "test_profile",
            "taint_policy": {
                "mode": "enforce",
                "matrix_overrides": {"unknown_external": {"artifact_write": "confirm"}},
            },
        }

        result = resolve_service_profile(profile_def, default_settings, {})

        assert result["taint_policy"] == profile_def["taint_policy"]

    def test_structured_adjudicate_cell_survives_profile_resolution(self) -> None:
        default_settings: dict[str, Any] = {
            "processing_config": {"timezone": "UTC", "max_iterations": 10},
            "tools_config": {},
            "chat_id_to_name_map": {},
            "slash_commands": [],
        }
        profile_def = {
            "id": "test_profile",
            "taint_policy": {
                "matrix_overrides": {
                    "unknown_external": {
                        "sandbox_network": {
                            "outcome": "adjudicate",
                            "verdict_floor": "confirm",
                            "fallback": "deny",
                        }
                    }
                }
            },
        }

        result = resolve_service_profile(profile_def, default_settings, {})

        assert result["taint_policy"] == profile_def["taint_policy"]

    def test_app_config_parses_structured_adjudicate_cell(self) -> None:
        config = AppConfig.model_validate({
            "taint_policy": {
                "matrix_overrides": {
                    "unknown_external": {
                        "sandbox_network": {
                            "outcome": "adjudicate",
                            "verdict_floor": "confirm",
                            "fallback": "deny",
                        }
                    }
                }
            }
        })

        cell = config.taint_policy.matrix_overrides[SourceTrustTier.UNKNOWN_EXTERNAL][
            SinkClass.SANDBOX_NETWORK
        ]
        assert isinstance(cell, TaintAdjudicateCell)
        assert cell.outcome is TaintPolicyOutcome.ADJUDICATE
        assert cell.verdict_floor is TaintPolicyOutcome.CONFIRM
        assert cell.fallback is TaintPolicyOutcome.DENY

    def test_profile_with_explicit_timezone_overrides_default(self) -> None:
        """Profile that explicitly sets timezone uses its own value."""
        default_settings: dict[str, Any] = {
            "processing_config": {"timezone": "Australia/Sydney", "max_iterations": 10},
            "tools_config": {},
            "chat_id_to_name_map": {},
            "slash_commands": [],
        }
        profile_def = {
            "id": "test_profile",
            "processing_config": {"timezone": "America/New_York"},
        }
        result = resolve_service_profile(profile_def, default_settings, {})
        assert result["processing_config"]["timezone"] == "America/New_York"

    def test_prompts_yaml_merged_before_config_yaml(self) -> None:
        """Test that prompts.yaml service_profiles are merged before config.yaml."""
        default_settings: dict[str, Any] = {
            "processing_config": {
                "prompts": {"system_prompt": "Default prompt"},
            },
            "tools_config": {},
            "chat_id_to_name_map": {},
            "slash_commands": [],
        }
        prompts_yaml_profiles = {"my_profile": {"system_prompt": "Prompts YAML prompt"}}
        profile_def = {"id": "my_profile"}

        result = resolve_service_profile(
            profile_def, default_settings, prompts_yaml_profiles
        )
        assert (
            result["processing_config"]["prompts"]["system_prompt"]
            == "Prompts YAML prompt"
        )

    def test_config_yaml_overrides_prompts_yaml(self) -> None:
        """Test that config.yaml prompts override prompts.yaml."""
        default_settings: dict[str, Any] = {
            "processing_config": {
                "prompts": {"system_prompt": "Default prompt"},
            },
            "tools_config": {},
            "chat_id_to_name_map": {},
            "slash_commands": [],
        }
        prompts_yaml_profiles = {"my_profile": {"system_prompt": "Prompts YAML prompt"}}
        profile_def = {
            "id": "my_profile",
            "processing_config": {"prompts": {"system_prompt": "Config YAML prompt"}},
        }

        result = resolve_service_profile(
            profile_def, default_settings, prompts_yaml_profiles
        )
        assert (
            result["processing_config"]["prompts"]["system_prompt"]
            == "Config YAML prompt"
        )

    def test_tools_config_merges_profile_overrides_with_defaults(self) -> None:
        """Profiles can tune tools_config without dropping inherited lazy tools."""
        default_settings: dict[str, Any] = {
            "processing_config": {},
            "tools_config": {
                "confirmation_timeout_seconds": 60.0,
                "on_demand_local_tools": ["lazy_default"],
                "on_demand_mcp_server_ids": ["vikunja", "trino"],
                "mcp_initialization_timeout_seconds": 10,
            },
            "chat_id_to_name_map": {},
            "slash_commands": [],
        }
        profile_def = {
            "id": "test_profile",
            "tools_config": {
                "confirmation_timeout_seconds": 120.0,
                "on_demand_local_tools": ["specific_tool"],
                "on_demand_mcp_server_ids": ["homeassistant"],
            },
        }
        result = resolve_service_profile(profile_def, default_settings, {})
        assert result["tools_config"] == {
            "confirmation_timeout_seconds": 120.0,
            "on_demand_local_tools": ["lazy_default", "specific_tool"],
            "on_demand_mcp_server_ids": ["vikunja", "trino", "homeassistant"],
            "mcp_initialization_timeout_seconds": 10,
        }

    def test_tools_config_scalar_override_preserves_on_demand_lists(self) -> None:
        """Regression test for email_intake timeout overriding all lazy MCP IDs."""
        default_settings: dict[str, Any] = {
            "processing_config": {},
            "tools_config": {
                "confirmation_timeout_seconds": 60.0,
                "on_demand_mcp_server_ids": ["vikunja", "code-execution"],
            },
            "chat_id_to_name_map": {},
            "slash_commands": [],
        }
        profile_def = {
            "id": "email_intake",
            "tools_config": {"confirmation_timeout_seconds": 86400.0},
        }
        result = resolve_service_profile(profile_def, default_settings, {})
        assert result["tools_config"] == {
            "confirmation_timeout_seconds": 86400.0,
            "on_demand_mcp_server_ids": ["vikunja", "code-execution"],
        }

    def test_tools_policy_inherited_from_defaults(self) -> None:
        """Test that tools_policy is inherited when the profile does not override it."""
        default_settings: dict[str, Any] = {
            "processing_config": {},
            "tools_config": {},
            "tools_policy": {
                "default_decision": "deny",
                "rules": [
                    {
                        "match": {"names": ["get_note"]},
                        "decision": "allow",
                        "priority": 10,
                    }
                ],
            },
            "chat_id_to_name_map": {},
            "slash_commands": [],
        }
        profile_def = {"id": "test_profile"}

        result = resolve_service_profile(profile_def, default_settings, {})

        assert result["tools_policy"] == default_settings["tools_policy"]

    def test_tools_policy_replaced_entirely(self) -> None:
        """Test that tools_policy is replaced, not merged."""
        default_settings: dict[str, Any] = {
            "processing_config": {},
            "tools_config": {},
            "tools_policy": {
                "default_decision": "deny",
                "rules": [
                    {
                        "match": {"names": ["tool1", "tool2"]},
                        "decision": "allow",
                        "priority": 10,
                    }
                ],
            },
            "chat_id_to_name_map": {},
            "slash_commands": [],
        }
        profile_def = {
            "id": "test_profile",
            "tools_policy": {
                "default_decision": "deny",
                "rules": [
                    {
                        "match": {"names": ["specific_tool"]},
                        "decision": "allow",
                        "priority": 10,
                    }
                ],
            },
        }

        result = resolve_service_profile(profile_def, default_settings, {})

        assert result["tools_policy"] == profile_def["tools_policy"]

    def test_slash_commands_replaced(self) -> None:
        """Test that slash_commands list is replaced, not merged."""
        default_settings: dict[str, Any] = {
            "processing_config": {},
            "tools_config": {},
            "chat_id_to_name_map": {},
            "slash_commands": ["/default"],
        }
        profile_def = {"id": "test_profile", "slash_commands": ["/custom1", "/custom2"]}
        result = resolve_service_profile(profile_def, default_settings, {})
        assert result["slash_commands"] == ["/custom1", "/custom2"]

    def test_retry_config_inherited_when_profile_has_none(self) -> None:
        """Test that retry_config from defaults is inherited when profile has None.

        This reproduces a bug where Pydantic model defaults (retry_config: None)
        would overwrite the inherited retry_config from default_profile_settings.
        """
        default_settings: dict[str, Any] = {
            "processing_config": {
                "timezone": "UTC",
                "retry_config": {
                    "primary": {
                        "provider": "google",
                        "model": "gemini-3.1-pro-preview",
                    },
                    "fallback": {"provider": "openai", "model": "gpt-5.5"},
                },
            },
            "tools_config": {},
            "chat_id_to_name_map": {},
            "slash_commands": [],
        }
        # Profile has retry_config: None (as Pydantic model defaults would produce)
        profile_def: dict[str, Any] = {
            "id": "test_profile",
            "description": "Test profile",
            "processing_config": {
                "retry_config": None,  # Pydantic default - should NOT override
                "provider": None,  # Pydantic default
                "llm_model": None,  # Pydantic default
            },
        }
        result = resolve_service_profile(profile_def, default_settings, {})

        # retry_config should be inherited from defaults, not overwritten with None
        assert result["processing_config"]["retry_config"] is not None
        assert (
            result["processing_config"]["retry_config"]["primary"]["provider"]
            == "google"
        )
        assert (
            result["processing_config"]["retry_config"]["primary"]["model"]
            == "gemini-3.1-pro-preview"
        )

    def test_retry_config_can_be_explicitly_overridden(self) -> None:
        """Test that profile can explicitly override retry_config."""
        default_settings: dict[str, Any] = {
            "processing_config": {
                "timezone": "UTC",
                "retry_config": {
                    "primary": {
                        "provider": "google",
                        "model": "gemini-3.1-pro-preview",
                    },
                    "fallback": {"provider": "openai", "model": "gpt-5.5"},
                },
            },
            "tools_config": {},
            "chat_id_to_name_map": {},
            "slash_commands": [],
        }
        # Profile explicitly sets a different retry_config
        profile_def: dict[str, Any] = {
            "id": "test_profile",
            "processing_config": {
                "retry_config": {
                    "primary": {"provider": "openai", "model": "gpt-4o"},
                },
            },
        }
        result = resolve_service_profile(profile_def, default_settings, {})

        # retry_config should be the profile's explicit value
        assert (
            result["processing_config"]["retry_config"]["primary"]["provider"]
            == "openai"
        )
        assert (
            result["processing_config"]["retry_config"]["primary"]["model"] == "gpt-4o"
        )

    def test_remote_a2a_copied_from_profile(self) -> None:
        """Test that remote_a2a config is preserved in the resolved profile."""
        default_settings: dict[str, Any] = {
            "processing_config": {"timezone": "UTC"},
            "tools_config": {},
            "chat_id_to_name_map": {},
            "slash_commands": [],
        }
        remote_a2a_config = {
            "agent_url": "https://agent.example.com/a2a",
            "auth": {"type": "bearer", "token_env": "AGENT_TOKEN"},
            "timeout_seconds": 120.0,
            "skills_description": "Remote agent skills",
        }
        profile_def = {
            "id": "remote_agent",
            "description": "A remote A2A agent",
            "remote_a2a": remote_a2a_config,
        }
        result = resolve_service_profile(profile_def, default_settings, {})
        assert result["remote_a2a"] == remote_a2a_config

    def test_a_remote_profile_inherits_no_tier_eligibility_list(self) -> None:
        """An operator's default eligibility must not make a remote unbootable.

        `validate_profile_model_tier` refuses any eligibility list on a profile
        with no `model_tier`, and a remote profile has none by construction --
        so an inherited list would fail startup for every remote profile in a
        deployment whose defaults mention tiers at all.
        """
        default_settings: dict[str, Any] = {
            "processing_config": {"timezone": "UTC", "model_tier": "standard"},
            "tools_config": {},
            "chat_id_to_name_map": {},
            "slash_commands": [],
            "allowed_model_tiers": ["standard", "deep"],
            "auto_model_tiers": ["standard"],
        }
        profile_def = {
            "id": "remote_agent",
            "remote_a2a": {
                "agent_url": "https://agent.example.com/a2a",
                "auth": {"type": "bearer", "token_env": "AGENT_TOKEN"},
            },
        }

        result = resolve_service_profile(profile_def, default_settings, {})

        assert result["allowed_model_tiers"] is None
        assert result["auto_model_tiers"] is None
        assert (
            validate_profile_model_tier(
                ServiceProfile.model_validate(result),
                {"standard": ModelTierConfig(chain=[RetryModelConfig(model="m")])},
            )
            is None
        )

    def test_a_profile_naming_a_model_inherits_no_auto_routing(self) -> None:
        """An inherited routing policy means nothing without an inherited tier.

        The profile's own model displaces the defaults block's tier, so the
        policy that qualified it goes too: Auto would otherwise run a classifier
        before every turn to choose between tiers this profile does not use.
        """
        default_settings: dict[str, Any] = {
            "processing_config": {
                "timezone": "UTC",
                "model_tier": "standard",
                "model_selection": "auto",
            },
            "tools_config": {},
            "chat_id_to_name_map": {},
            "slash_commands": [],
            "auto_model_tiers": ["standard"],
            "auto_routing_guidance": "Prefer standard.",
        }
        profile_def = {
            "id": "pinned_profile",
            "processing_config": {"llm_model": "some-model"},
        }

        result = resolve_service_profile(profile_def, default_settings, {})

        assert result["processing_config"]["model_tier"] is None
        assert result["processing_config"]["model_selection"] == "explicit"
        assert result["auto_model_tiers"] is None
        assert result["auto_routing_guidance"] is None
        assert (
            validate_profile_model_tier(
                ServiceProfile.model_validate(result),
                {"standard": ModelTierConfig(chain=[RetryModelConfig(model="m")])},
            )
            is None
        )

    def test_remote_a2a_absent_when_not_in_profile(self) -> None:
        """Test that remote_a2a is not added when not in profile definition."""
        default_settings: dict[str, Any] = {
            "processing_config": {"timezone": "UTC"},
            "tools_config": {},
            "chat_id_to_name_map": {},
            "slash_commands": [],
        }
        profile_def = {"id": "local_profile", "description": "A local profile"}
        result = resolve_service_profile(profile_def, default_settings, {})
        assert "remote_a2a" not in result


class TestResolveAllServiceProfiles:
    """Tests for resolve_all_service_profiles function."""

    def test_creates_default_profile_when_none_defined(self) -> None:
        """Test that a default profile is created when none are defined."""
        config_data: dict[str, Any] = {
            "service_profiles": [],
            "default_service_profile_id": "default_assistant",
            "model": "test-model",
            "default_profile_settings": {
                "processing_config": {"timezone": "UTC"},
                "tools_config": {},
                "chat_id_to_name_map": {},
                "slash_commands": [],
            },
        }
        profiles = resolve_all_service_profiles(config_data, {})
        assert len(profiles) == 1
        assert profiles[0]["id"] == "default_assistant"

    def test_resolves_multiple_profiles(self) -> None:
        """Test resolving multiple profiles."""
        config_data: dict[str, Any] = {
            "service_profiles": [
                {"id": "profile1", "description": "First"},
                {"id": "profile2", "description": "Second"},
            ],
            "default_service_profile_id": "profile1",
            "model": "test-model",
            "default_profile_settings": {
                "processing_config": {"timezone": "UTC"},
                "tools_config": {},
                "chat_id_to_name_map": {},
                "slash_commands": [],
            },
        }
        profiles = resolve_all_service_profiles(config_data, {})
        assert len(profiles) == 2
        assert profiles[0]["id"] == "profile1"
        assert profiles[1]["id"] == "profile2"


class TestLoadConfig:
    """Integration tests for the complete load_config function."""

    def test_loads_field_defaults_only(self, tmp_path: Path) -> None:
        """Test loading with no config files uses pydantic field defaults."""
        defaults_file = tmp_path / "nonexistent_defaults.yaml"
        config_file = tmp_path / "nonexistent.yaml"
        prompts_file = tmp_path / "nonexistent_prompts.yaml"

        config = load_config(
            defaults_file_path=str(defaults_file),
            config_file_path=str(config_file),
            prompts_file_path=str(prompts_file),
            load_dotenv_file=False,
        )

        assert config.model == "gemini/gemini-helium"
        assert config.database_url == "sqlite+aiosqlite:///family_assistant.db"

    def test_user_selectable_survives_partial_operator_override(
        self, tmp_path: Path
    ) -> None:
        """An operator override that does not mention the flag keeps it."""
        defaults_file = tmp_path / "defaults.yaml"
        defaults_file.write_text(
            yaml.dump({
                "service_profiles": [
                    {"id": "default_assistant", "user_selectable": True},
                    {"id": "coder", "user_selectable": True},
                    {"id": "internal"},
                ]
            })
        )
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            yaml.dump({
                "service_profiles": [
                    {"id": "coder", "description": "Operator coder"},
                    {"id": "operator_added"},
                ]
            })
        )

        config = load_config(
            defaults_file_path=str(defaults_file),
            config_file_path=str(config_file),
            prompts_file_path=str(tmp_path / "prompts.yaml"),
            load_dotenv_file=False,
        )

        selectable = {p.id: p.user_selectable for p in config.service_profiles}
        assert selectable == {
            "default_assistant": True,
            "coder": True,
            "internal": False,
            "operator_added": False,
        }

    def test_experiment_on_a_shipped_profile_loads_beside_operator_profiles(
        self, tmp_path: Path
    ) -> None:
        """Operator profiles merge by id, so the shipped ones still exist."""
        defaults_file = tmp_path / "defaults.yaml"
        defaults_file.write_text(
            yaml.dump({
                "model_tiers": {
                    tier: {"chain": [{"provider": "openai", "model": tier}]}
                    for tier in ("standard", "argon")
                },
                "service_profiles": [
                    {"id": "default_assistant"},
                    {"id": "coder"},
                ],
            })
        )
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            yaml.dump({
                "service_profiles": [{"id": "coder", "description": "Operator coder"}],
                "experiments": [
                    {
                        "id": "exp",
                        "profiles": ["default_assistant"],
                        "arms": {"standard": 1, "argon": 1},
                    }
                ],
            })
        )

        config = load_config(
            defaults_file_path=str(defaults_file),
            config_file_path=str(config_file),
            prompts_file_path=str(tmp_path / "prompts.yaml"),
            load_dotenv_file=False,
        )

        assert [e.profiles for e in config.experiments] == [["default_assistant"]]

    def test_reviewer_model_override_is_not_shadowed_by_shipped_retry(
        self, tmp_path: Path
    ) -> None:
        """The shipped review fallback chain leaves its primary to provider/model.

        The reviewer fills an unset retry primary from ``provider`` and
        ``model``, so naming one in defaults.yaml would silently win over a
        deployment that sets its own reviewer model.
        """
        shipped_defaults = Path(__file__).resolve().parents[2] / "defaults.yaml"
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            yaml.dump({
                "tool_call_review": {"provider": "openai", "model": "gpt-5.6-terra"}
            })
        )
        prompts_file = tmp_path / "prompts.yaml"
        prompts_file.write_text(yaml.dump({"system_prompt": "Test prompt"}))

        config = load_config(
            defaults_file_path=str(shipped_defaults),
            config_file_path=str(config_file),
            prompts_file_path=str(prompts_file),
            load_dotenv_file=False,
        )

        review = config.tool_call_review
        assert review is not None
        assert review.model == "gpt-5.6-terra"
        assert review.retry_config is not None
        assert review.retry_config.primary.provider is None
        assert review.retry_config.primary.model is None

    def test_defaults_yaml_overrides_field_defaults(self, tmp_path: Path) -> None:
        """Test that defaults.yaml overrides pydantic field defaults."""
        defaults_file = tmp_path / "defaults.yaml"
        defaults_file.write_text(
            yaml.dump({
                "model": "defaults-model",
                "server_url": "http://defaults.example.com",
            })
        )
        config_file = tmp_path / "nonexistent_config.yaml"
        prompts_file = tmp_path / "prompts.yaml"
        prompts_file.write_text(yaml.dump({"system_prompt": "Test prompt"}))

        config = load_config(
            defaults_file_path=str(defaults_file),
            config_file_path=str(config_file),
            prompts_file_path=str(prompts_file),
            load_dotenv_file=False,
        )

        assert config.model == "defaults-model"
        assert config.server_url == "http://defaults.example.com"

    def test_embedding_dimensions_unset_not_in_fields_set(self, tmp_path: Path) -> None:
        """Unconfigured embedding_dimensions must not appear in model_fields_set.

        The OpenAI embedding provider only forwards the optional `dimensions`
        request parameter when the operator configured embedding_dimensions, and
        relies on model_fields_set as that signal. The load path round-trips
        through model_dump()/model_validate(), which would otherwise mark the
        1536 field default as explicitly set.
        """
        defaults_file = tmp_path / "defaults.yaml"
        defaults_file.write_text(yaml.dump({}))
        config_file = tmp_path / "nonexistent_config.yaml"
        prompts_file = tmp_path / "prompts.yaml"
        prompts_file.write_text(yaml.dump({"system_prompt": "Test prompt"}))

        config = load_config(
            defaults_file_path=str(defaults_file),
            config_file_path=str(config_file),
            prompts_file_path=str(prompts_file),
            load_dotenv_file=False,
        )

        assert "embedding_dimensions" not in config.model_fields_set
        assert config.embedding_dimensions == 1536

    def test_embedding_dimensions_env_in_fields_set(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An explicit EMBEDDING_DIMENSIONS env var marks the field as set."""
        defaults_file = tmp_path / "defaults.yaml"
        defaults_file.write_text(yaml.dump({}))
        config_file = tmp_path / "nonexistent_config.yaml"
        prompts_file = tmp_path / "prompts.yaml"
        prompts_file.write_text(yaml.dump({"system_prompt": "Test prompt"}))

        monkeypatch.setenv("EMBEDDING_DIMENSIONS", "256")

        config = load_config(
            defaults_file_path=str(defaults_file),
            config_file_path=str(config_file),
            prompts_file_path=str(prompts_file),
            load_dotenv_file=False,
        )

        assert "embedding_dimensions" in config.model_fields_set
        assert config.embedding_dimensions == 256

    def test_embedding_dimensions_yaml_in_fields_set(self, tmp_path: Path) -> None:
        """An explicit embedding_dimensions in config.yaml marks the field set."""
        defaults_file = tmp_path / "defaults.yaml"
        defaults_file.write_text(yaml.dump({}))
        config_file = tmp_path / "config.yaml"
        config_file.write_text(yaml.dump({"embedding_dimensions": 768}))
        prompts_file = tmp_path / "prompts.yaml"
        prompts_file.write_text(yaml.dump({"system_prompt": "Test prompt"}))

        config = load_config(
            defaults_file_path=str(defaults_file),
            config_file_path=str(config_file),
            prompts_file_path=str(prompts_file),
            load_dotenv_file=False,
        )

        assert "embedding_dimensions" in config.model_fields_set
        assert config.embedding_dimensions == 768

    def test_load_config_applies_user_identities_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test loading user identity overlays from a configured file."""
        defaults_file = tmp_path / "defaults.yaml"
        defaults_file.write_text(yaml.dump({}))
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            yaml.dump({
                "users": [
                    {
                        "id": "alice@example.com",
                        "oidc": {"emails": ["alice@example.com"]},
                    }
                ]
            })
        )
        prompts_file = tmp_path / "prompts.yaml"
        prompts_file.write_text(yaml.dump({}))
        identities_file = tmp_path / "users.yaml"
        identities_file.write_text(
            yaml.dump({
                "users": [
                    {
                        "id": "alice@example.com",
                        "telegram": {"user_ids": [123], "developer": True},
                    }
                ]
            })
        )

        monkeypatch.setenv(USER_IDENTITIES_FILE_ENV_VAR, str(identities_file))

        config = load_config(
            defaults_file_path=str(defaults_file),
            config_file_path=str(config_file),
            prompts_file_path=str(prompts_file),
            load_dotenv_file=False,
        )

        assert len(config.users) == 1
        assert config.users[0].telegram.user_ids == {123}
        assert config.users[0].telegram.developer is True

    def test_config_yaml_overrides_defaults_yaml(self, tmp_path: Path) -> None:
        """Test that config.yaml (operator) overrides defaults.yaml (shipped)."""
        defaults_file = tmp_path / "defaults.yaml"
        defaults_file.write_text(
            yaml.dump({
                "model": "defaults-model",
                "server_url": "http://defaults.example.com",
                "database_url": "sqlite:///defaults.db",
            })
        )
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            yaml.dump({
                "model": "operator-model",
                # server_url not specified - should use defaults.yaml value
            })
        )
        prompts_file = tmp_path / "prompts.yaml"
        prompts_file.write_text(yaml.dump({"system_prompt": "Test prompt"}))

        config = load_config(
            defaults_file_path=str(defaults_file),
            config_file_path=str(config_file),
            prompts_file_path=str(prompts_file),
            load_dotenv_file=False,
        )

        # config.yaml should override defaults.yaml for model
        assert config.model == "operator-model"
        # server_url should come from defaults.yaml (not overridden)
        assert config.server_url == "http://defaults.example.com"
        # database_url should come from defaults.yaml (not overridden)
        assert config.database_url == "sqlite:///defaults.db"

    def test_env_vars_override_yaml(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test that environment variables override YAML config."""
        config_file = tmp_path / "config.yaml"
        config_file.write_text(yaml.dump({"model": "yaml-model"}))
        prompts_file = tmp_path / "prompts.yaml"
        prompts_file.write_text(yaml.dump({"system_prompt": "test"}))

        monkeypatch.setenv("LLM_MODEL", "env-model")

        config = load_config(
            config_file_path=str(config_file),
            prompts_file_path=str(prompts_file),
            load_dotenv_file=False,
        )

        assert config.model == "env-model"

    def test_operator_default_profile_tools_policy_extends_defaults(
        self, tmp_path: Path
    ) -> None:
        """Operator tools_policy rules should extend, not erase, shipped defaults."""
        defaults_file = tmp_path / "defaults.yaml"
        defaults_file.write_text(
            yaml.dump({
                "default_profile_settings": {
                    "tools_policy": {
                        "default_decision": "deny",
                        "rules": [
                            {
                                "match": {"names": ["spawn_worker"]},
                                "decision": "allow",
                                "priority": 10,
                            }
                        ],
                    }
                }
            })
        )
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            yaml.dump({
                "default_profile_settings": {
                    "tools_policy": {
                        "rules": [
                            {
                                "match": {"mcp_server_ids": ["code-execution"]},
                                "decision": "allow",
                                "priority": 10,
                            }
                        ]
                    }
                }
            })
        )
        prompts_file = tmp_path / "nonexistent_prompts.yaml"

        config = load_config(
            defaults_file_path=str(defaults_file),
            config_file_path=str(config_file),
            prompts_file_path=str(prompts_file),
            load_dotenv_file=False,
        )

        profile = config.service_profiles[0]
        assert profile.tools_policy is not None
        assert profile.operator_tools_policy is not None
        engine = PolicyEngine.from_layers(
            defaults=profile.tools_policy,
            operator=profile.operator_tools_policy,
        )

        spawn_worker = ToolDescriptor(
            name="spawn_worker",
            definition={
                "type": "function",
                "function": {
                    "name": "spawn_worker",
                    "description": "Test tool",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            tags=frozenset(),
            origin="local",
        )
        code_execution_tool = ToolDescriptor(
            name="exec_python",
            definition={
                "type": "function",
                "function": {
                    "name": "exec_python",
                    "description": "Test tool",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            tags=frozenset(),
            origin="mcp",
            mcp_server_id="code-execution",
        )

        assert (
            engine.evaluate_for_advertisement(
                spawn_worker,
                can_confirm=True,
            ).decision
            is ToolPolicyDecision.ALLOW
        )
        assert engine.evaluate(code_execution_tool).decision is ToolPolicyDecision.ALLOW

    def test_operator_global_tools_policy_rules_add_to_shipped_ones(
        self, tmp_path: Path
    ) -> None:
        """A deployment's global deny must not delete the shipped global grants."""
        shipped_rule = {
            "match": {"names": ["read_text_attachment"]},
            "decision": "allow",
            "priority": 50,
        }
        operator_rule = {
            "match": {"names": ["redundant_overview"]},
            "decision": "deny",
            "priority": 60,
        }
        defaults_file = tmp_path / "defaults.yaml"
        defaults_file.write_text(
            yaml.dump({"global_tools_policy": {"rules": [shipped_rule]}})
        )
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            yaml.dump({"global_tools_policy": {"rules": [operator_rule]}})
        )

        config = load_config(
            defaults_file_path=str(defaults_file),
            config_file_path=str(config_file),
            prompts_file_path=str(tmp_path / "nonexistent_prompts.yaml"),
            load_dotenv_file=False,
        )

        assert config.global_tools_policy is not None
        assert [rule.match.names for rule in config.global_tools_policy.rules] == [
            ["read_text_attachment"],
            ["redundant_overview"],
        ]

    def test_operator_profile_override_tools_policy_rules_add_to_shipped_ones(
        self, tmp_path: Path
    ) -> None:
        """Granting a confined profile one tool must not delete its shipped rules."""
        shipped_rules = [
            {
                "match": {"tags_any": ["destructive"]},
                "decision": "deny",
                "priority": 90,
            },
            {
                "match": {"names": ["read_error_logs"]},
                "decision": "allow",
                "priority": 10,
            },
        ]
        operator_rule = {
            "match": {"names": ["tuit_create_task"]},
            "decision": "review",
            "priority": 20,
        }
        defaults_file = tmp_path / "defaults.yaml"
        defaults_file.write_text(
            yaml.dump({
                "service_profiles": [
                    {
                        "id": "engineer",
                        "tools_policy": {
                            "default_decision": "deny",
                            "rules": shipped_rules,
                        },
                    }
                ]
            })
        )
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            yaml.dump({
                "service_profiles": [
                    {
                        "id": "engineer",
                        # A full restatement of the shipped rules, as overrides
                        # were written before rules were additive, plus one new.
                        "tools_policy": {"rules": [*shipped_rules, operator_rule]},
                    }
                ]
            })
        )

        config = load_config(
            defaults_file_path=str(defaults_file),
            config_file_path=str(config_file),
            prompts_file_path=str(tmp_path / "nonexistent_prompts.yaml"),
            load_dotenv_file=False,
        )

        (engineer,) = [p for p in config.service_profiles if p.id == "engineer"]
        assert engineer.tools_policy is not None
        assert engineer.tools_policy.default_decision is ToolPolicyDecision.DENY
        assert [
            (rule.match.names, rule.match.tags_any, rule.decision)
            for rule in engineer.tools_policy.rules
        ] == [
            (None, ["destructive"], ToolPolicyDecision.DENY),
            (["read_error_logs"], None, ToolPolicyDecision.ALLOW),
            (["tuit_create_task"], None, ToolPolicyDecision.REVIEW),
        ]
        assert engineer.operator_tools_policy is None

    def test_operator_default_profile_tools_policy_overrides_defaults(
        self, tmp_path: Path
    ) -> None:
        """Operator tools_policy rules should still override shipped defaults."""
        defaults_file = tmp_path / "defaults.yaml"
        defaults_file.write_text(
            yaml.dump({
                "default_profile_settings": {
                    "tools_policy": {
                        "default_decision": "deny",
                        "rules": [
                            {
                                "match": {"names": ["spawn_worker"]},
                                "decision": "allow",
                                "priority": 10,
                            }
                        ],
                    }
                }
            })
        )
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            yaml.dump({
                "default_profile_settings": {
                    "tools_policy": {
                        "rules": [
                            {
                                "match": {"names": ["spawn_worker"]},
                                "decision": "deny",
                                "priority": 10,
                            }
                        ]
                    }
                }
            })
        )
        prompts_file = tmp_path / "nonexistent_prompts.yaml"

        config = load_config(
            defaults_file_path=str(defaults_file),
            config_file_path=str(config_file),
            prompts_file_path=str(prompts_file),
            load_dotenv_file=False,
        )

        profile = config.service_profiles[0]
        assert profile.tools_policy is not None
        assert profile.operator_tools_policy is not None
        engine = PolicyEngine.from_layers(
            defaults=profile.tools_policy,
            operator=profile.operator_tools_policy,
        )
        spawn_worker = ToolDescriptor(
            name="spawn_worker",
            definition={
                "type": "function",
                "function": {
                    "name": "spawn_worker",
                    "description": "Test tool",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            tags=frozenset(),
            origin="local",
        )

        assert engine.evaluate(spawn_worker).decision is ToolPolicyDecision.DENY

    def test_explicit_profile_tools_policy_replaces_operator_layer(
        self, tmp_path: Path
    ) -> None:
        """A profile's own tools_policy replaces the operator's default-policy rules too.

        Otherwise a deployment-wide grant reaches profiles confined by their own
        deny-by-default policy, at the operator layer where nothing can deny it.
        """
        defaults_file = tmp_path / "defaults.yaml"
        defaults_file.write_text(
            yaml.dump({
                "default_profile_settings": {
                    "tools_policy": {
                        "default_decision": "deny",
                        "rules": [
                            {
                                "match": {"names": ["spawn_worker"]},
                                "decision": "allow",
                                "priority": 10,
                            }
                        ],
                    }
                }
            })
        )
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            yaml.dump({
                "default_profile_settings": {
                    "tools_policy": {
                        "rules": [
                            {
                                "match": {"mcp_server_ids": ["code-execution"]},
                                "decision": "allow",
                                "priority": 10,
                            }
                        ]
                    }
                },
                "service_profiles": [
                    {
                        "id": "custom_profile",
                        "tools_policy": {
                            "default_decision": "deny",
                            "rules": [
                                {
                                    "match": {"names": ["get_note"]},
                                    "decision": "allow",
                                    "priority": 10,
                                }
                            ],
                        },
                    }
                ],
            })
        )
        prompts_file = tmp_path / "nonexistent_prompts.yaml"

        config = load_config(
            defaults_file_path=str(defaults_file),
            config_file_path=str(config_file),
            prompts_file_path=str(prompts_file),
            load_dotenv_file=False,
        )

        profile = config.service_profiles[0]
        assert profile.id == "custom_profile"
        assert profile.tools_policy is not None
        assert profile.operator_tools_policy is None
        engine = PolicyEngine.from_layers(defaults=profile.tools_policy)
        get_note = ToolDescriptor(
            name="get_note",
            definition={
                "type": "function",
                "function": {
                    "name": "get_note",
                    "description": "Test tool",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            tags=frozenset(),
            origin="local",
        )
        spawn_worker = ToolDescriptor(
            name="spawn_worker",
            definition={
                "type": "function",
                "function": {
                    "name": "spawn_worker",
                    "description": "Test tool",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            tags=frozenset(),
            origin="local",
        )
        code_execution_tool = ToolDescriptor(
            name="exec_python",
            definition={
                "type": "function",
                "function": {
                    "name": "exec_python",
                    "description": "Test tool",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            tags=frozenset(),
            origin="mcp",
            mcp_server_id="code-execution",
        )

        assert engine.evaluate(get_note).decision is ToolPolicyDecision.ALLOW
        assert engine.evaluate(spawn_worker).decision is ToolPolicyDecision.DENY
        assert engine.evaluate(code_execution_tool).decision is ToolPolicyDecision.DENY

    def test_service_profiles_resolved(self, tmp_path: Path) -> None:
        """Test that service profiles are properly resolved."""
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            yaml.dump({
                "service_profiles": [
                    {
                        "id": "test_profile",
                        "description": "A test profile",
                        "processing_config": {"max_iterations": 25},
                    },
                    {
                        "id": "k8s_agent",
                        "description": "Remote Kubernetes agent",
                        "remote_a2a": {
                            "agent_url": "http://k8s-agent:9000/a2a",
                            "auth": {
                                "type": "bearer",
                                "token_env": "K8S_AGENT_TOKEN",
                            },
                            "timeout_seconds": 60.0,
                            "skills_description": "Kubernetes operations",
                        },
                    },
                ]
            })
        )
        prompts_file = tmp_path / "prompts.yaml"
        prompts_file.write_text(yaml.dump({"system_prompt": "test"}))

        config = load_config(
            config_file_path=str(config_file),
            prompts_file_path=str(prompts_file),
            load_dotenv_file=False,
        )

        profile_ids = {p.id for p in config.service_profiles}
        # test_profile from config.yaml is added alongside defaults
        assert "test_profile" in profile_ids
        # Default profiles from defaults.yaml are preserved
        assert "default_assistant" in profile_ids
        test_profile = next(
            p for p in config.service_profiles if p.id == "test_profile"
        )
        assert test_profile.processing_config.max_iterations == 25
        # remote_a2a config survives the full load_config pipeline
        k8s_profile = next(p for p in config.service_profiles if p.id == "k8s_agent")
        assert k8s_profile.remote_a2a is not None
        assert k8s_profile.remote_a2a.agent_url == "http://k8s-agent:9000/a2a"
        assert k8s_profile.remote_a2a.auth.type == "bearer"
        assert k8s_profile.remote_a2a.auth.token_env == "K8S_AGENT_TOKEN"
        assert k8s_profile.remote_a2a.timeout_seconds == 60.0
        # The remote agent chooses its own model, so nothing model-related is
        # inherited from default_profile_settings into a remote profile.
        assert k8s_profile.processing_config.model_tier is None
        assert k8s_profile.allowed_model_tiers is None

    def test_profile_inherits_timezone_from_defaults(self, tmp_path: Path) -> None:
        """Regression: profile without explicit timezone inherits from defaults.

        Previously, model_dump() serialized the Pydantic default timezone="UTC"
        into the profile dict, causing resolve_service_profile() to think it was
        explicitly set and overwrite the correct value from default_profile_settings.
        """
        defaults_file = tmp_path / "defaults.yaml"
        defaults_file.write_text(
            yaml.dump({
                "default_profile_settings": {
                    "processing_config": {
                        "timezone": "Australia/Sydney",
                    }
                },
                "service_profiles": [
                    {"id": "my_profile", "description": "No explicit timezone"}
                ],
            })
        )
        config_file = tmp_path / "nonexistent_config.yaml"
        prompts_file = tmp_path / "prompts.yaml"
        prompts_file.write_text(yaml.dump({"system_prompt": "test"}))

        config = load_config(
            defaults_file_path=str(defaults_file),
            config_file_path=str(config_file),
            prompts_file_path=str(prompts_file),
            load_dotenv_file=False,
        )

        assert len(config.service_profiles) == 1
        assert (
            config.service_profiles[0].processing_config.timezone == "Australia/Sydney"
        )

    def test_profile_with_partial_processing_config_inherits_timezone(
        self, tmp_path: Path
    ) -> None:
        """Profile with processing_config but no timezone inherits from defaults."""
        defaults_file = tmp_path / "defaults.yaml"
        defaults_file.write_text(
            yaml.dump({
                "default_profile_settings": {
                    "processing_config": {
                        "timezone": "Australia/Sydney",
                        "max_iterations": 5,
                    }
                },
                "service_profiles": [
                    {
                        "id": "my_profile",
                        "processing_config": {"llm_model": "gpt-4"},
                    }
                ],
            })
        )
        config_file = tmp_path / "nonexistent_config.yaml"
        prompts_file = tmp_path / "prompts.yaml"
        prompts_file.write_text(yaml.dump({"system_prompt": "test"}))

        config = load_config(
            defaults_file_path=str(defaults_file),
            config_file_path=str(config_file),
            prompts_file_path=str(prompts_file),
            load_dotenv_file=False,
        )

        profile = config.service_profiles[0]
        assert profile.processing_config.timezone == "Australia/Sydney"
        assert profile.processing_config.llm_model == "gpt-4"

    def test_profile_with_explicit_timezone_overrides_default(
        self, tmp_path: Path
    ) -> None:
        """Profile that explicitly sets timezone uses its own value."""
        defaults_file = tmp_path / "defaults.yaml"
        defaults_file.write_text(
            yaml.dump({
                "default_profile_settings": {
                    "processing_config": {
                        "timezone": "Australia/Sydney",
                    }
                },
                "service_profiles": [
                    {
                        "id": "custom_tz_profile",
                        "processing_config": {"timezone": "America/New_York"},
                    }
                ],
            })
        )
        config_file = tmp_path / "nonexistent_config.yaml"
        prompts_file = tmp_path / "prompts.yaml"
        prompts_file.write_text(yaml.dump({"system_prompt": "test"}))

        config = load_config(
            defaults_file_path=str(defaults_file),
            config_file_path=str(config_file),
            prompts_file_path=str(prompts_file),
            load_dotenv_file=False,
        )

        assert (
            config.service_profiles[0].processing_config.timezone == "America/New_York"
        )

    def test_config_yaml_adds_profiles_to_defaults(self, tmp_path: Path) -> None:
        """config.yaml profiles are additive — defaults are preserved."""
        defaults_file = tmp_path / "defaults.yaml"
        defaults_file.write_text(
            yaml.dump({
                "service_profiles": [
                    {"id": "default_a", "description": "Default A"},
                    {"id": "default_b", "description": "Default B"},
                ],
            })
        )
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            yaml.dump({
                "service_profiles": [
                    {"id": "custom_c", "description": "Custom C"},
                ],
            })
        )
        prompts_file = tmp_path / "prompts.yaml"
        prompts_file.write_text(yaml.dump({"system_prompt": "test"}))

        config = load_config(
            defaults_file_path=str(defaults_file),
            config_file_path=str(config_file),
            prompts_file_path=str(prompts_file),
            load_dotenv_file=False,
        )

        profile_ids = {p.id for p in config.service_profiles}
        assert profile_ids == {"default_a", "default_b", "custom_c"}

    def test_config_yaml_overrides_default_profile_by_id(self, tmp_path: Path) -> None:
        """config.yaml profile with same ID as default overrides it."""
        defaults_file = tmp_path / "defaults.yaml"
        defaults_file.write_text(
            yaml.dump({
                "service_profiles": [
                    {"id": "shared", "description": "Original"},
                    {"id": "other", "description": "Other"},
                ],
            })
        )
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            yaml.dump({
                "service_profiles": [
                    {
                        "id": "shared",
                        "description": "Overridden",
                        "processing_config": {"max_iterations": 42},
                    },
                ],
            })
        )
        prompts_file = tmp_path / "prompts.yaml"
        prompts_file.write_text(yaml.dump({"system_prompt": "test"}))

        config = load_config(
            defaults_file_path=str(defaults_file),
            config_file_path=str(config_file),
            prompts_file_path=str(prompts_file),
            load_dotenv_file=False,
        )

        profile_ids = {p.id for p in config.service_profiles}
        assert profile_ids == {"shared", "other"}
        shared = next(p for p in config.service_profiles if p.id == "shared")
        assert shared.description == "Overridden"
        assert shared.processing_config.max_iterations == 42

    def test_partial_profile_override_preserves_default_attributes(
        self, tmp_path: Path
    ) -> None:
        """Overriding an existing profile preserves attributes from defaults.yaml."""
        defaults_file = tmp_path / "defaults.yaml"
        defaults_file.write_text(
            yaml.dump({
                "service_profiles": [
                    {
                        "id": "reminder",
                        "description": "Reminder profile",
                        "processing_config": {
                            "prompts": {"system_prompt": "You are a reminder bot."},
                        },
                        "tools_policy": {
                            "default_decision": "deny",
                            "rules": [
                                {
                                    "match": {
                                        "names": ["get_note", "list_notes"],
                                    },
                                    "decision": "allow",
                                    "priority": 10,
                                },
                            ],
                        },
                    },
                ],
            })
        )
        config_file = tmp_path / "config.yaml"
        # Operator only wants to change the timezone — everything else
        # from defaults.yaml should be preserved.
        config_file.write_text(
            yaml.dump({
                "service_profiles": [
                    {
                        "id": "reminder",
                        "processing_config": {"timezone": "US/Eastern"},
                    },
                ],
            })
        )
        prompts_file = tmp_path / "prompts.yaml"
        prompts_file.write_text(yaml.dump({"system_prompt": "test"}))

        config = load_config(
            defaults_file_path=str(defaults_file),
            config_file_path=str(config_file),
            prompts_file_path=str(prompts_file),
            load_dotenv_file=False,
        )

        reminder = next(p for p in config.service_profiles if p.id == "reminder")
        # Operator override applied
        assert reminder.processing_config.timezone == "US/Eastern"
        # Defaults preserved
        assert reminder.description == "Reminder profile"
        assert (
            reminder.processing_config.prompts["system_prompt"]
            == "You are a reminder bot."
        )
        assert reminder.tools_policy is not None
        assert reminder.tools_policy.rules[0].match.names == ["get_note", "list_notes"]

    def test_empty_service_profiles_in_config_yaml_wipes_defaults(
        self, tmp_path: Path
    ) -> None:
        """Explicitly empty service_profiles in config.yaml removes all defaults."""
        defaults_file = tmp_path / "defaults.yaml"
        defaults_file.write_text(
            yaml.dump({
                "service_profiles": [
                    {"id": "default_a", "description": "Default A"},
                ],
            })
        )
        config_file = tmp_path / "config.yaml"
        config_file.write_text(yaml.dump({"service_profiles": []}))
        prompts_file = tmp_path / "prompts.yaml"
        prompts_file.write_text(yaml.dump({"system_prompt": "test"}))

        config = load_config(
            defaults_file_path=str(defaults_file),
            config_file_path=str(config_file),
            prompts_file_path=str(prompts_file),
            load_dotenv_file=False,
        )

        # Empty list triggers resolve_all_service_profiles to create a
        # single fallback profile, but the defaults are NOT preserved.
        assert "default_a" not in {p.id for p in config.service_profiles}

    def test_invalid_config_raises_validation_error(self, tmp_path: Path) -> None:
        """Test that invalid config raises ValidationError."""
        config_file = tmp_path / "config.yaml"
        # Use an invalid key that Pydantic will reject
        config_file.write_text(yaml.dump({"invalid_key_that_does_not_exist": "value"}))
        prompts_file = tmp_path / "prompts.yaml"
        prompts_file.write_text(yaml.dump({"system_prompt": "test"}))

        with pytest.raises(ValidationError):
            load_config(
                config_file_path=str(config_file),
                prompts_file_path=str(prompts_file),
                load_dotenv_file=False,
            )

    def test_mcp_servers_deep_merged_across_yaml_files(self, tmp_path: Path) -> None:
        """Regression: config.yaml adding MCP servers doesn't lose defaults.yaml servers."""
        defaults_file = tmp_path / "defaults.yaml"
        defaults_file.write_text(
            yaml.dump({
                "mcp_config": {
                    "mcpServers": {
                        "time": {"command": "uvx", "args": ["mcp-server-time"]},
                        "brave": {"command": "deno", "args": ["run"]},
                    }
                }
            })
        )
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            yaml.dump({
                "mcp_config": {
                    "mcpServers": {
                        "custom": {"command": "my-server"},
                    }
                }
            })
        )
        prompts_file = tmp_path / "prompts.yaml"
        prompts_file.write_text(yaml.dump({"system_prompt": "test"}))

        config = load_config(
            defaults_file_path=str(defaults_file),
            config_file_path=str(config_file),
            prompts_file_path=str(prompts_file),
            load_dotenv_file=False,
        )

        servers = config.mcp_config.mcpServers
        assert "time" in servers
        assert "brave" in servers
        assert "custom" in servers


class TestEnvVarMappingsComplete:
    """Tests to ensure environment variable mappings are complete and correct."""

    def test_all_mappings_have_valid_paths(self) -> None:
        """Test that all env var mappings point to valid config paths.

        A ``dict[str, Model]`` field (plugin instances) consumes the next part as
        its key and continues into ``Model``.
        """
        for mapping in ENV_VAR_MAPPINGS:
            model: type[BaseModel] = AppConfig
            parts = iter(mapping.config_path.split("."))
            for part in parts:
                assert part in model.model_fields, (
                    f"{mapping.env_var}: {part} is not a field in {mapping.config_path}"
                )
                annotation = model.model_fields[part].annotation
                value_type = (
                    get_args(annotation)[1] if get_origin(annotation) is dict else None
                )
                if isinstance(value_type, type) and issubclass(value_type, BaseModel):
                    if next(parts, None) is None:
                        assert mapping.value_type is JsonObject, (
                            f"{mapping.env_var}: {part} needs a key in "
                            f"{mapping.config_path}, or a JSON object value"
                        )
                        break
                    annotation = value_type
                candidates = (annotation, *get_args(annotation))
                nested = next(
                    (
                        candidate
                        for candidate in candidates
                        if isinstance(candidate, type)
                        and issubclass(candidate, BaseModel)
                    ),
                    None,
                )
                if nested is None:
                    assert next(parts, None) is None, (
                        f"{mapping.env_var}: {part} is not a nested config model"
                    )
                    break
                model = nested

    def test_all_secrets_are_mapped(self) -> None:
        """Test that known secret env vars have mappings."""
        secret_env_vars = [
            "TELEGRAM_BOT_TOKEN",
            "OPENROUTER_API_KEY",
            "GEMINI_API_KEY",
            "VAPID_PRIVATE_KEY",
        ]
        mapped_env_vars = {m.env_var for m in ENV_VAR_MAPPINGS}
        for secret in secret_env_vars:
            assert secret in mapped_env_vars, f"Secret {secret} not mapped"


def test_every_processing_config_field_is_accounted_for() -> None:
    """A ProcessingConfig field in neither set is silently dropped from profiles.

    `resolve_service_profile` copies profile overrides across by an explicit key
    list. A field missing from it parses and validates on the profile, then never
    reaches the resolved config — so the profile runs with the inherited value
    while the YAML says otherwise. For a field that gates behaviour, that fails
    open silently, which is exactly what this project's no-silent-failures rule
    exists to prevent.
    """
    unaccounted = (
        set(ProcessingConfig.model_fields)
        - set(PROFILE_OVERRIDABLE_PROCESSING_KEYS)
        - PROFILE_SPECIALLY_HANDLED_PROCESSING_KEYS
    )

    assert not unaccounted, (
        f"ProcessingConfig field(s) {sorted(unaccounted)} are neither profile-"
        "overridable nor specially handled, so setting them on a profile in "
        "defaults.yaml or config.yaml would be silently ignored. Add them to "
        "PROFILE_OVERRIDABLE_PROCESSING_KEYS, or to "
        "PROFILE_SPECIALLY_HANDLED_PROCESSING_KEYS if a dedicated code path "
        "already applies them."
    )


def test_shipped_telephone_profile_keeps_its_greeting() -> None:
    """A profile-level greeting must survive resolution.

    `telephone_external` is the one shipped profile that sets
    `greeting_wav_path`, and it reached `None` for as long as the field was
    missing from the overridable key list — external callers got no greeting,
    with nothing anywhere reporting that the configured path had been dropped.
    This is the concrete case the completeness test above generalises.
    """
    config = load_config(
        config_file_path="nonexistent-so-only-defaults.yaml",
        load_dotenv_file=False,
    )

    profile = next(p for p in config.service_profiles if p.id == "telephone_external")

    assert profile.processing_config is not None
    assert profile.processing_config.greeting_wav_path == (
        "resources/greeting_external.wav"
    )


def test_shipped_browser_models_use_hydrogen_medium_for_fallback_and_visual() -> None:
    """Browser tier fallback and all visual profiles run Hydrogen at medium thinking."""
    config = load_config(
        config_file_path="nonexistent-so-only-defaults.yaml",
        load_dotenv_file=False,
    )

    browser_chain = config.model_tiers["browser"].chain
    assert len(browser_chain) == 2
    assert browser_chain[0].provider == "openai"
    assert browser_chain[0].model == "gpt-6.2-sol"
    assert browser_chain[0].llm_parameters == {"reasoning_effort": "medium"}
    assert browser_chain[1].provider == "google"
    assert browser_chain[1].model == "gemini-helium"
    assert browser_chain[1].llm_parameters == {
        "thinking_config": {"thinking_level": "medium"}
    }

    # Global llm_parameters and the general-purpose Helium/Hydrogen presets stay at default thinking.
    assert "gemini-helium" not in config.llm_parameters
    assert "gemini-4-hydrogen" not in config.llm_parameters
    assert config.model_tiers["gemini_helium"].chain[0].llm_parameters is None
    assert config.model_tiers["gemini_4_hydrogen"].chain[0].llm_parameters is None

    for profile_id in (
        "browser_visual_profile",
        "credential_browser_visual_profile",
        "authenticated_browser_visual_profile",
    ):
        profile = next(p for p in config.service_profiles if p.id == profile_id)
        proc = profile.processing_config
        assert proc.provider == "google"
        assert proc.llm_model == "gemini-helium"
        assert proc.enable_computer_use is True
        assert proc.llm_parameters == {"thinking_config": {"thinking_level": "medium"}}


def test_inline_processing_config_llm_parameters_validation_and_override(
    tmp_path: Path,
) -> None:
    """Inline llm_parameters rejects tier/retry combos and drops when operator swaps model."""
    with pytest.raises(ValueError, match="cannot be combined with model_tier"):
        ProcessingConfig(
            model_tier="browser",
            llm_parameters={"thinking_config": {"thinking_level": "medium"}},
        )

    with pytest.raises(ValueError, match="cannot be combined with retry_config"):
        ProcessingConfig(
            retry_config=RetryConfig(
                primary=RetryModelConfig(provider="google", model="gemini-4-hydrogen")
            ),
            llm_parameters={"thinking_config": {"thinking_level": "medium"}},
        )

    override_file = tmp_path / "config.yaml"
    override_file.write_text(
        "service_profiles:\n"
        "  - id: browser_visual_profile\n"
        "    processing_config:\n"
        "      llm_model: gemini-3.8-flash\n",
        encoding="utf-8",
    )
    config = load_config(config_file_path=str(override_file), load_dotenv_file=False)
    visual = next(
        p for p in config.service_profiles if p.id == "browser_visual_profile"
    )
    assert visual.processing_config.llm_model == "gemini-3.8-flash"
    assert visual.processing_config.llm_parameters is None


def test_assistant_overlays_inline_profile_llm_parameters() -> None:
    """Assistant._build_profile_llm_client_config overlays inline llm_parameters per profile."""
    config = load_config(
        config_file_path="nonexistent-so-only-defaults.yaml",
        load_dotenv_file=False,
    )
    visual = next(
        p for p in config.service_profiles if p.id == "browser_visual_profile"
    )
    assistant = Assistant(config=config)
    client_config = assistant._build_profile_llm_client_config(
        visual, "gemini-helium", model_tier=None
    )
    assert client_config["provider"] == "google"
    assert client_config["model"] == "gemini-helium"
    assert client_config["enable_computer_use"] is True
    assert client_config["model_parameters"]["gemini-helium"] == {
        "thinking_config": {"thinking_level": "medium"}
    }
    # Global map must remain untouched.
    assert "gemini-helium" not in config.llm_parameters


def test_every_service_profile_field_is_accounted_for() -> None:
    """A top-level ServiceProfile field also needs explicit copying.

    `resolve_service_profile` handles top-level keys one `if` at a time, the same
    trap as the processing_config key list: a field nothing copies is accepted by
    validation and then dropped. `excluded_global_tools` withholds tools that
    `global_tools_policy` grants to every profile, so dropping that one would
    silently restore access a profile deliberately gave up.
    """
    handled = {
        # Copied or merged by name in resolve_service_profile.
        "processing_config",
        "tools_config",
        "tools_policy",
        "taint_policy",
        "chat_id_to_name_map",
        "slash_commands",
        "visibility_grants",
        "excluded_global_tools",
        "remote_a2a",
        "plugins",
        "allowed_model_tiers",
        "auto_model_tiers",
        "delegation_model_tiers",
        "auto_routing_guidance",
        # Set from the profile definition directly rather than merged.
        "id",
        "enabled",
        "description",
        "user_selectable",
        # Injected by the operator-policy layer, never from a profile block.
        "operator_tools_policy",
    }

    unaccounted = set(ServiceProfile.model_fields) - handled

    assert not unaccounted, (
        f"ServiceProfile field(s) {sorted(unaccounted)} are not copied by "
        "resolve_service_profile, so setting them on a profile would be "
        "silently ignored. Add explicit handling and list them here."
    )


def test_disabling_shipped_profile_omits_it_from_resolved_config(
    tmp_path: Path,
) -> None:
    """Setting enabled: false on an operator override retires a shipped profile."""
    config = _loaded_with_operator_config(
        tmp_path,
        """
service_profiles:
  - id: "coder"
    enabled: false
""",
    )

    profile_ids = {p.id for p in config.service_profiles}
    assert "coder" not in profile_ids
    assert "default_assistant" in profile_ids
    assert "engineer" in profile_ids
    slash_commands = {cmd for p in config.service_profiles for cmd in p.slash_commands}
    assert "/coder" not in slash_commands


def test_disabling_custom_profile_omits_it_from_resolved_config(
    tmp_path: Path,
) -> None:
    """A newly declared profile with enabled: false is omitted too."""
    config = _loaded_with_operator_config(
        tmp_path,
        """
service_profiles:
  - id: "disabled_custom"
    enabled: false
    description: "Not active"
""",
    )

    profile_ids = {p.id for p in config.service_profiles}
    assert "disabled_custom" not in profile_ids
    assert "default_assistant" in profile_ids


def test_disabling_default_profile_raises(tmp_path: Path) -> None:
    """Disabling default_service_profile_id is a startup configuration error."""
    with pytest.raises(ValueError, match="Cannot disable the default service profile"):
        _loaded_with_operator_config(
            tmp_path,
            """
service_profiles:
  - id: "default_assistant"
    enabled: false
""",
        )


def _loaded_with_operator_config(tmp_path: Path, operator_yaml: str) -> AppConfig:
    config_file = tmp_path / "config.yaml"
    config_file.write_text(operator_yaml)
    return load_config(config_file_path=str(config_file), load_dotenv_file=False)


def _resolved_default_assistant(tmp_path: Path, operator_yaml: str) -> ProcessingConfig:
    """The resolved `default_assistant`, as startup would accept it.

    The tier validation is part of the assertion: a merge that resolves the
    selection correctly and leaves the shipped tier-eligibility list behind
    passes every field check below and then refuses to boot.
    """
    config = _loaded_with_operator_config(tmp_path, operator_yaml)
    profile = next(p for p in config.service_profiles if p.id == "default_assistant")
    assert profile.processing_config is not None
    validate_profile_model_tier(profile, config.model_tiers)
    return profile.processing_config


def test_operator_model_override_drops_the_shipped_retry_chain(
    tmp_path: Path,
) -> None:
    """An operator naming a model without a chain means "run this model".

    `assistant.py` prefers `retry_config` over `provider`/`llm_model`, so a chain
    left behind by the shipped profile silently wins and the operator's choice
    never reaches the API. `resolve_service_profile` already applies this rule to
    a chain inherited from `default_profile_settings`, but it can only ask whether
    the key is present — and once a shipped profile carries its own chain, it
    always is.
    """
    processing_config = _resolved_default_assistant(
        tmp_path,
        "service_profiles:\n"
        '  - id: "default_assistant"\n'
        "    processing_config:\n"
        '      provider: "anthropic"\n'
        '      llm_model: "claude-sonnet-5"\n',
    )

    assert processing_config.provider == "anthropic"
    assert processing_config.llm_model == "claude-sonnet-5"
    assert processing_config.retry_config is None


def test_operator_supplied_retry_chain_is_kept(tmp_path: Path) -> None:
    """An operator who wants a fallback alongside their model gets one."""
    processing_config = _resolved_default_assistant(
        tmp_path,
        "service_profiles:\n"
        '  - id: "default_assistant"\n'
        "    processing_config:\n"
        '      provider: "anthropic"\n'
        '      llm_model: "claude-sonnet-5"\n'
        "      retry_config:\n"
        '        primary: {provider: "anthropic", model: "claude-sonnet-5"}\n'
        '        fallback: {provider: "google", model: "gemini-3.8-flash"}\n',
    )

    assert processing_config.retry_config is not None
    assert processing_config.retry_config.primary.provider == "anthropic"


def test_unrelated_operator_override_keeps_the_shipped_model_selection(
    tmp_path: Path,
) -> None:
    """Only a model selection displaces the shipped one; other overrides must not."""
    processing_config = _resolved_default_assistant(
        tmp_path,
        "service_profiles:\n"
        '  - id: "default_assistant"\n'
        "    processing_config:\n"
        "      max_iterations: 7\n",
    )

    assert processing_config.max_iterations == 7
    assert processing_config.model_tier == "standard"


def test_explicit_null_retry_config_with_a_model_drops_the_shipped_chain(
    tmp_path: Path,
) -> None:
    """`retry_config: null` is asking for no chain, not declaring one.

    The presence check that protects an operator-supplied chain treated a null
    value as a declaration, so the shipped chain survived and `assistant.py`
    preferred it over the model the operator selected — the same silent override
    the presence check exists to prevent.
    """
    processing_config = _resolved_default_assistant(
        tmp_path,
        "service_profiles:\n"
        '  - id: "default_assistant"\n'
        "    processing_config:\n"
        '      provider: "anthropic"\n'
        '      llm_model: "claude-sonnet-5"\n'
        "      retry_config: null\n",
    )

    assert processing_config.provider == "anthropic"
    assert processing_config.llm_model == "claude-sonnet-5"
    assert processing_config.retry_config is None


def test_explicit_null_retry_config_alone_still_inherits(tmp_path: Path) -> None:
    """`retry_config: null` with no model reads as "no chain of my own".

    The merged definition can only carry presence, and an absent key means
    inherit — so this says nothing about which model the profile runs on and
    leaves the shipped selection in place. Turning a shipped chain off while
    keeping the shipped model has no expression today; naming the model
    alongside the null does it.
    """
    processing_config = _resolved_default_assistant(
        tmp_path,
        "service_profiles:\n"
        '  - id: "default_assistant"\n'
        "    processing_config:\n"
        "      retry_config: null\n",
    )

    assert processing_config.model_tier == "standard"


def test_operator_model_override_drops_the_shipped_model_tier(
    tmp_path: Path,
) -> None:
    """A shipped tier would otherwise win over the model the operator named.

    `assistant.py` builds the client from the tier when one is set, and the
    merged definition carrying both is a startup error besides — so provenance
    has to resolve this where the two layers are still separate.
    """
    processing_config = _resolved_default_assistant(
        tmp_path,
        "service_profiles:\n"
        '  - id: "default_assistant"\n'
        "    processing_config:\n"
        '      provider: "anthropic"\n'
        '      llm_model: "claude-sonnet-5"\n',
    )

    assert processing_config.model_tier is None
    assert processing_config.llm_model == "claude-sonnet-5"


def test_operator_retry_chain_drops_the_shipped_model_tier(tmp_path: Path) -> None:
    processing_config = _resolved_default_assistant(
        tmp_path,
        "service_profiles:\n"
        '  - id: "default_assistant"\n'
        "    processing_config:\n"
        "      retry_config:\n"
        '        primary: {provider: "anthropic", model: "claude-sonnet-5"}\n',
    )

    assert processing_config.model_tier is None
    assert processing_config.retry_config is not None
    assert processing_config.retry_config.primary.model == "claude-sonnet-5"


def test_operator_model_tier_drops_a_shipped_inline_model(tmp_path: Path) -> None:
    """The reverse direction: the operator's tier wins over the shipped model.

    `media_analyst` ships `google`/`gemini-3.8-flash` inline. Left in place, the
    merged definition would name both kinds of selection, which is refused.
    """
    config = _loaded_with_operator_config(
        tmp_path,
        "service_profiles:\n"
        '  - id: "media_analyst"\n'
        "    processing_config:\n"
        '      model_tier: "deep"\n',
    )

    profile = next(p for p in config.service_profiles if p.id == "media_analyst")
    processing_config = profile.processing_config
    assert processing_config.model_tier == "deep"
    assert processing_config.llm_model is None
    assert processing_config.provider is None
    assert processing_config.retry_config is None
    assert validate_profile_model_tier(profile, config.model_tiers) is not None


def test_operator_retry_chain_drops_the_shipped_tier_eligibility(
    tmp_path: Path,
) -> None:
    """A superseded shipped tier takes the shipped eligibility list with it.

    `default_assistant` ships both `model_tier` and `allowed_model_tiers`. The
    list survived the merge by ID and read as the operator's own, so the merged
    profile named eligible tiers with no tier to qualify, and
    `validate_profile_model_tier` refused to boot.
    """
    config = _loaded_with_operator_config(
        tmp_path,
        "service_profiles:\n"
        '  - id: "default_assistant"\n'
        "    processing_config:\n"
        "      retry_config:\n"
        '        primary: {provider: "anthropic", model: "claude-sonnet-5"}\n',
    )

    profile = next(p for p in config.service_profiles if p.id == "default_assistant")
    assert profile.processing_config.model_tier is None
    assert profile.allowed_model_tiers is None
    assert validate_profile_model_tier(profile, config.model_tiers) is None


def test_operator_model_override_drops_the_shipped_tier_eligibility(
    tmp_path: Path,
) -> None:
    """The same for an inline model, on the other profile that ships a list."""
    config = _loaded_with_operator_config(
        tmp_path,
        "service_profiles:\n"
        '  - id: "complex_tasks"\n'
        "    processing_config:\n"
        '      provider: "anthropic"\n'
        '      llm_model: "claude-opus-5"\n',
    )

    profile = next(p for p in config.service_profiles if p.id == "complex_tasks")
    assert profile.processing_config.model_tier is None
    assert profile.processing_config.llm_model == "claude-opus-5"
    assert profile.allowed_model_tiers is None
    assert validate_profile_model_tier(profile, config.model_tiers) is None


def test_operator_model_tier_keeps_the_shipped_tier_eligibility(
    tmp_path: Path,
) -> None:
    """An operator's own tier supersedes nothing the list qualifies.

    The shipped list still describes which tiers the profile may be run on, and
    the tier the operator named is one of them.
    """
    config = _loaded_with_operator_config(
        tmp_path,
        "service_profiles:\n"
        '  - id: "default_assistant"\n'
        "    processing_config:\n"
        '      model_tier: "deep"\n',
    )

    profile = next(p for p in config.service_profiles if p.id == "default_assistant")
    assert profile.processing_config.model_tier == "deep"
    assert profile.allowed_model_tiers == ["standard", "deep", "frontier"]
    assert validate_profile_model_tier(profile, config.model_tiers) is not None


def test_operator_eligibility_list_beside_an_inline_model_is_still_refused(
    tmp_path: Path,
) -> None:
    """Only the shipped list goes; one the operator stated stays and fails.

    Naming eligible tiers for a profile that runs on one inline model is a
    misconfiguration, and it is the operator's to fix -- so it is refused by
    name rather than resolved away.
    """
    config = _loaded_with_operator_config(
        tmp_path,
        "service_profiles:\n"
        '  - id: "default_assistant"\n'
        "    processing_config:\n"
        '      provider: "anthropic"\n'
        '      llm_model: "claude-sonnet-5"\n'
        '    allowed_model_tiers: ["standard", "deep"]\n',
    )

    profile = next(p for p in config.service_profiles if p.id == "default_assistant")
    assert profile.allowed_model_tiers == ["standard", "deep"]

    with pytest.raises(
        ValueError, match="sets allowed_model_tiers without a model_tier"
    ):
        validate_profile_model_tier(profile, config.model_tiers)


def test_operator_retry_chain_drops_the_shipped_auto_routing(tmp_path: Path) -> None:
    """A superseded shipped tier takes the routing policy that qualified it.

    `default_assistant` ships `model_selection: auto` and the guidance the
    classifier routes by. Both survived the merge by ID and read as the
    operator's own, so the merged profile asked Auto to choose a tier for a
    profile that no longer had one, and `validate_profile_model_tier` refused to
    boot.
    """
    config = _loaded_with_operator_config(
        tmp_path,
        "service_profiles:\n"
        '  - id: "default_assistant"\n'
        "    processing_config:\n"
        "      retry_config:\n"
        '        primary: {provider: "anthropic", model: "claude-sonnet-5"}\n',
    )

    profile = next(p for p in config.service_profiles if p.id == "default_assistant")
    assert profile.processing_config.model_selection == "explicit"
    assert profile.auto_routing_guidance is None
    assert validate_profile_model_tier(profile, config.model_tiers) is None


def test_operator_model_tier_keeps_the_shipped_auto_routing(tmp_path: Path) -> None:
    """An operator's own tier supersedes nothing the routing policy qualifies.

    The profile still has a tier, so Auto still has a decision to make and the
    shipped guidance still describes where its threshold sits.
    """
    config = _loaded_with_operator_config(
        tmp_path,
        "service_profiles:\n"
        '  - id: "default_assistant"\n'
        "    processing_config:\n"
        '      model_tier: "deep"\n',
    )

    profile = next(p for p in config.service_profiles if p.id == "default_assistant")
    assert profile.processing_config.model_selection == "auto"
    assert profile.auto_model_tiers == ["standard", "deep"]
    assert profile.auto_routing_guidance is not None
    assert validate_profile_model_tier(profile, config.model_tiers) is not None


def test_operator_stated_auto_beside_an_inline_model_is_still_refused(
    tmp_path: Path,
) -> None:
    """Only the shipped policy goes; one the operator stated stays and fails.

    Asking Auto to route a profile pinned to one inline model is a
    misconfiguration, and it is the operator's to fix -- so it is refused by
    name rather than resolved away.
    """
    config = _loaded_with_operator_config(
        tmp_path,
        "service_profiles:\n"
        '  - id: "default_assistant"\n'
        "    processing_config:\n"
        '      provider: "anthropic"\n'
        '      llm_model: "claude-sonnet-5"\n'
        '      model_selection: "auto"\n',
    )

    profile = next(p for p in config.service_profiles if p.id == "default_assistant")
    assert profile.processing_config.model_selection == "auto"

    with pytest.raises(
        ValueError, match="sets model_selection 'auto' without a model_tier"
    ):
        validate_profile_model_tier(profile, config.model_tiers)


def _default_settings_and_heir(
    config: AppConfig,
) -> tuple[ProcessingConfig, ProcessingConfig]:
    """The default settings plus one profile that selects no model of its own.

    `email_intake` declares neither a tier nor an inline model, so whatever the
    defaults block ends up selecting is what it runs on.
    """
    heir = next(p for p in config.service_profiles if p.id == "email_intake")
    assert heir.processing_config is not None
    return config.default_profile_settings.processing_config, heir.processing_config


def test_operator_default_settings_chain_drops_the_shipped_tier(
    tmp_path: Path,
) -> None:
    """An operator retry chain in `default_profile_settings` still loads.

    The block reaches resolution already deep-merged, so the shipped
    `model_tier` sat alongside the operator's chain: the config named both kinds
    of selection and startup was refused outright. Provenance decides it here
    the same way it does for a service profile.
    """
    config = _loaded_with_operator_config(
        tmp_path,
        "default_profile_settings:\n"
        "  processing_config:\n"
        "    retry_config:\n"
        '      primary: {provider: "anthropic", model: "claude-sonnet-5"}\n'
        '      fallback: {provider: "google", model: "gemini-3.8-flash"}\n',
    )

    defaults, heir = _default_settings_and_heir(config)

    assert defaults.model_tier is None
    assert defaults.retry_config is not None
    assert defaults.retry_config.primary.model == "claude-sonnet-5"
    assert heir.model_tier is None
    assert heir.retry_config is not None
    assert heir.retry_config.fallback is not None
    assert heir.retry_config.fallback.model == "gemini-3.8-flash"


def test_operator_default_settings_model_drops_the_shipped_tier(
    tmp_path: Path,
) -> None:
    """The same for an inline model, which the shipped tier would win over."""
    config = _loaded_with_operator_config(
        tmp_path,
        "default_profile_settings:\n"
        "  processing_config:\n"
        '    provider: "anthropic"\n'
        '    llm_model: "claude-sonnet-5"\n',
    )

    defaults, heir = _default_settings_and_heir(config)

    assert defaults.model_tier is None
    assert defaults.llm_model == "claude-sonnet-5"
    assert heir.model_tier is None
    assert heir.provider == "anthropic"
    assert heir.llm_model == "claude-sonnet-5"


def test_operator_default_settings_tier_replaces_the_shipped_tier(
    tmp_path: Path,
) -> None:
    """A tier of the operator's own is a plain override, not a supersession."""
    config = _loaded_with_operator_config(
        tmp_path,
        'default_profile_settings:\n  processing_config:\n    model_tier: "deep"\n',
    )

    defaults, heir = _default_settings_and_heir(config)

    assert defaults.model_tier == "deep"
    assert heir.model_tier == "deep"


def test_null_retry_config_in_default_settings_keeps_the_shipped_tier(
    tmp_path: Path,
) -> None:
    """`retry_config: null` asks for no chain and says nothing about tiers."""
    config = _loaded_with_operator_config(
        tmp_path,
        "default_profile_settings:\n  processing_config:\n    retry_config: null\n",
    )

    defaults, heir = _default_settings_and_heir(config)

    assert defaults.model_tier == "standard"
    assert defaults.retry_config is None
    assert heir.model_tier == "standard"


def test_operator_default_model_drops_the_shipped_default_auto_routing(
    tmp_path: Path,
) -> None:
    """The defaults block's routing policy goes with its tier as well.

    The shipped block selects `explicit` today, so this states the rule rather
    than the current file: every profile that names no model of its own inherits
    this block, and a routing policy left behind by a tier the operator
    superseded would ask Auto to choose for all of them.
    """
    defaults_file = tmp_path / "defaults.yaml"
    defaults_file.write_text(
        yaml.dump({
            "model_tiers": {"standard": {"chain": [{"model": "tier-model"}]}},
            "default_profile_settings": {
                "processing_config": {
                    "model_tier": "standard",
                    "model_selection": "auto",
                },
                "auto_model_tiers": ["standard"],
                "auto_routing_guidance": "Prefer standard.",
            },
            "service_profiles": [
                {"id": "heir", "description": "Selects no model of its own"}
            ],
        })
    )
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        "default_profile_settings:\n"
        "  processing_config:\n"
        '    llm_model: "claude-sonnet-5"\n'
    )

    config = load_config(
        defaults_file_path=str(defaults_file),
        config_file_path=str(config_file),
        load_dotenv_file=False,
    )

    defaults = config.default_profile_settings
    assert defaults.processing_config.model_selection == "explicit"
    assert defaults.auto_model_tiers is None
    assert defaults.auto_routing_guidance is None

    heir = next(p for p in config.service_profiles if p.id == "heir")
    assert heir.processing_config.model_selection == "explicit"
    assert heir.processing_config.llm_model == "claude-sonnet-5"
    assert validate_profile_model_tier(heir, config.model_tiers) is None


def test_default_settings_declaring_both_selections_is_still_refused(
    tmp_path: Path,
) -> None:
    """Provenance resolves layers, not a single block naming both kinds."""
    with pytest.raises(
        ValueError, match="default_profile_settings declares model_tier"
    ):
        _loaded_with_operator_config(
            tmp_path,
            "default_profile_settings:\n"
            "  processing_config:\n"
            '    model_tier: "deep"\n'
            '    llm_model: "claude-sonnet-5"\n',
        )


_REMOTE_PROFILE_YAML = (
    "service_profiles:\n"
    '  - id: "k8s_agent"\n'
    '    description: "Remote Kubernetes agent"\n'
    "    remote_a2a:\n"
    '      agent_url: "http://k8s-agent:9000/a2a"\n'
)


def test_remote_profile_inherits_no_model_selection(tmp_path: Path) -> None:
    """A remote profile names no model because the remote agent chooses it.

    Inheriting the defaults block's `model_tier` made every ordinary remote
    profile fail `validate_profile_model_tier` at startup, which refuses a tier
    on a remote profile — so the whole application stopped booting.
    """
    config = _loaded_with_operator_config(tmp_path, _REMOTE_PROFILE_YAML)

    profile = next(p for p in config.service_profiles if p.id == "k8s_agent")
    assert profile.remote_a2a is not None
    assert profile.processing_config.model_tier is None
    assert profile.allowed_model_tiers is None
    assert profile.processing_config.llm_model is None
    assert profile.processing_config.retry_config is None
    assert validate_profile_model_tier(profile, config.model_tiers) is None


def test_remote_profile_declaring_a_tier_is_still_refused(tmp_path: Path) -> None:
    """Only the inherited tier goes; one the profile named stays and fails."""
    config = _loaded_with_operator_config(
        tmp_path,
        "service_profiles:\n"
        '  - id: "k8s_agent"\n'
        '    description: "Remote Kubernetes agent"\n'
        "    processing_config:\n"
        '      model_tier: "deep"\n'
        "    remote_a2a:\n"
        '      agent_url: "http://k8s-agent:9000/a2a"\n',
    )

    profile = next(p for p in config.service_profiles if p.id == "k8s_agent")
    assert profile.processing_config.model_tier == "deep"

    with pytest.raises(ValueError, match="is a remote A2A profile and cannot use"):
        validate_profile_model_tier(profile, config.model_tiers)


def test_remote_profile_inherits_no_operator_default_model(tmp_path: Path) -> None:
    """An operator's inline default is as inapplicable to it as the tier was."""
    config = _loaded_with_operator_config(
        tmp_path,
        "default_profile_settings:\n"
        "  processing_config:\n"
        '    provider: "anthropic"\n'
        '    llm_model: "claude-sonnet-5"\n' + _REMOTE_PROFILE_YAML,
    )

    profile = next(p for p in config.service_profiles if p.id == "k8s_agent")
    assert profile.processing_config.provider is None
    assert profile.processing_config.llm_model is None


def test_remote_profile_inherits_no_auto_routing(tmp_path: Path) -> None:
    """A remote agent runs no routing policy of ours.

    An inherited `model_selection: auto` would ask the classifier to choose a
    tier for a profile that has none by construction, which
    `validate_profile_model_tier` refuses -- so every remote profile in a
    deployment whose defaults route would fail startup.
    """
    config = _loaded_with_operator_config(
        tmp_path,
        "default_profile_settings:\n"
        "  processing_config:\n"
        '    model_selection: "auto"\n'
        '  auto_model_tiers: ["standard"]\n'
        '  auto_routing_guidance: "Prefer standard."\n' + _REMOTE_PROFILE_YAML,
    )

    profile = next(p for p in config.service_profiles if p.id == "k8s_agent")
    assert profile.processing_config.model_selection == "explicit"
    assert profile.auto_model_tiers is None
    assert profile.auto_routing_guidance is None
    assert validate_profile_model_tier(profile, config.model_tiers) is None


class TestStartupConfigRedaction:
    """Regression tests for startup configuration redaction in load_config and _log_config."""

    def test_startup_log_redacts_mcp_config_env_vars_with_sentinel_brave_api_key(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """MCP env variables expanded at startup are redacted in startup logs."""
        mcp_file = tmp_path / "mcp_servers.json"
        mcp_file.write_text(
            json.dumps({
                "mcpServers": {
                    "brave": {
                        "command": "brave-search-mcp-server",
                        "args": ["--transport", "stdio"],
                        "env": {
                            "BRAVE_API_KEY": "$BRAVE_API_KEY",
                            "AUTHORIZATION": "Bearer ${BRAVE_AUTH_TOKEN}",
                        },
                    }
                }
            })
        )
        monkeypatch.setenv("BRAVE_API_KEY", "sentinel-brave-secret-key-98765")
        monkeypatch.setenv("BRAVE_AUTH_TOKEN", "sentinel-brave-auth-token-43210")
        monkeypatch.setenv("MCP_CONFIG_PATH", str(mcp_file))

        with caplog.at_level(logging.INFO, logger="family_assistant.config_loader"):
            config = load_config(
                defaults_file_path=str(tmp_path / "nonexistent_defaults.yaml"),
                config_file_path=str(tmp_path / "nonexistent_config.yaml"),
                prompts_file_path=str(tmp_path / "nonexistent_prompts.yaml"),
                load_dotenv_file=False,
            )

        # Ensure secrets are not present in logs
        assert "sentinel-brave-secret-key-98765" not in caplog.text
        assert "sentinel-brave-auth-token-43210" not in caplog.text

        # Ensure key names are diagnostically visible with [REDACTED] markers
        assert "BRAVE_API_KEY" in caplog.text
        assert "AUTHORIZATION" in caplog.text
        assert '"BRAVE_API_KEY": "[REDACTED]"' in caplog.text
        assert '"AUTHORIZATION": "[REDACTED]"' in caplog.text

        # Verify the actual loaded config has the real expanded credentials
        brave_env = config.mcp_config.mcpServers["brave"].env
        assert brave_env["BRAVE_API_KEY"] == "sentinel-brave-secret-key-98765"
        assert brave_env["AUTHORIZATION"] == "Bearer sentinel-brave-auth-token-43210"

    def test_startup_log_redacts_yaml_and_config_model_credentials(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Declared credential fields and embedded DSN passwords in YAML are redacted."""
        config_yaml = """
telegram_token: "secret-bot-token-1234"
openai_api_key: "sk-proj-supersecretkey5678"
database_url: "postgresql+asyncpg://app_user:db-secret-password-999@db.internal:5432/appdb"
calendar_config:
  caldav:
    username: "caluser"
    password: "caldav-secret-password"
    calendar_urls:
      - "https://cal.example.com/dav"
pwa_config:
  vapid_public_key: "pub-key-123"
  vapid_private_key: "vapid-secret-private-key"
  vapid_contact_email: "admin@example.com"
apns:
  team_id: "TEAM123"
  key_id: "KEY123"
  auth_key: "apns-auth-key-secret"
  bundle_id: "com.example.app"
google_integration:
  oauth_client_id: "client-id-xyz"
  oauth_client_secret: "google-secret-client-secret"
  credential_encryption_key: "encryption-key-secret"
mqtt_config:
  broker_host: "mqtt.internal"
  password: "mqtt-secret-password"
keychute_config:
  token: "keychute-secret-token"
"""
        config_file = tmp_path / "config.yaml"
        config_file.write_text(config_yaml)

        with caplog.at_level(logging.INFO, logger="family_assistant.config_loader"):
            config = load_config(
                defaults_file_path=str(tmp_path / "nonexistent_defaults.yaml"),
                config_file_path=str(config_file),
                prompts_file_path=str(tmp_path / "nonexistent_prompts.yaml"),
                load_dotenv_file=False,
            )

        # None of the secret values must appear in the logs
        for secret in (
            "secret-bot-token-1234",
            "sk-proj-supersecretkey5678",
            "db-secret-password-999",
            "caldav-secret-password",
            "vapid-secret-private-key",
            "apns-auth-key-secret",
            "google-secret-client-secret",
            "encryption-key-secret",
            "mqtt-secret-password",
            "keychute-secret-token",
        ):
            assert secret not in caplog.text, f"Secret {secret} leaked in logs!"

        # Key names and non-secret metadata must remain visible
        assert "telegram_token" in caplog.text
        assert "openai_api_key" in caplog.text
        assert "database_url" in caplog.text
        assert "vapid_private_key" in caplog.text
        assert "auth_key" in caplog.text
        assert "oauth_client_secret" in caplog.text
        assert "credential_encryption_key" in caplog.text
        assert "mqtt_config" in caplog.text
        assert "keychute_config" in caplog.text

        # DSN password is redacted
        assert (
            "postgresql+asyncpg://app_user:[REDACTED]@db.internal:5432/appdb"
            in caplog.text
        )
        # SecretStr fields are masked
        assert '"telegram_token": "**********"' in caplog.text
        assert '"openai_api_key": "**********"' in caplog.text

        # Real values remain intact on the validated AppConfig model
        assert config.telegram_token is not None
        assert config.telegram_token.get_secret_value() == "secret-bot-token-1234"
        assert config.openai_api_key is not None
        assert config.openai_api_key.get_secret_value() == "sk-proj-supersecretkey5678"

    def test_startup_log_validation_failure_omits_config_dump_and_does_not_leak_secrets(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Validation failures omit whole-config dump and do not leak any secrets."""
        mcp_file = tmp_path / "mcp_servers.json"
        mcp_file.write_text(
            json.dumps({
                "mcpServers": {
                    "brave": {
                        "command": "brave-search-mcp-server",
                        "env": {
                            "BRAVE_API_KEY": "$BRAVE_API_KEY",
                        },
                    }
                }
            })
        )
        monkeypatch.setenv("BRAVE_API_KEY", "sentinel-failure-mcp-secret-key")
        monkeypatch.setenv("MCP_CONFIG_PATH", str(mcp_file))
        monkeypatch.setenv("TIMEZONE", "Invalid/Timezone")
        monkeypatch.setenv(
            "DATABASE_URL",
            "postgresql+asyncpg://user:fail-dsn-password@db.internal:5432/faildb",
        )
        monkeypatch.setenv("TELEGRAM_TOKEN", "sentinel-fail-telegram-secret")
        monkeypatch.setenv("OPENAI_API_KEY", "sentinel-fail-openai-secret")

        with (
            caplog.at_level(logging.INFO, logger="family_assistant.config_loader"),
            pytest.raises(ValidationError),
        ):
            load_config(
                defaults_file_path=str(tmp_path / "nonexistent_defaults.yaml"),
                config_file_path=str(tmp_path / "nonexistent_config.yaml"),
                prompts_file_path=str(tmp_path / "nonexistent_prompts.yaml"),
                load_dotenv_file=False,
            )

        # Whole-config dump must NOT be logged on validation failure
        assert "Final configuration (excluding secrets):" not in caplog.text
        # Validation failure error must be logged
        assert "Configuration validation failed:" in caplog.text

        # Verify no secrets were leaked into the logs
        assert "sentinel-failure-mcp-secret-key" not in caplog.text
        assert "fail-dsn-password" not in caplog.text
        assert "sentinel-fail-telegram-secret" not in caplog.text
        assert "sentinel-fail-openai-secret" not in caplog.text

    def test_log_config_does_not_mutate_input_data(self) -> None:
        """Logging redacts the output without changing the caller's config data."""
        raw_config: dict[str, Any] = {
            "database_url": "postgresql+asyncpg://user:password123@host:5432/db",
            "mcp_config": {
                "mcpServers": {
                    "custom": {
                        "command": "run.sh",
                        "env": {
                            "API_KEY": "secret-key-val",
                            "AUTH_TOKEN": "token-val",
                        },
                    }
                }
            },
            "service_profiles": [
                {
                    "id": "profile1",
                    "processing_config": {
                        "home_assistant_token": SecretStr("ha-token-secret"),
                    },
                }
            ],
        }
        original_snapshot = copy.deepcopy(raw_config)

        _log_config(raw_config)

        assert raw_config == original_snapshot

    def test_startup_log_broad_nested_credentials(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Broad nested credentials across plugins, profiles, camera, and webhook are redacted."""
        config_yaml = """
plugins:
  home_assistant:
    default:
      api_url: "http://ha.local"
      token: "ha-secret-token-nested"
  reolink:
    default:
      cameras:
        front_door:
          host: "192.168.1.100"
          username: "admin"
          password: "cam-password-secret-123"
event_system:
  enabled: true
  sources:
    webhook:
      enabled: true
      secrets:
        source1: "webhook-secret-key-abc"
ucp_config:
  signing_private_key: "ucp-private-signing-key-secret"
"""
        config_file = tmp_path / "config.yaml"
        config_file.write_text(config_yaml)

        with caplog.at_level(logging.INFO, logger="family_assistant.config_loader"):
            load_config(
                defaults_file_path=str(tmp_path / "nonexistent_defaults.yaml"),
                config_file_path=str(config_file),
                prompts_file_path=str(tmp_path / "nonexistent_prompts.yaml"),
                load_dotenv_file=False,
            )

        for secret in (
            "ha-secret-token-nested",
            "cam-password-secret-123",
            "webhook-secret-key-abc",
            "ucp-private-signing-key-secret",
        ):
            assert secret not in caplog.text, f"Secret {secret} leaked in logs!"

        assert "front_door" in caplog.text
        assert "webhook" in caplog.text
        assert "signing_private_key" in caplog.text


def test_a_profile_overriding_model_selection_actually_gets_it(tmp_path: Path) -> None:
    """A gate that fails open silently is what the key list exists to prevent.

    `model_selection` decides whether a classifier runs before every turn on
    the profile, so a value that parsed and was then dropped would leave an
    operator's "do not route this one" with no effect at all.
    """
    processing_config = _resolved_default_assistant(
        tmp_path,
        "service_profiles:\n"
        '  - id: "default_assistant"\n'
        "    processing_config:\n"
        '      model_selection: "explicit"\n',
    )

    assert processing_config.model_selection == "explicit"


def test_a_profile_replaces_the_inherited_routing_guidance(tmp_path: Path) -> None:
    """Guidance describes one agent's threshold; merging two describes neither."""
    config = _loaded_with_operator_config(
        tmp_path,
        "default_profile_settings:\n"
        '  auto_routing_guidance: "Everything is easy."\n'
        "service_profiles:\n"
        '  - id: "default_assistant"\n'
        '    auto_routing_guidance: "Reach for deep when evidence conflicts."\n'
        '  - id: "email_intake"\n',
    )

    assistant = next(p for p in config.service_profiles if p.id == "default_assistant")
    inheritor = next(p for p in config.service_profiles if p.id == "email_intake")
    assert assistant.auto_routing_guidance == "Reach for deep when evidence conflicts."
    assert inheritor.auto_routing_guidance == "Everything is easy."


def test_routing_switched_on_without_a_classifier_is_a_startup_error() -> None:
    """Otherwise the omission surfaces as errors that look like a provider outage."""
    with pytest.raises(ValidationError, match="names no model"):
        AppConfig.model_validate({
            "model_routing": {"mode": "active", "classifier": {"provider": "google"}}
        })


def test_routing_left_off_needs_no_classifier() -> None:
    """A deployment that never routes should not have to configure a router."""
    config = AppConfig.model_validate({"model_routing": {"mode": "off"}})

    assert config.model_routing.classifier.model is None


def test_typesafe_api_key_env_maps_to_top_level_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_file = tmp_path / "config.yaml"
    config_file.write_text(yaml.dump({"typesafe_api_key": "yaml-key"}))
    prompts_file = tmp_path / "prompts.yaml"
    prompts_file.write_text(yaml.dump({"system_prompt": "test"}))
    monkeypatch.setenv("TYPESAFE_API_KEY", "env-typesafe-key")

    config = load_config(
        config_file_path=str(config_file),
        prompts_file_path=str(prompts_file),
        load_dotenv_file=False,
    )

    assert config.typesafe_api_key is not None
    assert config.typesafe_api_key.get_secret_value() == "env-typesafe-key"


def test_typesafe_key_can_be_the_auto_classifier_on_its_own() -> None:
    config = AppConfig.model_validate({
        "typesafe_api_key": "test-key",
        "model_routing": {"mode": "active"},
    })

    target = config.resolve_decision_target("model_routing")
    assert target is not None
    assert target.provider == "typesafe"
    assert target.model == "jev-1.13.0"


def test_google_decision_model_can_be_the_auto_classifier_on_its_own() -> None:
    config = AppConfig.model_validate({
        "gemini_api_key": "gemini-key",
        "decision_model": {"provider": "google"},
        "model_routing": {"mode": "active"},
    })

    target = config.resolve_decision_target("model_routing")
    assert target is not None
    assert target.provider == "google"
    assert target.model == "gemini-decision-2"
