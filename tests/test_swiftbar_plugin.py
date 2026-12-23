from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys


REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_PATH = REPO_ROOT / "integrations" / "swiftbar" / "cf-ip-access-sync.1m.sh"
EXAMPLE_IP = "203.0.113.10"


def _decode_icon_header(line: str, expected_param: str) -> bytes:
    prefix = f"| {expected_param}="
    assert line.startswith(prefix), f"expected {prefix!r}, got {line[:40]!r}"
    b64 = line[len(prefix) :]
    assert "," not in b64 and " " not in b64 and b64
    raw = base64.b64decode(b64, validate=True)
    assert raw.startswith(b"\x89PNG\r\n\x1a\n")
    pos = 8
    ihdr = None
    phys = None
    while pos < len(raw):
        length = struct.unpack(">I", raw[pos : pos + 4])[0]
        ctype = raw[pos + 4 : pos + 8]
        cdata = raw[pos + 8 : pos + 8 + length]
        if ctype == b"IHDR":
            ihdr = struct.unpack(">IIBB", cdata[:10])
        elif ctype == b"pHYs":
            phys = struct.unpack(">IIB", cdata)
        pos += 12 + length
    assert ihdr == (52, 36, 8, 6)
    assert phys == (5669, 5669, 1)
    return raw


def _write_script(tmp_path: Path, name: str, body: str) -> Path:
    script = tmp_path / name
    script.write_text(body, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def _write_real_cli(tmp_path: Path) -> Path:
    return _write_script(
        tmp_path,
        "cf-ip-access-sync",
        f"#!/usr/bin/env bash\nPYTHONPATH='{REPO_ROOT / 'src'}' exec '{sys.executable}' -m cf_ip_access_sync \"$@\"\n",
    )


def _setup_profile(tmp_path: Path, *, profile: str = "work", interval: int = 300) -> Path:
    app_support = tmp_path / "Library" / "Application Support" / "cf-ip-access-sync"
    app_support.mkdir(parents=True, mode=0o700, exist_ok=True)
    (app_support / "config.json").write_text(
        json.dumps({"profiles": {profile: {"account_id": "abc123def456", "interval_seconds": interval}}}),
        encoding="utf-8",
    )
    tok = app_support / f"{profile}.token"
    tok.write_text("secret-token\n", encoding="utf-8")
    os.chmod(tok, 0o600)
    return app_support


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


def test_swiftbar_ok_menu_uses_monochrome_template_image_and_last_synced_ip(tmp_path):
    app_support = _setup_profile(tmp_path)
    now = (datetime.now(timezone.utc) - timedelta(seconds=30)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    (app_support / "work.state.json").write_text(
        json.dumps({
            "profile": "work",
            "last_attempt_at": now,
            "last_success_at": now,
            "last_result": "ok",
            "families": {"ipv4": {"current_ip": EXAMPLE_IP}},
        }),
        encoding="utf-8",
    )
    cli_bin = _write_real_cli(tmp_path)

    res = _run_plugin(tmp_path, fake_bin=cli_bin)

    assert res.returncode == 0
    lines = res.stdout.splitlines()
    _decode_icon_header(lines[0], "templateImage")
    assert lines[1] == "---"
    assert lines[2] == "Cloudflare IP Sync — OK | sfimage=checkmark.circle"
    assert f"Last synced IP: {EXAMPLE_IP}" in lines
    assert any(line.startswith("Last sync:") for line in lines)
    assert not any(line.startswith("Profile:") for line in lines)
    assert not any(line.startswith("Refresh |") for line in lines)
    assert any(
        line.startswith("Sync Now |") and f"shell='{cli_bin}'" in line and "param1=sync" in line and "refresh=true" in line
        for line in lines
    )
    assert any(
        line.startswith("Check Live Status |") and "param1=status" in line and "terminal=true" in line
        for line in lines
    )
    assert any(line.startswith("Open Logs |") for line in lines)


def test_swiftbar_stale_menu_uses_orange_image_without_orange_text(tmp_path):
    app_support = _setup_profile(tmp_path)
    old = (datetime.now(timezone.utc) - timedelta(seconds=900)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    (app_support / "work.state.json").write_text(
        json.dumps({
            "profile": "work",
            "last_attempt_at": old,
            "last_success_at": old,
            "last_result": "ok",
            "families": {"ipv4": {"current_ip": EXAMPLE_IP}},
        }),
        encoding="utf-8",
    )
    cli_bin = _write_real_cli(tmp_path)

    res = _run_plugin(tmp_path, fake_bin=cli_bin)

    assert res.returncode == 0
    lines = res.stdout.splitlines()
    _decode_icon_header(lines[0], "image")
    assert lines[2] == ":exclamationmark.triangle.fill: Cloudflare IP Sync — Stale | sfcolor=orange"
    assert " color=orange" not in res.stdout
    assert any(line.startswith("Reason:") and line.endswith("| length=60") for line in lines)


def test_swiftbar_failed_menu_uses_red_image_length_60_and_sanitizes_pipes(tmp_path):
    app_support = _setup_profile(tmp_path)
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    long_reason = "Cloudflare network error | " + ("offline-detail-" * 12)
    (app_support / "work.state.json").write_text(
        json.dumps({
            "profile": "work",
            "last_attempt_at": now,
            "last_success_at": now,
            "last_result": "error",
            "last_error": long_reason,
            "families": {"ipv4": {"current_ip": EXAMPLE_IP}},
        }),
        encoding="utf-8",
    )
    cli_bin = _write_real_cli(tmp_path)

    res = _run_plugin(tmp_path, fake_bin=cli_bin)

    assert res.returncode == 0
    lines = res.stdout.splitlines()
    failed_png = _decode_icon_header(lines[0], "image")
    assert lines[2] == ":xmark.octagon.fill: Cloudflare IP Sync — Failed | sfcolor=red color=red"
    reason_line = next(line for line in lines if line.startswith("Reason:"))
    assert reason_line.endswith("| length=60")
    assert reason_line.count("|") == 1
    assert "offline-detail-" in reason_line

    # Verify all three states emit distinct embedded PNGs
    old = (datetime.now(timezone.utc) - timedelta(seconds=900)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    (app_support / "work.state.json").write_text(
        json.dumps({
            "profile": "work",
            "last_attempt_at": old,
            "last_success_at": old,
            "last_result": "ok",
            "families": {"ipv4": {"current_ip": EXAMPLE_IP}},
        }),
        encoding="utf-8",
    )
    stale_png = _decode_icon_header(_run_plugin(tmp_path, fake_bin=cli_bin).stdout.splitlines()[0], "image")
    (app_support / "work.state.json").write_text(
        json.dumps({
            "profile": "work",
            "last_attempt_at": now,
            "last_success_at": now,
            "last_result": "ok",
            "families": {"ipv4": {"current_ip": EXAMPLE_IP}},
        }),
        encoding="utf-8",
    )
    ok_png = _decode_icon_header(_run_plugin(tmp_path, fake_bin=cli_bin).stdout.splitlines()[0], "templateImage")
    assert len({ok_png, stale_png, failed_png}) == 3


def test_swiftbar_autodetects_single_profile_and_reports_local_errors(tmp_path):
    app_support = _setup_profile(tmp_path, profile="mobile")
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    (app_support / "mobile.state.json").write_text(
        json.dumps({
            "profile": "mobile",
            "last_attempt_at": now,
            "last_success_at": now,
            "last_result": "ok",
            "families": {"ipv4": {"current_ip": EXAMPLE_IP}},
        }),
        encoding="utf-8",
    )
    cli_bin = _write_real_cli(tmp_path)

    # Single-profile autodetection when CF_IP_SYNC_PROFILE is unset
    r_ok = _run_plugin(tmp_path, fake_bin=cli_bin, profile=None)
    assert r_ok.returncode == 0
    _decode_icon_header(r_ok.stdout.splitlines()[0], "templateImage")
    assert any("param3=mobile" in line for line in r_ok.stdout.splitlines())

    # Wrong token permissions (0644) -> red
    os.chmod(app_support / "mobile.token", 0o644)
    r_perm = _run_plugin(tmp_path, fake_bin=cli_bin, profile=None)
    failed_header = r_perm.stdout.splitlines()[0]
    _decode_icon_header(failed_header, "image")
    assert any("0644" in line and line.endswith("| length=60") for line in r_perm.stdout.splitlines())

    # Missing token file -> red
    (app_support / "mobile.token").unlink()
    r_missing = _run_plugin(tmp_path, fake_bin=cli_bin, profile=None)
    assert r_missing.stdout.splitlines()[0] == failed_header
    assert any("Cloudflare token missing" in line for line in r_missing.stdout.splitlines())

    # Corrupt config -> red
    (app_support / "config.json").write_text("{broken", encoding="utf-8")
    r_corrupt = _run_plugin(tmp_path, fake_bin=cli_bin, profile=None)
    assert r_corrupt.stdout.splitlines()[0] == failed_header
    assert any("invalid config file" in line for line in r_corrupt.stdout.splitlines())


def test_swiftbar_plugin_fallbacks_for_missing_broken_nonzero_and_hang(tmp_path):
    # 1. Missing CLI binary
    r_missing = _run_plugin(tmp_path, fake_bin=None, extra_env={"PATH": "/usr/bin:/bin"})
    assert r_missing.returncode == 0
    failed_header = r_missing.stdout.splitlines()[0]
    _decode_icon_header(failed_header, "image")
    assert any("executable not found" in line and line.endswith("| length=60") for line in r_missing.stdout.splitlines())

    # 2. Broken interpreter shebang (cannot start)
    broken = _write_script(tmp_path, "broken-cli", "#!/nonexistent/python3.14\nprint('unreachable')\n")
    r_broken = _run_plugin(tmp_path, fake_bin=broken)
    assert r_broken.returncode == 0
    assert r_broken.stdout.splitlines()[0] == failed_header
    assert any(line.startswith("Reason:") and line.endswith("| length=60") for line in r_broken.stdout.splitlines())

    # 3. Non-zero exit without a menu (also checks '|' sanitization)
    crash = _write_script(tmp_path, "crash-cli", "#!/usr/bin/env bash\necho 'boom | bad' >&2\nexit 2\n")
    r_crash = _run_plugin(tmp_path, fake_bin=crash)
    assert r_crash.returncode == 0
    assert r_crash.stdout.splitlines()[0] == failed_header
    reason_line = next(line for line in r_crash.stdout.splitlines() if line.startswith("Reason:"))
    assert "boom / bad" in reason_line
    assert reason_line.count("|") == 1

    # 4. Non-zero exit with stale/bogus OK menu must not show OK
    bad_ok = _write_script(
        tmp_path,
        "bad-ok-cli",
        "#!/usr/bin/env bash\nprintf '| sfimage=checkmark.shield\\n---\\nOK\\n'\nexit 1\n",
    )
    r_bad_ok = _run_plugin(tmp_path, fake_bin=bad_ok)
    assert r_bad_ok.returncode == 0
    assert r_bad_ok.stdout.splitlines()[0] == failed_header

    # 5. Zero exit without a menu falls back to red icon
    empty_ok = _write_script(tmp_path, "empty-ok-cli", "#!/usr/bin/env bash\nexit 0\n")
    r_empty = _run_plugin(tmp_path, fake_bin=empty_ok)
    assert r_empty.returncode == 0
    assert r_empty.stdout.splitlines()[0] == failed_header

    # 6. Hung CLI times out and prints red icon with reason
    hung = _write_script(tmp_path, "hung-cli", "#!/usr/bin/env bash\nexec sleep 30\n")
    r_hung = _run_plugin(tmp_path, fake_bin=hung, extra_env={"CF_IP_SYNC_TIMEOUT": "0.2"})
    assert r_hung.returncode == 0
    assert r_hung.stdout.splitlines()[0] == failed_header
    assert any("timed out" in line and line.endswith("| length=60") for line in r_hung.stdout.splitlines())
