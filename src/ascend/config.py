"""Configuration system for Ascend.

Two-tier config: defaults + user overrides in ~/.ascend/config.yaml.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator


ASCEND_HOME = Path.home() / ".ascend"
CONFIG_PATH = ASCEND_HOME / "config.yaml"
DB_PATH = ASCEND_HOME / "ascend.db"
HISTORY_DIR = ASCEND_HOME / "history"
TRANSCRIPTS_DIR = ASCEND_HOME / "transcripts"
SCHEDULES_DIR = ASCEND_HOME / "schedules"

# Reading repositories: the time limit, in seconds, for one repository's
# history read, and how many repositories are read at the same time.
GIT_LOG_TIMEOUT_SECONDS = 300
GIT_WORKERS = 8

_DEFAULTS = {
    "repos_dir": str(Path.home() / "ascend-data" / "repos"),
    "reports_dir": str(Path.home() / "ascend-data" / "reports"),
    "config_dir": str(Path.home() / "ascend-data" / "config"),
    "anthropic_api_key_env": "ASCEND_ANTHROPIC_API_KEY",
    "model": "claude-sonnet-4-6",
    "default_lookback_hours": 24,
    "linear_team_id": "",
    "slack_channels": [],
    "github_org": "",
    "git_log_timeout_seconds": GIT_LOG_TIMEOUT_SECONDS,
    "git_workers": GIT_WORKERS,
}
# Settings that must be a whole number of at least 1.
_WHOLE_FROM_ONE = ("default_lookback_hours", "git_log_timeout_seconds", "git_workers")


class ConfigError(ValueError):
    """A setting (see ``_WHOLE_FROM_ONE``) with a value that cannot be used."""


class AscendConfig(BaseModel):
    repos_dir: str = _DEFAULTS["repos_dir"]
    reports_dir: str = _DEFAULTS["reports_dir"]
    config_dir: str = _DEFAULTS["config_dir"]
    anthropic_api_key_env: str = "ASCEND_ANTHROPIC_API_KEY"
    model: str = _DEFAULTS["model"]
    default_lookback_hours: int = Field(
        default=_DEFAULTS["default_lookback_hours"], ge=1,
    )
    linear_team_id: str = _DEFAULTS["linear_team_id"]
    linear_api_key_env: str = "LINEAR_API_KEY"
    linear_team_ids: list[str] = []
    slack_channels: list[str] = []
    slack_bot_token_env: str = "SLACK_BOT_TOKEN"
    github_org: str = ""
    manager_name: Optional[str] = None
    # IANA time zone name (e.g. America/Chicago) that snapshot days are cut in.
    # Empty means the machine's local zone.
    timezone: str = ""
    # Time limit, in whole seconds, for one repository's history read (git log).
    git_log_timeout_seconds: int = Field(
        default=_DEFAULTS["git_log_timeout_seconds"], ge=1, strict=True,
    )
    # How many repositories are fetched, and have their history read, at once.
    git_workers: int = Field(default=_DEFAULTS["git_workers"], ge=1, strict=True)

    @field_validator("linear_team_id")
    @classmethod
    def _strip_linear_team_id(cls, value: str) -> str:
        return value.strip()

    @field_validator("linear_team_ids", "slack_channels")
    @classmethod
    def _clean_sync_targets(cls, values: list[str]) -> list[str]:
        return [target for target in map(str.strip, values) if target]


def _stored(path: Path) -> dict:
    """The values written in the config file (none when there is no file)."""
    if not path.exists():
        return {}
    with open(path) as f:
        raw = yaml.safe_load(f) or {}
    return {k: v for k, v in raw.items() if v is not None}


def _checked(data: dict, path: Path) -> AscendConfig:
    """Build the config; report out-of-range integers in one line.

    Any other key that fails validation raises as it always has.
    """
    try:
        return AscendConfig(**data)
    except ValidationError as exc:
        for error in exc.errors():
            if not error["loc"] or error["loc"][0] not in _WHOLE_FROM_ONE:
                continue
            key = error["loc"][0]
            # Keep the original validation error for non-integer lookback values.
            if key == "default_lookback_hours" and error["type"] != "greater_than_equal":
                continue
            raise ConfigError(
                f"config key {key} must be a whole number of 1 or more, got "
                f"{error.get('input')!r}; fix it with `ascend config set {key} N` "
                f"or in {path}"
            ) from exc
        raise


def load_config(config_path: Optional[Path] = None) -> AscendConfig:
    """Load config from YAML, falling back to defaults."""
    path = config_path or CONFIG_PATH
    return _checked(_stored(path), path)


def save_config(cfg: AscendConfig, config_path: Optional[Path] = None) -> None:
    """Save config to YAML."""
    path = config_path or CONFIG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        yaml.dump(cfg.model_dump(), f, default_flow_style=False, sort_keys=False)


def get_config_value(key: str, cfg: Optional[AscendConfig] = None) -> str:
    """Get a single config value by key."""
    if cfg is None:
        cfg = load_config()
    data = cfg.model_dump()
    if key not in data:
        raise KeyError(f"Unknown config key: {key}")
    return str(data[key])


def set_config_value(key: str, value: str, config_path: Optional[Path] = None) -> AscendConfig:
    """Set a single config value and save.

    The new value is checked before anything is written, so a value that
    cannot be used leaves the file as it was. Setting a key replaces a bad
    value stored for that same key.
    """
    if key not in AscendConfig.model_fields:
        raise KeyError(f"Unknown config key: {key}")

    # Coerce types
    current = AscendConfig.model_fields[key].default
    coerced: str | int | list[str] = value
    if isinstance(current, int):
        try:
            coerced = int(value)
        except ValueError as exc:
            if key == "default_lookback_hours":
                raise ValueError(f"config key {key} must be a whole number, got {value!r}") from exc
            if key not in _WHOLE_FROM_ONE:
                raise
            # Left as text: the check below reports it in one line.
    elif isinstance(current, list):
        coerced = value.split(",")

    path = config_path or CONFIG_PATH
    cfg = _checked({**_stored(path), key: coerced}, path)
    save_config(cfg, path)
    return cfg
