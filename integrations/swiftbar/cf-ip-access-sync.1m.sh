#!/usr/bin/env bash
# <xbar.title>Cloudflare IP Access Sync</xbar.title>
# <xbar.version>v1.0</xbar.version>
# <xbar.desc>Shows cf-ip-access-sync health, current IP, Cloudflare rule IP, and last sync time.</xbar.desc>
# <swiftbar.hideAbout>true</swiftbar.hideAbout>
# <swiftbar.hideRunInTerminal>true</swiftbar.hideRunInTerminal>
# <swiftbar.hideLastUpdated>false</swiftbar.hideLastUpdated>
# <swiftbar.hideDisablePlugin>true</swiftbar.hideDisablePlugin>
# <swiftbar.hideSwiftBar>false</swiftbar.hideSwiftBar>

set -u

export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"

if [[ -x /usr/bin/python3 ]]; then
  SYS_PYTHON="/usr/bin/python3"
else
  SYS_PYTHON="$(command -v python3 || true)"
fi

if [[ -z "$SYS_PYTHON" ]]; then
  echo "CF FAIL | sfimage=xmark.shield.fill sfcolor=red color=red"
  echo "---"
  echo "Status: FAILED (python3 not found) | color=red"
  exit 0
fi

APP_SUPPORT="$HOME/Library/Application Support/cf-ip-access-sync"
LOGS_DIR="$HOME/Library/Logs/cf-ip-access-sync"

resolve_profile() {
  if [[ -n "${CF_IP_SYNC_PROFILE:-}" ]]; then
    printf '%s' "$CF_IP_SYNC_PROFILE"
    return
  fi
  "$SYS_PYTHON" - "$APP_SUPPORT/config.json" <<'PY'
import json, sys
from pathlib import Path

path = Path(sys.argv[1])
profile = "default"
try:
    data = json.loads(path.read_text(encoding="utf-8"))
    profiles = data.get("profiles")
    if isinstance(profiles, dict) and len(profiles) == 1:
        profile = next(iter(profiles.keys()))
    elif isinstance(data.get("profile"), str) and data["profile"]:
        profile = data["profile"]
except Exception:
    pass
print(profile, end="")
PY
}

resolve_bin() {
  local profile="$1"
  if [[ -n "${CF_IP_SYNC_BIN:-}" ]]; then
    printf '%s' "$CF_IP_SYNC_BIN"
    return
  fi
  if [[ -x "$HOME/.local/bin/cf-ip-access-sync" ]]; then
    printf '%s' "$HOME/.local/bin/cf-ip-access-sync"
    return
  fi
  local found
  found="$(command -v cf-ip-access-sync 2>/dev/null || true)"
  if [[ -n "$found" ]]; then
    printf '%s' "$found"
    return
  fi
  "$SYS_PYTHON" - "$HOME/Library/LaunchAgents/com.cf-ip-access-sync.${profile}.plist" <<'PY'
import plistlib, sys
from pathlib import Path

path = Path(sys.argv[1])
try:
    with path.open("rb") as fh:
        plist = plistlib.load(fh)
    args = plist.get("ProgramArguments") or []
    if args:
        print(str(args[0]), end="")
except Exception:
    pass
PY
}

PROFILE="$(resolve_profile)"
BIN="$(resolve_bin "$PROFILE")"

STATUS_JSON=""
STATUS_ERR=""
STATUS_RC=127

ERR_FILE=""
trap 'rm -f "${ERR_FILE:-}"' EXIT

if [[ -n "$BIN" ]]; then
  CMD=("$BIN" status --profile "$PROFILE" --json)
  if [[ -n "${CF_IP_SYNC_STALE_AFTER:-}" ]]; then
    CMD+=(--stale-after "$CF_IP_SYNC_STALE_AFTER")
  fi
  ERR_FILE="$(mktemp)"
  STATUS_JSON="$("${CMD[@]}" 2>"$ERR_FILE")"
  STATUS_RC=$?
  STATUS_ERR="$(cat "$ERR_FILE" 2>/dev/null || true)"
else
  STATUS_ERR="cf-ip-access-sync executable not found"
fi

"$SYS_PYTHON" - "$PROFILE" "$BIN" "$STATUS_RC" "$APP_SUPPORT" "$LOGS_DIR" "${CF_IP_SYNC_STALE_AFTER:-}" <<'PY' "$STATUS_JSON" "$STATUS_ERR"
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Optional

profile = sys.argv[1]
bin_path = sys.argv[2]
rc = int(sys.argv[3])
app_support = Path(sys.argv[4])
logs_dir = Path(sys.argv[5])
stale_override = sys.argv[6]
raw_stdout = sys.argv[7]
raw_stderr = sys.argv[8].strip()


def sanitize(text: str) -> str:
    return " ".join(text.replace("|", "/").split())


def parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def human_age(seconds: Optional[int]) -> str:
    if seconds is None:
        return "never"
    if seconds < 60:
        return f"{seconds}s ago"
    minutes, rem = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {rem}s ago" if rem else f"{minutes}m ago"
    hours, rem_m = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {rem_m}m ago" if rem_m else f"{hours}h ago"
    days, rem_h = divmod(hours, 24)
    return f"{days}d {rem_h}h ago" if rem_h else f"{days}d ago"


def load_json_file(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def resolve_stale_limit(payload: dict, cfg: dict) -> int:
    if stale_override:
        try:
            val = int(stale_override)
            if val > 0:
                return val
        except ValueError:
            pass
    val = payload.get("stale_after_seconds")
    if isinstance(val, int) and val > 0:
        return val
    profiles = cfg.get("profiles") if isinstance(cfg.get("profiles"), dict) else {}
    prof_cfg = profiles.get(profile) if isinstance(profiles.get(profile), dict) else cfg
    interval = prof_cfg.get("interval_seconds", 900)
    try:
        return int(interval) * 2 + 60
    except (TypeError, ValueError):
        return 1860


payload = {}
if raw_stdout.strip():
    try:
        parsed = json.loads(raw_stdout)
        if isinstance(parsed, dict):
            payload = parsed
    except json.JSONDecodeError:
        payload = {}

local_state = load_json_file(app_support / f"{profile}.state.json")
local_cfg = load_json_file(app_support / "config.json")
now = datetime.now(timezone.utc)
stale_limit = resolve_stale_limit(payload, local_cfg)

if payload and rc == 0:
    health = str(payload.get("health") or "failed")
    reason = str(payload.get("reason") or "")
    current_ip = payload.get("current_ip")
    cloudflare_ip = payload.get("cloudflare_ip")
    ip_matches = bool(payload.get("ip_matches"))
    last_success_at = payload.get("last_success_at") or local_state.get("last_success_at")
    last_error = payload.get("last_error") or payload.get("cloudflare_error")
else:
    health = "failed"
    detail = raw_stderr or payload.get("reason") or payload.get("error") or f"status exited with code {rc}"
    reason = f"CLI check failed (exit {rc}): {detail}"
    current_ip = payload.get("current_ip")
    cloudflare_ip = payload.get("cloudflare_ip")
    ip_matches = False
    last_success_at = payload.get("last_success_at") or local_state.get("last_success_at")
    last_error = payload.get("last_error") or local_state.get("last_error")

# Independent staleness check using the wall clock and local state timestamp.
last_dt = parse_iso(last_success_at)
age_seconds = max(0, int((now - last_dt).total_seconds())) if last_dt is not None else None
if health == "ok":
    if age_seconds is None:
        health = "stale"
        reason = "no recorded successful sync yet"
    elif age_seconds > stale_limit:
        health = "stale"
        reason = f"last sync was {age_seconds}s ago (limit {stale_limit}s)"

if health == "ok":
    print("CF OK | sfimage=checkmark.shield.fill sfcolor=green color=green")
    status_line = "Status: OK | color=green"
elif health == "stale":
    print("CF STALE | sfimage=exclamationmark.shield.fill sfcolor=red color=red")
    status_line = f"Status: STALE - {sanitize(reason)} | color=red"
else:
    print("CF FAIL | sfimage=xmark.shield.fill sfcolor=red color=red")
    status_line = f"Status: FAILED - {sanitize(reason)} | color=red"

print("---")
print(status_line)
print(f"Profile: {sanitize(profile)}")
print(f"Current IP: {sanitize(str(current_ip)) if current_ip else 'unavailable'}")
if cloudflare_ip:
    match_note = "matches" if ip_matches else "mismatch"
    print(f"Cloudflare IP: {sanitize(str(cloudflare_ip))} ({match_note})")
else:
    print("Cloudflare IP: none")
if last_success_at:
    print(f"Last Success: {human_age(age_seconds)} ({sanitize(str(last_success_at))})")
else:
    print("Last Success: never")
if last_error:
    print(f"Last Error: {sanitize(str(last_error))[:120]} | color=red")

print("---")
if bin_path:
    escaped_bin = bin_path.replace("'", "\\'")
    print(
        f"Sync Now | sfimage=arrow.clockwise shell='{escaped_bin}' "
        f"param1=sync param2=--profile param3={sanitize(profile)} terminal=false refresh=true"
    )
print("Refresh Status | sfimage=arrow.triangle.2.circlepath refresh=true")
escaped_logs = str(logs_dir).replace("'", "\\'")
print(f"Open Logs | sfimage=doc.text shell=/usr/bin/open param1='{escaped_logs}' terminal=false")
PY
