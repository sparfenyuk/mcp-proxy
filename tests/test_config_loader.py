"""Tests for the configuration loader module."""

import json
import shutil
import tempfile
import typing as t
from collections.abc import Callable, Generator
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from mcp.client.stdio import StdioServerParameters

from mcp_proxy.config_loader import (
    HotReloadStdioServerParameters,
    load_named_server_configs_from_file,
)


@pytest.fixture
def create_temp_config_file() -> Generator[Callable[[dict[str, t.Any]], str], None, None]:
    """Creates a temporary JSON config file and returns its path."""
    temp_files: list[str] = []

    def _create_temp_config_file(config_content: dict[str, t.Any]) -> str:
        with tempfile.NamedTemporaryFile(
            mode="w",
            delete=False,
            suffix=".json",
        ) as tmp_config:
            json.dump(config_content, tmp_config)
            temp_files.append(tmp_config.name)
            return tmp_config.name

    yield _create_temp_config_file

    for f_path in temp_files:
        path = Path(f_path)
        if path.exists():
            path.unlink()


def test_load_valid_config(create_temp_config_file: Callable[[dict[str, t.Any]], str]) -> None:
    """Test loading a valid configuration file."""
    config_content = {
        "mcpServers": {
            "server1": {
                "command": "echo",
                "args": ["hello"],
                "env": {"FOO": "bar"},
                "enabled": True,
            },
            "server2": {
                "command": "cat",
                "args": ["file.txt"],
            },
        },
    }
    tmp_config_path = create_temp_config_file(config_content)
    base_env = {"PASSED": "env_value"}
    base_env_with_added_env = {"PASSED": "env_value", "FOO": "bar"}

    loaded_params = load_named_server_configs_from_file(tmp_config_path, base_env)

    assert "server1" in loaded_params
    assert loaded_params["server1"].command == "echo"
    assert loaded_params["server1"].args == ["hello"]
    assert (
        loaded_params["server1"].env == base_env_with_added_env
    )  # Env is a copy, check if it contains base_env items

    assert "server2" in loaded_params
    assert loaded_params["server2"].command == "cat"
    assert loaded_params["server2"].args == ["file.txt"]
    assert loaded_params["server2"].env == base_env


def test_load_config_with_not_enabled_server(
    create_temp_config_file: Callable[[dict[str, t.Any]], str],
) -> None:
    """Test loading a configuration with disabled servers."""
    config_content = {
        "mcpServers": {
            "explicitly_enabled_server": {"command": "true_command", "enabled": True},
            # No 'enabled' flag, defaults to True
            "implicitly_enabled_server": {"command": "another_true_command"},
            "not_enabled_server": {"command": "false_command", "enabled": False},
        },
    }
    tmp_config_path = create_temp_config_file(config_content)
    loaded_params = load_named_server_configs_from_file(tmp_config_path, {})

    assert "explicitly_enabled_server" in loaded_params
    assert loaded_params["explicitly_enabled_server"].command == "true_command"
    assert "implicitly_enabled_server" in loaded_params
    assert loaded_params["implicitly_enabled_server"].command == "another_true_command"
    assert "not_enabled_server" not in loaded_params


@pytest.mark.parametrize("servers", [None, [], "server", 42, True])
def test_mcp_servers_must_be_an_object(
    create_temp_config_file: Callable[[dict[str, t.Any]], str], servers: object
) -> None:
    """Reject a non-object server collection as an invalid configuration."""
    path = create_temp_config_file({"mcpServers": servers})
    with pytest.raises(ValueError, match="'mcpServers' must be an object"):
        load_named_server_configs_from_file(path, {})


def test_file_not_found() -> None:
    """Test handling of non-existent configuration files."""
    with pytest.raises(FileNotFoundError):
        load_named_server_configs_from_file("non_existent_file.json", {})


def test_json_decode_error() -> None:
    """Test handling of invalid JSON in configuration files."""
    # Create a file with invalid JSON content
    with tempfile.NamedTemporaryFile(
        mode="w",
        delete=False,
        suffix=".json",
    ) as tmp_config:
        tmp_config.write("this is not json {")
        tmp_config_path = tmp_config.name

    # Use try/finally to ensure cleanup
    try:
        with pytest.raises(json.JSONDecodeError):
            load_named_server_configs_from_file(tmp_config_path, {})
    finally:
        path = Path(tmp_config_path)
        if path.exists():
            path.unlink()


def test_load_example_fetch_config_if_uvx_exists() -> None:
    """Test loading the example fetch configuration if uvx is available."""
    if not shutil.which("uvx"):
        pytest.skip("uvx command not found in PATH, skipping test for example config.")

    # Assuming the test is run from the root of the repository
    example_config_path = Path(__file__).parent.parent / "config_example.json"

    if not example_config_path.exists():
        pytest.fail(
            f"Example config file not found at expected path: {example_config_path}",
        )

    base_env = {"EXAMPLE_ENV": "true"}
    loaded_params = load_named_server_configs_from_file(example_config_path, base_env)

    assert "fetch" in loaded_params
    fetch_param = loaded_params["fetch"]
    assert isinstance(fetch_param, StdioServerParameters)
    assert fetch_param.command == "uvx"
    assert fetch_param.args == ["mcp-server-fetch"]
    assert fetch_param.env == base_env
    # The 'timeout' and 'transportType' fields from the config are currently ignored by the loader,
    # so no need to assert them on StdioServerParameters.


def test_example_config_has_exactly_one_hotreload_server() -> None:
    """The example config loads with exactly one hot-reload server."""
    example_config_path = Path(__file__).parent.parent / "config_example.json"
    loaded_params = load_named_server_configs_from_file(example_config_path, {})
    hot = [p for p in loaded_params.values() if isinstance(p, HotReloadStdioServerParameters)]
    assert len(hot) == 1


def test_invalid_config_format_missing_mcpservers(
    create_temp_config_file: Callable[[dict[str, t.Any]], str],
) -> None:
    """Test handling of configuration files missing the mcpServers key."""
    config_content = {"some_other_key": "value"}
    tmp_config_path = create_temp_config_file(config_content)

    with pytest.raises(ValueError, match="Missing 'mcpServers' key"):
        load_named_server_configs_from_file(tmp_config_path, {})


@patch("mcp_proxy.config_loader.logger")
def test_invalid_server_entry_not_dict(
    mock_logger: Mock,
    create_temp_config_file: Callable[[dict[str, t.Any]], str],
) -> None:
    """Test handling of server entries that are not dictionaries."""
    config_content = {"mcpServers": {"server1": "not_a_dict"}}
    tmp_config_path = create_temp_config_file(config_content)

    loaded_params = load_named_server_configs_from_file(tmp_config_path, {})
    assert len(loaded_params) == 0  # No servers should be loaded
    mock_logger.warning.assert_called_with(
        "Skipping invalid server config for '%s' in %s. Entry is not a dictionary.",
        "server1",
        tmp_config_path,
    )


@patch("mcp_proxy.config_loader.logger")
def test_server_entry_missing_command(
    mock_logger: Mock,
    create_temp_config_file: Callable[[dict[str, t.Any]], str],
) -> None:
    """Test handling of server entries missing the command field."""
    config_content = {"mcpServers": {"server_no_command": {"args": ["arg1"]}}}
    tmp_config_path = create_temp_config_file(config_content)
    loaded_params = load_named_server_configs_from_file(tmp_config_path, {})
    assert "server_no_command" not in loaded_params
    mock_logger.warning.assert_called_with(
        "Named server '%s' from config is missing 'command'. Skipping.",
        "server_no_command",
    )


@pytest.mark.parametrize("invalid_command", [123, ["echo"], {"cmd": "echo"}])
@patch("mcp_proxy.config_loader.logger")
def test_server_entry_invalid_command_type(
    mock_logger: Mock,
    create_temp_config_file: Callable[[dict[str, t.Any]], str],
    invalid_command: object,
) -> None:
    """Test handling of server entries with a non-string command."""
    config_content = {
        "mcpServers": {
            "server_invalid_command": {"command": invalid_command, "args": []},
            "server_good": {"command": "echo", "args": ["hi"]},
        },
    }
    tmp_config_path = create_temp_config_file(config_content)
    loaded_params = load_named_server_configs_from_file(tmp_config_path, {})
    assert "server_invalid_command" not in loaded_params
    assert "server_good" in loaded_params
    mock_logger.warning.assert_called_with(
        "Named server '%s' from config has invalid 'command' (must be a string). Skipping.",
        "server_invalid_command",
    )


@pytest.mark.parametrize("invalid_args", [["hi", 123], [None], ["hi", {"a": 1}]])
@patch("mcp_proxy.config_loader.logger")
def test_server_entry_invalid_args_element_type(
    mock_logger: Mock,
    create_temp_config_file: Callable[[dict[str, t.Any]], str],
    invalid_args: object,
) -> None:
    """Test handling of server entries with non-string args elements."""
    config_content = {
        "mcpServers": {
            "server_invalid_args": {"command": "echo", "args": invalid_args},
            "server_good": {"command": "echo", "args": ["hi"]},
        },
    }
    tmp_config_path = create_temp_config_file(config_content)
    loaded_params = load_named_server_configs_from_file(tmp_config_path, {})
    assert "server_invalid_args" not in loaded_params
    assert "server_good" in loaded_params
    mock_logger.warning.assert_called_with(
        "Named server '%s' from config has invalid 'args' (must be a list of strings). Skipping.",
        "server_invalid_args",
    )


@patch("mcp_proxy.config_loader.logger")
def test_server_entry_invalid_args_type(
    mock_logger: Mock,
    create_temp_config_file: Callable[[dict[str, t.Any]], str],
) -> None:
    """Test handling of server entries with invalid args type."""
    config_content = {
        "mcpServers": {
            "server_invalid_args": {"command": "mycmd", "args": "not_a_list"},
        },
    }
    tmp_config_path = create_temp_config_file(config_content)
    loaded_params = load_named_server_configs_from_file(tmp_config_path, {})
    assert "server_invalid_args" not in loaded_params
    mock_logger.warning.assert_called_with(
        "Named server '%s' from config has invalid 'args' (must be a list). Skipping.",
        "server_invalid_args",
    )


@pytest.mark.parametrize(
    "invalid_env",
    ["not_a_dict", ["A", "B"], None, {"A": 123}],
)
@patch("mcp_proxy.config_loader.logger")
def test_server_entry_invalid_env_type(
    mock_logger: Mock,
    create_temp_config_file: Callable[[dict[str, t.Any]], str],
    invalid_env: object,
) -> None:
    """Test handling of server entries with an invalid env value.

    A malformed env in one entry must be skipped with a warning, like a
    missing command or a non-list args, instead of aborting the whole load
    and taking healthy servers down with it.
    """
    config_content = {
        "mcpServers": {
            "server_invalid_env": {"command": "mycmd", "env": invalid_env},
            "server_good": {"command": "mycmd", "env": {"A": "1"}},
        },
    }
    tmp_config_path = create_temp_config_file(config_content)
    loaded_params = load_named_server_configs_from_file(tmp_config_path, {})
    assert "server_invalid_env" not in loaded_params
    assert "server_good" in loaded_params
    assert loaded_params["server_good"].env == {"A": "1"}
    mock_logger.warning.assert_called_with(
        "Named server '%s' from config has invalid 'env' (must be an object "
        "of string values). Skipping.",
        "server_invalid_env",
    )


@patch("mcp_proxy.config_loader.logger")
@pytest.mark.parametrize(
    "server_config",
    [
        {"args": ["hello"]},
        {"command": "echo", "args": "not a list"},
        {"command": "echo", "args": [], "env": {"A": 1}},
    ],
    ids=["missing-command", "invalid-args", "invalid-env"],
)
def test_server_entry_empty_name_skipped(
    mock_logger: Mock,
    create_temp_config_file: Callable[[dict[str, t.Any]], str],
    server_config: dict[str, t.Any],
) -> None:
    """Test handling of a server entry with an empty name.

    An empty key (``"mcpServers": {"": {...}}``) must be skipped with a
    warning, like a malformed env or a missing command, instead of
    producing a broken ``/servers/`` route. Healthy entries must still load.
    """
    config_content = {
        "mcpServers": {
            "": server_config,
            "server_good": {"command": "echo", "args": ["hi"]},
        },
    }
    tmp_config_path = create_temp_config_file(config_content)
    loaded_params = load_named_server_configs_from_file(tmp_config_path, {})
    assert "" not in loaded_params
    assert "server_good" in loaded_params
    mock_logger.warning.assert_called_once_with(
        "Skipping named server entry with an empty name in config.",
    )


def test_only_empty_name_entry_loads_nothing(
    create_temp_config_file: Callable[[dict[str, t.Any]], str],
) -> None:
    """Test that a config with only an empty-named entry loads no servers.

    Otherwise the loader would return a bogus entry and the caller's
    "no stdio servers configured" guard would be bypassed.
    """
    config_content = {"mcpServers": {"": {"command": "echo", "args": ["hello"]}}}
    tmp_config_path = create_temp_config_file(config_content)
    loaded_params = load_named_server_configs_from_file(tmp_config_path, {})
    assert len(loaded_params) == 0


def test_empty_mcpservers_dict(create_temp_config_file: Callable[[dict[str, t.Any]], str]) -> None:
    """Test handling of configuration files with empty mcpServers dictionary."""
    config_content: dict[str, t.Any] = {"mcpServers": {}}
    tmp_config_path = create_temp_config_file(config_content)
    loaded_params = load_named_server_configs_from_file(tmp_config_path, {})
    assert len(loaded_params) == 0


def test_config_file_is_empty_json_object(
    create_temp_config_file: Callable[[dict[str, t.Any]], str],
) -> None:
    """Test handling of configuration files with empty JSON objects."""
    config_content: dict[str, t.Any] = {}  # Empty JSON object
    tmp_config_path = create_temp_config_file(config_content)
    with pytest.raises(ValueError, match="Missing 'mcpServers' key"):
        load_named_server_configs_from_file(tmp_config_path, {})


def test_config_file_is_empty_string() -> None:
    """Test handling of configuration files with empty content."""
    # Create a file with an empty string
    with tempfile.NamedTemporaryFile(
        mode="w",
        delete=False,
        suffix=".json",
    ) as tmp_config:
        tmp_config.write("")  # Empty content
        tmp_config_path = tmp_config.name
    try:
        with pytest.raises(json.JSONDecodeError):
            load_named_server_configs_from_file(tmp_config_path, {})
    finally:
        path = Path(tmp_config_path)
        if path.exists():
            path.unlink()


@pytest.mark.parametrize("bom", [b"", b"\xef\xbb\xbf"], ids=["no-bom", "bom"])
def test_load_utf8_config(tmp_path: Path, bom: bytes) -> None:
    """Test loading a UTF-8 config file with non-ASCII content, with and without a BOM."""
    config_content = {
        "mcpServers": {
            "server1": {"command": "echo", "args": ["café"], "env": {"GREETING": "안녕"}}
        },
    }
    tmp_config_path = tmp_path / "config.json"
    tmp_config_path.write_bytes(bom + json.dumps(config_content, ensure_ascii=False).encode())

    loaded_params = load_named_server_configs_from_file(tmp_config_path, {})

    assert loaded_params["server1"].args == ["café"]
    assert loaded_params["server1"].env == {"GREETING": "안녕"}


def test_hotreload_true_watches_only_existing_files(
    create_temp_config_file: Callable[[dict[str, t.Any]], str], tmp_path: Path
) -> None:
    """Hotreload true yields the subclass watching only existing files, in args order."""
    server_py = tmp_path / "server.py"
    server_py.write_text("")
    cfg = create_temp_config_file(
        {
            "mcpServers": {
                "hot": {
                    "command": "python",
                    "args": [str(server_py), "--flag", str(tmp_path / "missing.py")],
                    "hotreload": True,
                },
            }
        }
    )
    result = load_named_server_configs_from_file(cfg, {})
    params = result["hot"]
    assert isinstance(params, HotReloadStdioServerParameters)
    assert params.watch_paths == [server_py]


@pytest.mark.parametrize("extra", [{}, {"hotreload": False}])
def test_hotreload_false_or_absent_is_plain(
    create_temp_config_file: Callable[[dict[str, t.Any]], str], extra: dict[str, t.Any]
) -> None:
    """False or absent hotreload yields a plain StdioServerParameters."""
    cfg = create_temp_config_file({"mcpServers": {"s": {"command": "echo", **extra}}})
    params = load_named_server_configs_from_file(cfg, {})["s"]
    assert not isinstance(params, HotReloadStdioServerParameters)


def test_hotreload_non_bool_skipped_sibling_kept(
    create_temp_config_file: Callable[[dict[str, t.Any]], str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A non-bool hotreload skips that entry with a named warning; siblings load."""
    cfg = create_temp_config_file(
        {
            "mcpServers": {
                "bad": {"command": "echo", "hotreload": "yes"},
                "good": {"command": "echo"},
            }
        }
    )
    with caplog.at_level("WARNING"):
        result = load_named_server_configs_from_file(cfg, {})
    assert list(result) == ["good"]
    assert (
        "Named server 'bad' from config has invalid 'hotreload' (must be a boolean). Skipping."
        in caplog.text
    )


def test_hotreload_no_existing_file_warns(
    create_temp_config_file: Callable[[dict[str, t.Any]], str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Hotreload with no existing file in args warns once and keeps an empty watch list."""
    cfg = create_temp_config_file(
        {"mcpServers": {"h": {"command": "echo", "args": ["nope.py"], "hotreload": True}}}
    )
    with caplog.at_level("WARNING"):
        result = load_named_server_configs_from_file(cfg, {})
    params = result["h"]
    assert isinstance(params, HotReloadStdioServerParameters)
    assert params.watch_paths == []
    assert (
        caplog.text.count(
            "Named server 'h' has hotreload enabled but no existing file in 'args'; "
            "hot reload is inactive."
        )
        == 1
    )
