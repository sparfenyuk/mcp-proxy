"""Configuration loader for MCP proxy.

This module provides functionality to load named server configurations from JSON files.
"""

import json
import logging
from pathlib import Path
from typing import Any

from mcp.client.stdio import StdioServerParameters

logger = logging.getLogger(__name__)

_INVALID_NAME_CHARS: frozenset[str] = frozenset("/\\?#%{}")
_CONTROL_CHAR_START: int = 32
_DELETE_CHAR: int = 127


def is_valid_named_server_name(name: str) -> bool:
    r"""Return whether ``name`` is safe to mount under ``/servers/<name>``.

    Rejects empty names, dot-segments (``.`` and ``..``), whitespace, ASCII
    control characters, URL delimiters (``/``, ``\``, ``?``, ``#``, ``%``),
    and Starlette route-template braces (``{`` and ``}``).
    """
    if not name or name in {".", ".."}:
        return False
    return not any(
        char in _INVALID_NAME_CHARS
        or char.isspace()
        or ord(char) < _CONTROL_CHAR_START
        or ord(char) == _DELETE_CHAR
        for char in name
    )


def _validated_entry(
    name: str, command: object, command_args: object, env: object
) -> tuple[str, list[str], dict[str, str]] | None:
    """Validate one named server entry and return its narrowed values.

    Each malformed entry is logged with its own warning and skipped by
    returning None, so one bad server never takes the healthy ones down.
    Validation and typing live in the same place on purpose: the caller
    only ever sees values that already passed the isinstance checks, so
    no cast or ignore is needed to satisfy mypy.

    Args:
        name: The server name, used in the skip warning.
        command: The raw ``command`` value from the config.
        command_args: The raw ``args`` value from the config.
        env: The raw ``env`` value from the config.

    Returns:
        A ``(command, args, env)`` tuple with narrowed types when the
        entry is valid, or None when it was skipped.
    """
    name_is_valid = is_valid_named_server_name(name)
    if not name_is_valid or not command:
        if not name:
            logger.warning("Skipping named server entry with an empty name in config.")
        elif not name_is_valid:
            logger.warning(
                "Named server '%s' from config has an invalid name "
                "(must be a single safe URL path segment). Skipping.",
                name,
            )
        else:
            logger.warning("Named server '%s' from config is missing 'command'. Skipping.", name)
        return None
    if not isinstance(command, str):
        logger.warning(
            "Named server '%s' from config has invalid 'command' (must be a string). Skipping.",
            name,
        )
        return None
    if not isinstance(command_args, list):
        logger.warning(
            "Named server '%s' from config has invalid 'args' (must be a list). Skipping.",
            name,
        )
        return None
    if not all(isinstance(arg, str) for arg in command_args):
        logger.warning(
            "Named server '%s' from config has invalid 'args' (must be a list of "
            "strings). Skipping.",
            name,
        )
        return None
    if not (
        isinstance(env, dict)
        and all(isinstance(k, str) and isinstance(v, str) for k, v in env.items())
    ):
        logger.warning(
            "Named server '%s' from config has invalid 'env' (must be an object "
            "of string values). Skipping.",
            name,
        )
        return None
    return command, command_args, env


def _read_config_document(config_file_path: str | Path) -> object:
    """Decode the same JSON format for server definitions and proxy options."""
    with Path(config_file_path).open(encoding="utf-8-sig") as stream:
        return json.load(stream)


def load_named_server_configs_from_file(
    config_file_path: str | Path,
    base_env: dict[str, str],
) -> dict[str, StdioServerParameters]:
    """Loads named server configurations from a JSON file.

    Args:
        config_file_path: Path to the JSON configuration file.
        base_env: The base environment dictionary to be inherited by servers.

    Returns:
        A dictionary of named server parameters.

    Raises:
        FileNotFoundError: If the config file is not found.
        json.JSONDecodeError: If the config file contains invalid JSON.
        ValueError: If the config file format is invalid.
    """
    servers, _ = load_named_servers_and_document(config_file_path, base_env)
    return servers


def load_named_servers_and_document(
    config_file_path: str | Path,
    base_env: dict[str, str],
) -> tuple[dict[str, StdioServerParameters], dict[str, Any]]:
    """Load named servers and retain their JSON document for global proxy settings."""
    named_stdio_params: dict[str, StdioServerParameters] = {}
    logger.info("Loading named server configurations from: %s", config_file_path)

    try:
        config_data = _read_config_document(config_file_path)
    except FileNotFoundError:
        logger.exception("Configuration file not found: %s", config_file_path)
        raise
    except json.JSONDecodeError:
        logger.exception("Error decoding JSON from configuration file: %s", config_file_path)
        raise
    except Exception as e:
        logger.exception(
            "Unexpected error opening or reading configuration file %s",
            config_file_path,
        )
        error_message = f"Could not read configuration file: {e}"
        raise ValueError(error_message) from e

    if not isinstance(config_data, dict) or "mcpServers" not in config_data:
        msg = f"Invalid config file format in {config_file_path}. Missing 'mcpServers' key."
        logger.error(msg)
        raise ValueError(msg)

    servers = config_data["mcpServers"]
    if not isinstance(servers, dict):
        msg = f"Invalid config file format in {config_file_path}. 'mcpServers' must be an object."
        logger.error(msg)
        # Invalid config shapes use ValueError as documented by this loader.
        raise ValueError(msg)  # noqa: TRY004

    for name, server_config in servers.items():
        if not isinstance(server_config, dict):
            logger.warning(
                "Skipping invalid server config for '%s' in %s. Entry is not a dictionary.",
                name,
                config_file_path,
            )
            continue
        # Default to enabled; "disabled" is the field some MCP client configs use.
        if not server_config.get("enabled", True) or server_config.get("disabled") is True:
            logger.info("Named server '%s' from config is not enabled. Skipping.", name)
            continue

        command = server_config.get("command")
        command_args = server_config.get("args", [])
        env = server_config.get("env", {})

        validated = _validated_entry(name, command, command_args, env)
        if validated is None:
            continue
        command, command_args, env = validated

        new_env = base_env.copy()
        new_env.update(env)

        named_stdio_params[name] = StdioServerParameters(
            command=command,
            args=command_args,
            env=new_env,
            cwd=None,
        )
        logger.info(
            "Configured named server '%s' from config: %s %s",
            name,
            command,
            " ".join(command_args),
        )

    return named_stdio_params, config_data


def load_proxy_options_from_file(config_file_path: str | Path) -> dict[str, Any]:
    """Read optional global transport limits from a named-server JSON config.

    The mcpProxy section applies to all HTTP routes; individual mcpServers
    entries continue to contain only child process launch settings.
    """
    return proxy_options_from_document(_read_config_document(config_file_path))


def proxy_options_from_document(document: object) -> dict[str, Any]:
    """Extract the global transport limits from a parsed named-server configuration."""
    if not isinstance(document, dict):
        raise TypeError("Named-server configuration must be a JSON object")
    options = document.get("mcpProxy", {})
    if not isinstance(options, dict):
        raise TypeError("'mcpProxy' must be a JSON object")
    allowed = {"session_idle_timeout", "max_sessions"}
    unexpected = set(options) - allowed
    if unexpected:
        message = f"Unknown mcpProxy setting(s): {', '.join(sorted(unexpected))}"
        raise ValueError(message)
    return options
