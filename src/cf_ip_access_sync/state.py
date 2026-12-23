from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Iterable

from .config import app_support_dir, validate_profile, write_private_file
from .sync import SyncResult


def state_path(profile: str, home: Path | None = None) -> Path:
    validate_profile(profile)
    return app_support_dir(home) / f"{profile}.state.json"


def format_iso_utc(now: datetime | None = None) -> str:
    timestamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    return timestamp.isoformat().replace("+00:00", "Z")


def parse_iso_utc(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def default_stale_after_seconds(interval_seconds: int) -> int:
    return int(interval_seconds) * 2 + 60


@dataclass(slots=True)
class SyncState:
    profile: str
    last_attempt_at: str | None = None
    last_success_at: str | None = None
    last_result: str | None = None
    last_error: str | None = None
    families: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "last_attempt_at": self.last_attempt_at,
            "last_success_at": self.last_success_at,
            "last_result": self.last_result,
            "last_error": self.last_error,
            "families": dict(self.families),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], profile: str) -> "SyncState | None":
        raw_profile = data.get("profile")
        if raw_profile is not None and not isinstance(raw_profile, str):
            return None
        for key in ("last_attempt_at", "last_success_at", "last_result", "last_error"):
            value = data.get(key)
            if value is not None and not isinstance(value, str):
                return None
        raw_families = data.get("families")
        families: dict[str, dict[str, Any]] = {}
        if raw_families is not None:
            if not isinstance(raw_families, dict):
                return None
            for family, info in raw_families.items():
                if not isinstance(family, str) or not isinstance(info, dict):
                    return None
                for field_name in ("current_ip", "action", "rule_id", "detail"):
                    val = info.get(field_name)
                    if val is not None and not isinstance(val, str):
                        return None
                families[family] = dict(info)
        return cls(
            profile=raw_profile or profile,
            last_attempt_at=data.get("last_attempt_at"),
            last_success_at=data.get("last_success_at"),
            last_result=data.get("last_result"),
            last_error=data.get("last_error"),
            families=families,
        )


def load_sync_state(profile: str, home: Path | None = None) -> SyncState | None:
    path = state_path(profile, home)
    if not path.exists():
        return None
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return SyncState.from_dict(data, profile=profile)


def save_sync_state(state: SyncState, home: Path | None = None) -> Path:
    content = json.dumps(state.to_dict(), indent=2, sort_keys=True) + "\n"
    return write_private_file(state_path(state.profile, home), content)


def record_sync_success(
    profile: str,
    results: Iterable[SyncResult],
    *,
    now: datetime | None = None,
    home: Path | None = None,
) -> SyncState:
    timestamp = format_iso_utc(now)
    families: dict[str, dict[str, Any]] = {}
    for result in results:
        if result.action == "duplicate_deleted":
            continue
        families[result.family] = {
            "current_ip": result.current_ip,
            "action": result.action,
            "rule_id": result.rule_id,
            "detail": result.detail or None,
        }
    state = SyncState(
        profile=profile,
        last_attempt_at=timestamp,
        last_success_at=timestamp,
        last_result="ok",
        last_error=None,
        families=families,
    )
    save_sync_state(state, home=home)
    return state


def record_sync_failure(
    profile: str,
    error: str,
    *,
    now: datetime | None = None,
    home: Path | None = None,
) -> SyncState:
    previous = load_sync_state(profile, home=home)
    timestamp = format_iso_utc(now)
    state = SyncState(
        profile=profile,
        last_attempt_at=timestamp,
        last_success_at=previous.last_success_at if previous else None,
        last_result="error",
        last_error=error,
        families=dict(previous.families) if previous else {},
    )
    save_sync_state(state, home=home)
    return state


def evaluate_health(
    *,
    state: SyncState | None,
    configured_families: list[str],
    families_status: dict[str, dict[str, Any]],
    token_source: str,
    cloudflare_error: str | None,
    stale_after_seconds: int,
    live: bool = True,
    now: datetime | None = None,
) -> tuple[str, str, int | None]:
    current_time = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    last_success = parse_iso_utc(state.last_success_at if state else None)
    delta_seconds = (current_time - last_success).total_seconds() if last_success is not None else None
    age_seconds = int(delta_seconds) if delta_seconds is not None else None

    if token_source == "missing":
        return "failed", "Cloudflare token missing", age_seconds
    if token_source == "error" or cloudflare_error:
        return "failed", cloudflare_error or "Cloudflare check failed", age_seconds

    if live:
        for family in configured_families:
            family_info = families_status.get(family) or {}
            if not family_info.get("current_ip"):
                return "failed", f"could not detect public {family} address", age_seconds
            if not family_info.get("covered"):
                return "failed", f"Cloudflare rule for {family} does not match current IP", age_seconds

    if state is not None and state.last_result == "error":
        return "failed", state.last_error or "last sync failed", age_seconds

    if delta_seconds is None:
        return "stale", "no recorded successful sync yet", None
    if delta_seconds < 0:
        ahead = max(1, int(-delta_seconds))
        return "stale", f"last sync timestamp is in the future ({ahead}s ahead)", -ahead
    if age_seconds is not None and age_seconds > stale_after_seconds:
        return "stale", f"last sync was {age_seconds}s ago (limit {stale_after_seconds}s)", age_seconds

    return "ok", "synced and fresh", age_seconds
