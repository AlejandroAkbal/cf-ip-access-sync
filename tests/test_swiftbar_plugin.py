from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import stat
import subprocess
import sys


REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_PATH = REPO_ROOT / "integrations" / "swiftbar" / "cf-ip-access-sync.1m.sh"
EXAMPLE_IP = "203.0.113.10"
EXAMPLE_OLD_IP = "192.0.2.30"


def _write_fake_bin(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "fake-cf-ip-access-sync"
    script.write_text(body, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def _write_real_cli_wrapper(tmp_path: Path) -> Path:
    return _write_fake_bin(
        tmp_path,
        f"#!/usr/bin/env bash\nPYTHONPATH='{REPO_ROOT / 'src'}' exec '{sys.executable}' -m cf_ip_access_sync \"$@\"\n",
    )


def _run_plugin(
    tmp_path: Path,
    *,
    fake_bin: Path | None,
    profile: str | None = "work",
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {
        "HOME": str(tmp_path),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    }
    if profile is not None:
        env["CF_IP_SYNC_PROFILE"] = profile
    if fake_bin is not None:
        env["CF_IP_SYNC_BIN"] = str(fake_bin)
    if extra_env:
        env.update(extra_env)
    return subprocess.run([str(PLUGIN_PATH)], env=env, capture_output=True, text=True, check=False)


def test_swiftbar_plugin_renders_clean_monochrome_icon_when_ok_and_passes_local(tmp_path):
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    args_file = tmp_path / "args.txt"
    payload = {
        "profile": "work",
        "mode": "local",
        "health": "ok",
        "reason": "synced and fresh",
        "current_ip": EXAMPLE_IP,
        "cloudflare_ip": EXAMPLE_IP,
        "ip_matches": None,
        "last_success_at": now,
        "stale_after_seconds": 660,
        "last_error": None,
        "cloudflare_error": None,
    }
    fake_bin = _write_fake_bin(
        tmp_path,
        f"#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" > '{args_file}'\ncat <<'JSON'\n{json.dumps(payload)}\nJSON\n",
    )

    result = _run_plugin(tmp_path, fake_bin=fake_bin)

    assert result.returncode == 0
    assert "--local" in args_file.read_text(encoding="utf-8")
    lines = result.stdout.splitlines()
    assert lines[0] == "| sfimage=checkmark.shield"
    assert "Cloudflare IP Sync — OK | sfimage=checkmark.circle" in lines
    assert f"IP: {EXAMPLE_IP}" in lines
    assert any(line.startswith("Last sync:") for line in lines)
    assert any(
        line.startswith("Sync Now |") and f"shell='{fake_bin}'" in line and "param1=sync" in line and "refresh=true" in line
        for line in lines
    )
    assert any(
        line.startswith("Check Live Status |") and "param1=status" in line and "terminal=true" in line
        for line in lines
    )


def test_swiftbar_plugin_shows_orange_icon_when_timestamp_is_stale(tmp_path):
    old = (datetime.now(timezone.utc) - timedelta(seconds=1200)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    payload = {
        "profile": "work",
        "health": "ok",
        "reason": "synced and fresh",
        "current_ip": EXAMPLE_IP,
        "last_success_at": old,
        "stale_after_seconds": 660,
    }
    fake_bin = _write_fake_bin(tmp_path, f"#!/usr/bin/env bash\ncat <<'JSON'\n{json.dumps(payload)}\nJSON\n")

    result = _run_plugin(tmp_path, fake_bin=fake_bin)

    assert result.returncode == 0
    lines = result.stdout.splitlines()
    assert lines[0] == "| sfimage=exclamationmark.shield.fill sfcolor=orange"
    assert any("Cloudflare IP Sync — Stale" in line and "color=orange" in line for line in lines)


def test_swiftbar_plugin_shows_red_icon_on_missing_or_broken_binary(tmp_path):
    app_support = tmp_path / "Library" / "Application Support" / "cf-ip-access-sync"
    app_support.mkdir(parents=True)
    old = (datetime.now(timezone.utc) - timedelta(hours=3)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    (app_support / "work.state.json").write_text(
        json.dumps({"profile": "work", "last_success_at": old, "last_result": "ok", "families": {"ipv4": {"current_ip": EXAMPLE_IP}}}),
        encoding="utf-8",
    )

    # Missing binary
    missing_res = _run_plugin(tmp_path, fake_bin=None, extra_env={"PATH": "/usr/bin:/bin"})
    assert missing_res.returncode == 0
    assert missing_res.stdout.splitlines()[0] == "| sfimage=xmark.shield.fill sfcolor=red"
    assert any("executable not found" in line for line in missing_res.stdout.splitlines())
    assert f"IP: {EXAMPLE_IP}" in missing_res.stdout.splitlines()

    # Broken interpreter shebang
    broken_bin = _write_fake_bin(tmp_path, "#!/nonexistent/python3.14\nprint('unreachable')\n")
    broken_res = _run_plugin(tmp_path, fake_bin=broken_bin)
    assert broken_res.returncode == 0
    lines = broken_res.stdout.splitlines()
    assert lines[0] == "| sfimage=xmark.shield.fill sfcolor=red"
    assert any("Cloudflare IP Sync — Failed" in line for line in lines)
    assert any(line.startswith("Last sync: 3h") for line in lines)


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
printf '{{"profile":"%s","health":"ok","reason":"synced and fresh","current_ip":"{EXAMPLE_IP}","last_success_at":"{now}","stale_after_seconds":660}}\\n' "$profile"
""",
    )

    result = _run_plugin(tmp_path, fake_bin=fake_bin, profile=None)

    assert result.returncode == 0
    assert result.stdout.splitlines()[0] == "| sfimage=checkmark.shield"
    assert "Profile: mobile" in result.stdout.splitlines()


def test_swiftbar_plugin_renders_live_mismatch_and_end_to_end_local_failure_modes(tmp_path):
    # Live mismatch payload
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    mismatch_payload = {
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
    fake_bin = _write_fake_bin(tmp_path, f"#!/usr/bin/env bash\ncat <<'JSON'\n{json.dumps(mismatch_payload)}\nJSON\n")
    res = _run_plugin(tmp_path, fake_bin=fake_bin)
    assert res.returncode == 0
    lines = res.stdout.splitlines()
    assert lines[0] == "| sfimage=xmark.shield.fill sfcolor=red"
    assert f"Cloudflare IP: {EXAMPLE_OLD_IP} (mismatch) | color=red" in lines
    assert "Error: Cloudflare HTTP 401 | color=red" in lines

    # End-to-end against real CLI: corrupt config, missing token, wrong permissions, failed sync, then healthy
    real_bin = _write_real_cli_wrapper(tmp_path)
    app_support = tmp_path / "Library" / "Application Support" / "cf-ip-access-sync"
    app_support.mkdir(parents=True, mode=0o700)

    # 1. Corrupt config
    (app_support / "config.json").write_text("{broken", encoding="utf-8")
    r_corrupt = _run_plugin(tmp_path, fake_bin=real_bin)
    assert r_corrupt.stdout.splitlines()[0] == "| sfimage=xmark.shield.fill sfcolor=red"
    assert any("invalid config file" in line for line in r_corrupt.stdout.splitlines())

    # 2. Valid config + fresh state, but missing token file
    (app_support / "config.json").write_text(
        json.dumps({"profiles": {"work": {"account_id": "abc123def456", "interval_seconds": 300}}}),
        encoding="utf-8",
    )
    (app_support / "work.state.json").write_text(
        json.dumps({"profile": "work", "last_attempt_at": now, "last_success_at": now, "last_result": "ok", "families": {"ipv4": {"current_ip": EXAMPLE_IP}}}),
        encoding="utf-8",
    )
    r_missing_tok = _run_plugin(tmp_path, fake_bin=real_bin)
    assert r_missing_tok.stdout.splitlines()[0] == "| sfimage=xmark.shield.fill sfcolor=red"
    assert any("Cloudflare token missing" in line for line in r_missing_tok.stdout.splitlines())

    # 3. Wrong token file permissions (0644)
    tok = app_support / "work.token"
    tok.write_text("secret-token\n", encoding="utf-8")
    os.chmod(tok, 0o644)
    r_bad_perm = _run_plugin(tmp_path, fake_bin=real_bin)
    assert r_bad_perm.stdout.splitlines()[0] == "| sfimage=xmark.shield.fill sfcolor=red"
    assert any("0644" in line for line in r_bad_perm.stdout.splitlines())

    # 4. Fixed 0600 permissions -> healthy monochrome icon
    os.chmod(tok, 0o600)
    r_ok = _run_plugin(tmp_path, fake_bin=real_bin)
    assert r_ok.stdout.splitlines()[0] == "| sfimage=checkmark.shield"
    assert f"IP: {EXAMPLE_IP}" in r_ok.stdout.splitlines()

    # 5. Failed last sync -> red icon
    (app_support / "work.state.json").write_text(
        json.dumps({"profile": "work", "last_attempt_at": now, "last_success_at": now, "last_result": "error", "last_error": "Cloudflare HTTP 403"}),
        encoding="utf-8",
    )
    r_fail_sync = _run_plugin(tmp_path, fake_bin=real_bin)
    assert r_fail_sync.stdout.splitlines()[0] == "| sfimage=xmark.shield.fill sfcolor=red"
    assert any("Cloudflare HTTP 403" in line for line in r_fail_sync.stdout.splitlines())
