"""User-level Project Brain defaults and settings precedence.

This module owns the Project Brain user file at
`${XDG_CONFIG_HOME:-~/.config}/projectbrain/config.toml`. The file holds
shared curator defaults only. It is not native harness configuration: no
provider endpoint, credential, permission, or global model of OpenCode or
Hermes is read or written here.
"""

from __future__ import annotations

import json
import os
import tempfile
import tomllib
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from .errors import ProjectBrainError
from .repository import (
    SELECTION_HARNESSES,
    Config,
    check_selection,
    read_text,
)
from .safepath import preflight_file

GLOBAL_DIRECTORY = "projectbrain"
GLOBAL_FILE = "config.toml"
FILE_MODE = 0o600
DIRECTORY_MODE = 0o700

CLI_SOURCE = "cli"
PROJECT_SOURCE = "project"
USER_SOURCE = "user"
DEFAULT_SOURCE = "default"


@dataclass(frozen=True)
class Layer:
    """One precedence layer of curator settings.

    A missing value means the layer does not select that setting.
    """

    harness: str | None = None
    model: str | None = None
    provider: str | None = None

    @classmethod
    def from_config(cls, config: Config) -> Layer:
        return cls(config.harness, config.model, config.provider)


@dataclass(frozen=True)
class UserDefaults:
    """Shared user-level defaults stored in the Project Brain user file."""

    version: int = 1
    harness: str | None = None
    model: str | None = None
    provider: str | None = None

    @classmethod
    def from_layer(cls, layer: Layer) -> UserDefaults:
        return cls(harness=layer.harness, model=layer.model, provider=layer.provider)

    def layer(self) -> Layer:
        return Layer(self.harness, self.model, self.provider)


@dataclass(frozen=True)
class Selection:
    """Effective curator settings with the layer that supplied each value."""

    harness: str | None = None
    model: str | None = None
    provider: str | None = None
    harness_source: str = DEFAULT_SOURCE
    model_source: str = DEFAULT_SOURCE
    provider_source: str = DEFAULT_SOURCE


def global_config_path(home: Path | None = None) -> Path:
    """Resolve the user config path.

    An explicit home is a disposable fake home and ignores the XDG override.
    """
    if home is not None:
        return home.absolute() / ".config" / GLOBAL_DIRECTORY / GLOBAL_FILE
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base).expanduser().absolute() / GLOBAL_DIRECTORY / GLOBAL_FILE


def check_user_defaults(defaults: UserDefaults) -> UserDefaults:
    """Validate the user defaults as a standalone selection."""
    if type(defaults.version) is not int or defaults.version != 1:
        raise ProjectBrainError("unsupported user config version; expected version = 1")
    harness, model, provider = check_selection(defaults.harness, defaults.model, defaults.provider)
    return replace(defaults, harness=harness, model=model, provider=provider)


def load_user_defaults(path: Path) -> UserDefaults | None:
    """Load the user defaults.

    Returns None when no user file exists: absent user config means no shared
    default. An invalid user file is reported, never silently replaced. The
    message names the file so it can be repaired or replaced.
    """
    preflight_file(path)
    if not path.exists():
        return None
    try:
        data = tomllib.loads(read_text(path))
    except (tomllib.TOMLDecodeError, TypeError) as exc:
        raise ProjectBrainError(f"malformed user config {path}: {exc}") from exc
    unknown = set(data) - set(asdict(UserDefaults()))
    if unknown:
        raise ProjectBrainError(
            f"unknown user config fields in {path}: {', '.join(sorted(unknown))}")
    if "version" not in data:
        raise ProjectBrainError(f"user config {path} requires version = 1")
    try:
        return check_user_defaults(UserDefaults(**data))
    except ProjectBrainError as exc:
        raise ProjectBrainError(f"{exc} ({path})") from None


def user_config_text(defaults: UserDefaults) -> str:
    return "".join(
        f"{key} = {json.dumps(value, ensure_ascii=False)}\n"
        for key, value in asdict(defaults).items() if value is not None
    )


def save_user_defaults(path: Path, defaults: UserDefaults) -> None:
    """Write the user defaults atomically with private permissions.

    Cancellation and failure leave the existing bytes untouched: the file is
    replaced only after the new content is complete. The same symlink
    preflight as the project configuration applies.
    """
    defaults = check_user_defaults(defaults)
    preflight_file(path)
    directory = path.parent
    if directory.exists():
        if not directory.is_dir():
            raise ProjectBrainError(f"expected a directory: {directory}")
    else:
        directory.mkdir(parents=True, mode=DIRECTORY_MODE)
    fd, name = tempfile.mkstemp(prefix=".projectbrain-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(user_config_text(defaults))
        os.chmod(name, FILE_MODE)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def stored_harness(layer: Layer) -> str | None:
    """The harness a stored layer selects, if any.

    A stored model without a harness implies OpenCode. That is the version 1
    project configuration semantics, where a bare model is an OpenCode
    `provider/model` value. A stored provider requires an explicit Hermes
    harness and is rejected when it is missing.
    """
    if layer.harness is not None:
        return layer.harness
    return "opencode" if layer.model is not None else None


def resolve_selection(cli: Layer, project: Layer, user: Layer) -> Selection:
    """Resolve the effective curator settings across the precedence layers.

    Explicit CLI flags beat the project file, which beats the user-level
    Project Brain defaults, which beat the harness default. A stored layer
    selects OpenCode when it stores a model without a harness, so a higher
    project model is never hijacked by a lower Hermes harness. A CLI model on
    its own uses the effective harness and is validated against it.

    Harness, provider, and model travel together: a layer that selected a
    different harness than the effective one cannot contribute its provider
    or model, so a lower priority Hermes provider or OpenCode model never
    leaks into another harness choice. A lower layer that selected the same
    harness still contributes its model and provider.
    """
    layers = ((CLI_SOURCE, cli), (PROJECT_SOURCE, project), (USER_SOURCE, user))

    def selects(source: str, layer: Layer) -> str | None:
        return layer.harness if source == CLI_SOURCE else stored_harness(layer)

    harness, harness_source = None, DEFAULT_SOURCE
    for source, layer in layers:
        selected = selects(source, layer)
        if selected is not None:
            if selected not in SELECTION_HARNESSES:
                raise ProjectBrainError("harness must be opencode, hermes, or claude")
            harness, harness_source = selected, source
            break
    model, model_source = None, DEFAULT_SOURCE
    provider, provider_source = None, DEFAULT_SOURCE
    for source, layer in layers:
        selected = selects(source, layer)
        if selected is not None and selected != harness:
            continue
        if model is None and layer.model is not None:
            model, model_source = layer.model, source
        if provider is None and layer.provider is not None:
            provider, provider_source = layer.provider, source
    return Selection(harness, model, provider, harness_source, model_source, provider_source)
