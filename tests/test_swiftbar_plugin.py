from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import stat
import subprocess


PLUGIN_PATH = Path(__file__).resolve().parents[1] / "integrations" / "swiftbar" / "cf-ip-access-sync.1m.sh"
EXAMPLE_IP = "203.0.113.10"
EXAMPLE_OLD_IP = "192.0.2.30"


def _write_fake_bin(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "fake-cf-ip-access-sync"
    script.write_text(body, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def _run_plugin(tmp_path: Path, *, fake_bin: Path | None, profile: str | None = "work") -> subprocess.CompletedProcess[str]:
    env = {
        "HOME": str(tmp_path),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    }
    if profile is not None:
        env["CF_IP_SYNC_PROFILE"] = profile
    if fake_bin is not None:
        env["CF_IP_SYNC_BIN"] = str(fake_bin)
    return subprocess.run(
        [str(PLUGIN_PATH)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_swiftbar_plugin_renders_ok_state_and_sync_now_action(tmp_path):
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    payload = {
        "profile": "work",
        "health": "ok",
        "reason": "synced and fresh",
        "current_ip": EXAMPLE_IP,
        "cloudflare_ip": EXAMPLE_IP,
        "ip_matches": True,
        "last_success_at": now,
        "stale_after_seconds": 660,
        "last_error": None,
        "cloudflare_error": None,
    }
    fake_bin = _write_fake_bin(tmp_path, f"#!/usr/bin/env bash\ncat <<'JSON'\n{json.dumps(payload)}\nJSON\n")

    result = _run_plugin(tmp_path, fake_bin=fake_bin)

    assert result.returncode == 0
    lines = result.stdout.splitlines()
    assert lines[0] == "CF OK | sfimage=checkmark.shield.fill sfcolor=green color=green"
    assert "Status: OK | color=green" in lines
    assert f"Current IP: {EXAMPLE_IP}" in lines
    assert f"Cloudflare IP: {EXAMPLE_IP} (matches)" in lines
    assert any(line.startswith("Last Success:") and now in line for line in lines)
    assert any(
        line.startswith("Sync Now |") and f"shell='{fake_bin}'" in line and "param1=sync" in line and "refresh=true" in line
        for line in lines
    )


def test_swiftbar_plugin_turns_red_when_timestamp_is_stale(tmp_path):
    old = (datetime.now(timezone.utc) - timedelta(seconds=1200)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    payload = {
        "profile": "work",
        "health": "ok",
        "reason": "synced and fresh",
        "current_ip": EXAMPLE_IP,
        "cloudflare_ip": EXAMPLE_IP,
        "ip_matches": True,
        "last_success_at": old,
        "stale_after_seconds": 660,
        "last_error": None,
        "cloudflare_error": None,
    }
    fake_bin = _write_fake_bin(tmp_path, f"#!/usr/bin/env bash\ncat <<'JSON'\n{json.dumps(payload)}\nJSON\n")

    result = _run_plugin(tmp_path, fake_bin=fake_bin)

    assert result.returncode == 0
    lines = result.stdout.splitlines()
    assert lines[0] == "CF STALE | sfimage=exclamationmark.shield.fill sfcolor=red color=red"
    assert any(line.startswith("Status: STALE") and "color=red" in line for line in lines)


def test_swiftbar_plugin_turns_red_when_cli_fails_to_spawn_and_reads_local_state(tmp_path):
    app_support = tmp_path / "Library" / "Application Support" / "cf-ip-access-sync"
    app_support.mkdir(parents=True)
    old = (datetime.now(timezone.utc) - timedelta(hours=3)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    (app_support / "work.state.json").write_text(
        json.dumps({"profile": "work", "last_success_at": old, "last_result": "ok"}),
        encoding="utf-8",
    )
    broken_bin = _write_fake_bin(tmp_path, "#!/nonexistent/python3.14\nprint('unreachable')\n")

    result = _run_plugin(tmp_path, fake_bin=broken_bin)

    assert result.returncode == 0
    lines = result.stdout.splitlines()
    assert lines[0] == "CF FAIL | sfimage=xmark.shield.fill sfcolor=red color=red"
    assert any(line.startswith("Status: FAILED") and "color=red" in line for line in lines)
    assert any(line.startswith("Last Success:") and old in line for line in lines)


def test_swiftbar_plugin_autodetects_single_profile_from_config(tmp_path):
    app_support = tmp_path / "Library" / "Application Support" / "cf-ip-access-sync"
    app_support.mkdir(parents=True)
    (app_support / "config.json").write_text(
        json.dumps({"profiles": {"mobile": {"account_id": "abc123def456", "interval_seconds": 300}}}),
        encoding="utf-8",
    )
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    fake_bin = _write_fake_bin(
        tmp_path,
        f"""#!/usr/bin/env bash
profile=""
while [[ $# -gt 0 ]]; do
  if [[ "$1" == "--profile" ]]; then profile="$2"; shift 2; else shift; fi
done
printf '{{"profile":"%s","health":"ok","reason":"synced and fresh","current_ip":"{EXAMPLE_IP}","cloudflare_ip":"{EXAMPLE_IP}","ip_matches":true,"last_success_at":"{now}","stale_after_seconds":660}}\\n' "$profile"
""",
    )

    result = _run_plugin(tmp_path, fake_bin=fake_bin, profile=None)

    assert result.returncode == 0
    assert "Profile: mobile" in result.stdout.splitlines()
    assert result.stdout.splitlines()[0] == "CF OK | sfimage=checkmark.shield.fill sfcolor=green color=green"


def test_swiftbar_plugin_renders_failed_state_with_ip_mismatch(tmp_path):
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    payload = {
        "profile": "work",
        "health": "failed",
        "reason": "Cloudflare rule for ipv4 does not match current IP",
        "current_ip": EXAMPLE_IP,
        "cloudflare_ip": EXAMPLE_OLD_IP,
        "ip_matches": False,
        "last_success_at": now,
        "stale_after_seconds": 660,
        "last_error": "Cloudflare HTTP 401",
    }
    fake_bin = _write_fake_bin(tmp_path, f"#!/usr/bin/env bash\ncat <<'JSON'\n{json.dumps(payload)}\nJSON\n")

    result = _run_plugin(tmp_path, fake_bin=fake_bin)

    assert result.returncode == 0
    lines = result.stdout.splitlines()
    assert lines[0] == "CF FAIL | sfimage=xmark.shield.fill sfcolor=red color=red"
    assert f"Cloudflare IP: {EXAMPLE_OLD_IP} (mismatch)" in lines
    assert "Last Error: Cloudflare HTTP 401 | color=red" in lines
