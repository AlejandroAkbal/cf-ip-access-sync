from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any


APP_NAME = "cf-ip-access-sync"
DEFAULT_INTERVAL_SECONDS = 900
MAX_INTERVAL_SECONDS = 86400
VALID_FAMILIES = {"ipv4", "ipv6"}
PROFILE_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


class ConfigError(RuntimeError):
    """Raised when local configuration is missing or invalid."""


@dataclass(slots=True)
class ProfileConfig:
    account_id: str
    profile: str = "default"
    managed_note_marker: str | None = None
    ip_versions: list[str] = field(default_factory=lambda: ["ipv4"])
    interval_seconds: int = DEFAULT_INTERVAL_SECONDS
    cleanup_duplicates: bool = True

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        validate_profile(self.profile)
        if not isinstance(self.account_id, str) or not self.account_id.strip():
            raise ConfigError("account_id is required")
        self.account_id = self.account_id.strip()
        if self.managed_note_marker is None:
            self.managed_note_marker = base_managed_marker(self.profile)
        normalized = []
        for family in self.ip_versions:
            if family not in VALID_FAMILIES:
                raise ConfigError(f"unsupported IP family: {family}")
            if family not in normalized:
                normalized.append(family)
        if not normalized:
            raise ConfigError("at least one IP family must be configured")
        self.ip_versions = normalized
        validate_interval(self.interval_seconds)

    def to_dict(self) -> dict[str, Any]:
        return {
            "account_id": self.account_id,
            "profile": self.profile,
            "managed_note_marker": self.managed_note_marker,
            "ip_versions": list(self.ip_versions),
            "interval_seconds": self.interval_seconds,
            "cleanup_duplicates": self.cleanup_duplicates,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], profile: str | None = None) -> "ProfileConfig":
        merged = dict(data)
        if profile is not None:
            merged["profile"] = profile
        raw_interval = merged.get("interval_seconds", DEFAULT_INTERVAL_SECONDS)
        if isinstance(raw_interval, bool):
            raise ConfigError("interval_seconds must be positive")
        return cls(
            account_id=str(merged.get("account_id", "")),
            profile=str(merged.get("profile", "default")),
            managed_note_marker=merged.get("managed_note_marker"),
            ip_versions=list(merged.get("ip_versions", ["ipv4"])),
            interval_seconds=int(raw_interval),
            cleanup_duplicates=bool(merged.get("cleanup_duplicates", True)),
        )


def validate_profile(profile: str) -> None:
    if not profile or not PROFILE_RE.fullmatch(profile):
        raise ConfigError("profile must contain only letters, numbers, dot, underscore, or dash")


def validate_interval(interval: int) -> int:
    if isinstance(interval, bool) or not isinstance(interval, int) or interval <= 0:
        raise ConfigError("interval_seconds must be positive")
    if interval > MAX_INTERVAL_SECONDS:
        raise ConfigError(f"interval_seconds must be at most {MAX_INTERVAL_SECONDS} (one day)")
    return interval


def base_managed_marker(profile: str) -> str:
    validate_profile(profile)
    return f"{APP_NAME} profile={profile} managed=true"


def managed_marker(profile: str, family: str) -> str:
    if family not in VALID_FAMILIES:
        raise ConfigError(f"unsupported IP family: {family}")
    return f"{base_managed_marker(profile)} family={family}"


def app_support_dir(home: Path | None = None) -> Path:
    root = home if home is not None else Path.home()
    return root / "Library" / "Application Support" / APP_NAME


def config_path(home: Path | None = None) -> Path:
    return app_support_dir(home) / "config.json"


def lock_path(profile: str, home: Path | None = None) -> Path:
    validate_profile(profile)
    return app_support_dir(home) / f"{profile}.lock"


def load_config_file(path: Path | None = None) -> dict[str, Any]:
    selected = path or config_path()
    if not selected.exists():
        raise ConfigError(f"config file not found: {selected}")
    try:
        with selected.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ConfigError(f"invalid config file {selected}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"invalid config file {selected}: expected JSON object")
    return data


def default_profile_name(path: Path | None = None) -> str:
    try:
        data = load_config_file(path)
    except ConfigError:
        return "default"
    profiles = data.get("profiles")
    if isinstance(profiles, dict) and len(profiles) == 1:
        only = next(iter(profiles))
        if isinstance(only, str) and only:
            return only
    profile = data.get("profile")
    return profile if isinstance(profile, str) and profile else "default"


def load_profile_config(profile: str = "default", path: Path | None = None) -> ProfileConfig:
    validate_profile(profile)
    data = load_config_file(path)
    if "profiles" in data:
        profiles = data.get("profiles") or {}
        if not isinstance(profiles, dict) or profile not in profiles:
            raise ConfigError(f"profile not configured: {profile}")
        entry = profiles[profile]
        if not isinstance(entry, dict):
            raise ConfigError(f"invalid profile config: {profile}")
    else:
        if data.get("profile", "default") != profile:
            raise ConfigError(f"profile not configured: {profile}")
        entry = data
    try:
        return ProfileConfig.from_dict(entry, profile=profile)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"invalid profile config {profile}: {exc}") from exc


def write_private_file(path: Path, content: str, *, dir_mode: int | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if dir_mode is not None:
        os.chmod(path.parent, dir_mode)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(content)
        os.chmod(tmp_path, 0o600)
        tmp_path.replace(path)
        return path
    except BaseException:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def save_profile_config(config: ProfileConfig, path: Path | None = None) -> Path:
    config.validate()
    selected = path or config_path()
    data: dict[str, Any]
    if selected.exists():
        try:
            data = load_config_file(selected)
        except (ConfigError, json.JSONDecodeError):
            data = {}
    else:
        data = {}
    profiles = dict(data.get("profiles") or {})
    profiles[config.profile] = config.to_dict()
    content = json.dumps({"profiles": profiles}, indent=2, sort_keys=True) + "\n"
    return write_private_file(selected, content)


def mask_account_id(account_id: str) -> str:
    if len(account_id) <= 10:
        return "*" * len(account_id)
    return f"{account_id[:6]}...{account_id[-4:]}"
