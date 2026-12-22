#!/usr/bin/env bash
# <xbar.title>Cloudflare IP Access Sync</xbar.title>
# <xbar.version>v2.0</xbar.version>
# <xbar.desc>Shows cf-ip-access-sync health from local state without network or Keychain calls.</xbar.desc>
# <swiftbar.hideAbout>true</swiftbar.hideAbout>
# <swiftbar.hideRunInTerminal>true</swiftbar.hideRunInTerminal>
# <swiftbar.hideLastUpdated>true</swiftbar.hideLastUpdated>
# <swiftbar.hideDisablePlugin>true</swiftbar.hideDisablePlugin>
# <swiftbar.hideSwiftBar>false</swiftbar.hideSwiftBar>

set -u
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"

SYS_PYTHON="/usr/bin/python3"
[[ -x "$SYS_PYTHON" ]] || SYS_PYTHON="$(command -v python3 || true)"
if [[ -z "$SYS_PYTHON" ]]; then
  printf '| sfimage=xmark.shield.fill sfcolor=red\n---\nCloudflare IP Sync — Failed | sfimage=xmark.octagon.fill sfcolor=red color=red\nReason: python3 not found\n'
  exit 0
fi

exec "$SYS_PYTHON" - <<'PY'
from __future__ import annotations

from datetime import datetime, timezone
import json, os, plistlib, shutil, subprocess
from pathlib import Path
from typing import Optional

HOME = Path.home()
APP_SUPPORT = HOME / "Library" / "Application Support" / "cf-ip-access-sync"
LOGS_DIR = HOME / "Library" / "Logs" / "cf-ip-access-sync"
HEADERS = {
    "ok": ("| sfimage=checkmark.shield", "Cloudflare IP Sync — OK | sfimage=checkmark.circle"),
    "stale": ("| sfimage=exclamationmark.shield.fill sfcolor=orange", "Cloudflare IP Sync — Stale | sfimage=exclamationmark.triangle.fill sfcolor=orange color=orange"),
    "failed": ("| sfimage=xmark.shield.fill sfcolor=red", "Cloudflare IP Sync — Failed | sfimage=xmark.octagon.fill sfcolor=red color=red"),
}


def sanitize(text: str) -> str:
    return " ".join(text.replace("|", "/").split())


def load_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def human_age(seconds: Optional[int]) -> str:
    if seconds is None:
        return "never"
    if seconds < 60:
        return f"{seconds}s ago"
    for unit, size, sub_unit, sub_size in (("d", 86400, "h", 3600), ("h", 3600, "m", 60), ("m", 60, "s", 1)):
        if seconds >= size:
            major, rem = divmod(seconds, size)
            minor = rem // sub_size
            return f"{major}{unit} {minor}{sub_unit} ago" if minor else f"{major}{unit} ago"
    return f"{seconds}s ago"


def resolve_profile(cfg: dict) -> str:
    if os.environ.get("CF_IP_SYNC_PROFILE"):
        return os.environ["CF_IP_SYNC_PROFILE"]
    profiles = cfg.get("profiles")
    if isinstance(profiles, dict) and len(profiles) == 1:
        return next(iter(profiles))
    return cfg["profile"] if isinstance(cfg.get("profile"), str) and cfg["profile"] else "default"


def resolve_bin(profile: str) -> str:
    if os.environ.get("CF_IP_SYNC_BIN"):
        return os.environ["CF_IP_SYNC_BIN"]
    local_bin = HOME / ".local" / "bin" / "cf-ip-access-sync"
    if os.access(local_bin, os.X_OK):
        return str(local_bin)
    if found := shutil.which("cf-ip-access-sync"):
        return found
    plist = HOME / "Library" / "LaunchAgents" / f"com.cf-ip-access-sync.{profile}.plist"
    try:
        with plist.open("rb") as fh:
            args = (plistlib.load(fh) or {}).get("ProgramArguments") or []
        return str(args[0]) if args else ""
    except Exception:
        return ""


def resolve_stale_limit(payload: dict, cfg: dict, profile: str) -> int:
    for candidate in (os.environ.get("CF_IP_SYNC_STALE_AFTER"), payload.get("stale_after_seconds")):
        try:
            if int(candidate) > 0:
                return int(candidate)
        except (TypeError, ValueError):
            pass
    profiles = cfg.get("profiles") if isinstance(cfg.get("profiles"), dict) else {}
    prof_cfg = profiles.get(profile) if isinstance(profiles.get(profile), dict) else cfg
    try:
        return int(prof_cfg.get("interval_seconds", 900)) * 2 + 60
    except (TypeError, ValueError):
        return 1860


local_cfg = load_json(APP_SUPPORT / "config.json")
profile = resolve_profile(local_cfg)
bin_path = resolve_bin(profile)
local_state = load_json(APP_SUPPORT / f"{profile}.state.json")

payload: dict = {}
rc, err = 127, ""
if bin_path:
    cmd = [bin_path, "status", "--profile", profile, "--local", "--json"]
    if os.environ.get("CF_IP_SYNC_STALE_AFTER"):
        cmd.extend(["--stale-after", os.environ["CF_IP_SYNC_STALE_AFTER"]])
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=False)
        rc, err = proc.returncode, proc.stderr.strip()
        parsed = json.loads(proc.stdout) if proc.stdout.strip() else {}
        payload = parsed if isinstance(parsed, dict) else {}
    except (OSError, subprocess.TimeoutExpired) as exc:
        err = str(exc)
    except json.JSONDecodeError:
        err = err or "invalid JSON from status command"
else:
    err = "cf-ip-access-sync executable not found"

if payload and rc == 0:
    health, reason = str(payload.get("health") or "failed"), str(payload.get("reason") or "")
else:
    health = "failed"
    reason = str(payload.get("reason") or payload.get("error") or err or f"status exited with code {rc}")

families = local_state.get("families") if isinstance(local_state.get("families"), dict) else {}
fallback_ip = next((v.get("current_ip") for v in families.values() if isinstance(v, dict) and v.get("current_ip")), None)
current_ip = payload.get("current_ip") or fallback_ip
cloudflare_ip = payload.get("cloudflare_ip")
last_success_at = payload.get("last_success_at") or local_state.get("last_success_at")
last_error = payload.get("last_error") or payload.get("cloudflare_error") or local_state.get("last_error")

last_dt = parse_iso(last_success_at)
age = max(0, int((datetime.now(timezone.utc) - last_dt).total_seconds())) if last_dt is not None else None
stale_limit = resolve_stale_limit(payload, local_cfg, profile)
if health == "ok" and age is None:
    health, reason = "stale", "no recorded successful sync yet"
elif health == "ok" and age is not None and age > stale_limit:
    health, reason = "stale", f"last sync was {age}s ago (limit {stale_limit}s)"

bar, status_line = HEADERS.get(health, HEADERS["failed"])
print(f"{bar}\n---\n{status_line}")
if health != "ok" and reason:
    print(f"Reason: {sanitize(reason)}")
print(f"Profile: {sanitize(profile)}")
print(f"IP: {sanitize(str(current_ip))}" if current_ip else "IP: unknown")
if cloudflare_ip and payload.get("ip_matches") is False:
    print(f"Cloudflare IP: {sanitize(str(cloudflare_ip))} (mismatch) | color=red")
print(f"Last sync: {human_age(age)}")
if last_error and sanitize(str(last_error)) != sanitize(reason):
    print(f"Error: {sanitize(str(last_error))[:120]} | color=red")

print("---")
if bin_path:
    eb, sp = bin_path.replace("'", "\\'"), sanitize(profile)
    print(f"Sync Now | sfimage=arrow.clockwise shell='{eb}' param1=sync param2=--profile param3={sp} terminal=false refresh=true")
    print(f"Check Live Status | sfimage=network shell='{eb}' param1=status param2=--profile param3={sp} terminal=true")
print("Refresh | sfimage=arrow.triangle.2.circlepath refresh=true")
print(f"Open Logs | sfimage=doc.text shell=/usr/bin/open param1='{str(LOGS_DIR).replace(chr(39), chr(92) + chr(39))}' terminal=false")
PY
