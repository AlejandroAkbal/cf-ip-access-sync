from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import io
import json
import os

import pytest

from cf_ip_access_sync import cli
from cf_ip_access_sync.cloudflare import AccessRule, CloudflareAPIError
from cf_ip_access_sync.config import ProfileConfig, load_profile_config, save_profile_config
from cf_ip_access_sync.state import SyncState, load_sync_state, record_sync_failure, record_sync_success
from cf_ip_access_sync.sync import SyncResult
from cf_ip_access_sync.token import TokenError, get_token, store_token, token_path


EXAMPLE_CURRENT_IP = "203.0.113.10"
EXAMPLE_STALE_IP = "192.0.2.30"
EXAMPLE_CURRENT_IPV6 = "2001:db8::10"
EXAMPLE_STALE_IPV6 = "2001:db8::99"


class FakeCloudflareClient:
    def __init__(self, _token):
        pass

    def list_access_rules(self, account_id, notes=None, page=1, per_page=50):
        return [
            AccessRule(
                id="managed-stale",
                mode="whitelist",
                configuration={"target": "ip", "value": EXAMPLE_STALE_IP},
                notes="cf-ip-access-sync profile=laptop managed=true family=ipv4",
            ),
            AccessRule(
                id="manual-current",
                mode="whitelist",
                configuration={"target": "ip", "value": EXAMPLE_CURRENT_IP},
                notes="Me",
            ),
        ]


class MatchingCloudflareClient:
    def __init__(self, _token):
        pass

    def list_access_rules(self, account_id, notes=None, page=1, per_page=50):
        return [
            AccessRule(
                id="managed-current",
                mode="whitelist",
                configuration={"target": "ip", "value": EXAMPLE_CURRENT_IP},
                notes="cf-ip-access-sync profile=laptop managed=true family=ipv4",
                modified_on="2026-06-01T12:00:00Z",
            )
        ]


class ErrorCloudflareClient:
    def __init__(self, _token):
        pass

    def list_access_rules(self, account_id, notes=None, page=1, per_page=50):
        raise CloudflareAPIError("Cloudflare HTTP 403: forbidden")


class DualStackIpv6StaleClient:
    def __init__(self, _token):
        pass

    def list_access_rules(self, account_id, notes=None, page=1, per_page=50):
        return [
            AccessRule(
                id="managed-v4-current",
                mode="whitelist",
                configuration={"target": "ip", "value": EXAMPLE_CURRENT_IP},
                notes="cf-ip-access-sync profile=laptop managed=true family=ipv4",
            ),
            AccessRule(
                id="managed-v6-stale",
                mode="whitelist",
                configuration={"target": "ip6", "value": EXAMPLE_STALE_IPV6},
                notes="cf-ip-access-sync profile=laptop managed=true family=ipv6",
            ),
        ]


def test_status_reports_unmanaged_allow_rule_for_current_ip(monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_profile_config", lambda profile: ProfileConfig(account_id="abc123def456", profile=profile))
    monkeypatch.setattr(cli, "load_sync_state", lambda profile: None)
    monkeypatch.setattr(cli, "resolve_token", lambda profile: ("secret-token", "file"))
    monkeypatch.setattr(
        cli,
        "detect_public_ip",
        lambda family: EXAMPLE_CURRENT_IP if family == "ipv4" else _raise_ipv6_unavailable(),
    )
    monkeypatch.setattr(cli, "CloudflareClient", FakeCloudflareClient)

    result = cli._status(argparse.Namespace(profile="laptop"))

    assert result == 0
    output = capsys.readouterr().out
    assert f"managed_ipv4: id=managed-stale value={EXAMPLE_STALE_IP} matches_current=false" in output
    assert f"unmanaged_ipv4_allow_for_current_ip: id=manual-current value={EXAMPLE_CURRENT_IP} notes=Me" in output


def test_status_json_reports_ok_when_synced_and_fresh(monkeypatch, capsys):
    recent = (datetime.now(timezone.utc) - timedelta(seconds=30)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    monkeypatch.setattr(
        cli,
        "load_profile_config",
        lambda profile: ProfileConfig(account_id="abc123def456", profile=profile, interval_seconds=300),
    )
    monkeypatch.setattr(
        cli,
        "load_sync_state",
        lambda profile: SyncState(profile=profile, last_attempt_at=recent, last_success_at=recent, last_result="ok"),
    )
    monkeypatch.setattr(cli, "resolve_token", lambda profile: ("secret-token", "file"))
    monkeypatch.setattr(
        cli,
        "detect_public_ip",
        lambda family: EXAMPLE_CURRENT_IP if family == "ipv4" else _raise_ipv6_unavailable(),
    )
    monkeypatch.setattr(cli, "CloudflareClient", MatchingCloudflareClient)

    result = cli.main(["status", "--profile", "laptop", "--json"])

    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "live"
    assert payload["health"] == "ok"
    assert payload["current_ip"] == EXAMPLE_CURRENT_IP
    assert payload["cloudflare_ip"] == EXAMPLE_CURRENT_IP
    assert payload["ip_matches"] is True
    assert payload["last_success_at"] == recent
    assert payload["stale_after_seconds"] == 660


def test_status_json_reports_stale_when_last_success_is_too_old(monkeypatch, capsys):
    old = (datetime.now(timezone.utc) - timedelta(seconds=900)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    monkeypatch.setattr(
        cli,
        "load_profile_config",
        lambda profile: ProfileConfig(account_id="abc123def456", profile=profile, interval_seconds=300),
    )
    monkeypatch.setattr(
        cli,
        "load_sync_state",
        lambda profile: SyncState(profile=profile, last_attempt_at=old, last_success_at=old, last_result="ok"),
    )
    monkeypatch.setattr(cli, "resolve_token", lambda profile: ("secret-token", "file"))
    monkeypatch.setattr(
        cli,
        "detect_public_ip",
        lambda family: EXAMPLE_CURRENT_IP if family == "ipv4" else _raise_ipv6_unavailable(),
    )
    monkeypatch.setattr(cli, "CloudflareClient", MatchingCloudflareClient)

    result = cli.main(["status", "--profile", "laptop", "--json", "--stale-after", "600"])

    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["health"] == "stale"
    assert payload["stale_after_seconds"] == 600
    assert payload["age_seconds"] >= 899


def test_status_json_reports_failed_on_cloudflare_or_token_error(monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_profile_config", lambda profile: ProfileConfig(account_id="abc123def456", profile=profile))
    monkeypatch.setattr(cli, "load_sync_state", lambda profile: None)
    monkeypatch.setattr(
        cli,
        "detect_public_ip",
        lambda family: EXAMPLE_CURRENT_IP if family == "ipv4" else _raise_ipv6_unavailable(),
    )
    monkeypatch.setattr(cli, "resolve_token", lambda profile: ("secret-token", "file"))
    monkeypatch.setattr(cli, "CloudflareClient", ErrorCloudflareClient)

    result = cli.main(["status", "--profile", "laptop", "--json"])
    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["health"] == "failed"
    assert "403" in payload["cloudflare_error"]

    def raise_token_error(profile):
        raise TokenError("token file has insecure permissions 0644")

    monkeypatch.setattr(cli, "resolve_token", raise_token_error)
    result = cli.main(["status", "--profile", "laptop", "--json"])
    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["health"] == "failed"
    assert payload["token_source"] == "error"
    assert "0644" in payload["reason"]


def test_status_local_json_skips_network_and_checks_token_and_state(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    save_profile_config(ProfileConfig(account_id="abc123def456", profile="laptop", interval_seconds=300))
    store_token("laptop", "secret-token", home=tmp_path)
    record_sync_success(
        "laptop",
        [SyncResult(family="ipv4", current_ip=EXAMPLE_CURRENT_IP, action="unchanged", rule_id="rule-1")],
        home=tmp_path,
    )

    def fail_if_called(*args, **kwargs):
        raise AssertionError("network must not be called in --local mode")

    monkeypatch.setattr(cli, "detect_public_ip", fail_if_called)
    monkeypatch.setattr(cli, "CloudflareClient", fail_if_called)

    assert cli.main(["status", "--profile", "laptop", "--local", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "local"
    assert payload["health"] == "ok"
    assert payload["token_source"] == "file"
    assert payload["current_ip"] == EXAMPLE_CURRENT_IP
    assert payload["cloudflare_ip"] is None
    assert payload["ip_matches"] is None

    # Human-readable --local output
    assert cli.main(["status", "--profile", "laptop", "--local"]) == 0
    human = capsys.readouterr().out
    assert "health: ok (synced and fresh)" in human
    assert f"last_synced_ipv4: {EXAMPLE_CURRENT_IP}" in human

    # Wrong token permissions fail local status
    os.chmod(token_path("laptop", home=tmp_path), 0o644)
    assert cli.main(["status", "--profile", "laptop", "--local", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["health"] == "failed"
    assert payload["token_source"] == "error"
    assert "0644" in payload["reason"]

    # Missing token file fails local status
    token_path("laptop", home=tmp_path).unlink()
    assert cli.main(["status", "--profile", "laptop", "--local", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["health"] == "failed"
    assert payload["token_source"] == "missing"

    # Failed last sync fails local status even when token is restored
    store_token("laptop", "secret-token", home=tmp_path)
    record_sync_failure("laptop", "Cloudflare HTTP 401", home=tmp_path)
    assert cli.main(["status", "--profile", "laptop", "--local", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["health"] == "failed"
    assert "401" in payload["reason"]


def test_configure_token_only_preserves_existing_profile_settings(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    save_profile_config(ProfileConfig(account_id="abc123def456", profile="laptop", interval_seconds=300, ip_versions=["ipv4", "ipv6"]))
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO("migrated-token\n"))

    rc = cli.main(["configure", "--profile", "laptop", "--token-stdin"])

    assert rc == 0
    out = capsys.readouterr().out
    assert "token_source=file" in out
    assert "migrated-token" not in out
    assert get_token("laptop", home=tmp_path) == "migrated-token"
    cfg = load_profile_config("laptop")
    assert cfg.interval_seconds == 300
    assert cfg.ip_versions == ["ipv4", "ipv6"]


def test_configure_rejects_malformed_token_without_overwriting_or_leaking(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    save_profile_config(ProfileConfig(account_id="abc123def456", profile="laptop", interval_seconds=300))
    store_token("laptop", "good-existing-token", home=tmp_path)
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO("bad-secret-1\nbad-secret-2\n"))

    rc = cli.main(["configure", "--profile", "laptop", "--token-stdin"])

    captured = capsys.readouterr()
    assert rc == 1
    assert "bad-secret" not in captured.out
    assert "bad-secret" not in captured.err
    assert get_token("laptop", home=tmp_path) == "good-existing-token"


def test_sync_records_unexpected_failure_and_never_leaks_token(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    save_profile_config(ProfileConfig(account_id="abc123def456", profile="laptop", interval_seconds=300))
    secret = "super-secret-token-value"
    store_token("laptop", secret, home=tmp_path)
    monkeypatch.setattr(cli, "detect_public_ip", lambda family: EXAMPLE_CURRENT_IP)

    class ExplodingClient:
        def __init__(self, token):
            self.token = token

        def list_access_rules(self, account_id, notes=None, page=1, per_page=50):
            raise ValueError(f"Invalid header value b'Bearer {self.token}'")

    monkeypatch.setattr(cli, "CloudflareClient", ExplodingClient)

    rc = cli.main(["sync", "--profile", "laptop"])

    captured = capsys.readouterr()
    assert rc == 1
    assert secret not in captured.out
    assert secret not in captured.err
    state = load_sync_state("laptop", home=tmp_path)
    assert state is not None
    assert state.last_result == "error"
    assert state.last_error is not None
    assert secret not in state.last_error


def test_status_local_treats_wrong_typed_state_as_no_state(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    save_profile_config(ProfileConfig(account_id="abc123def456", profile="laptop", interval_seconds=300))
    store_token("laptop", "secret-token", home=tmp_path)
    app_support = tmp_path / "Library" / "Application Support" / "cf-ip-access-sync"
    (app_support / "laptop.state.json").write_text(
        json.dumps({"profile": "laptop", "last_result": "ok", "last_success_at": "2026-06-01T12:00:00Z", "families": {"ipv4": EXAMPLE_CURRENT_IP}}),
        encoding="utf-8",
    )

    rc = cli.main(["status", "--profile", "laptop", "--local", "--json"])

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["health"] == "stale"
    assert "no recorded" in payload["reason"]


def test_sync_records_state_on_success_and_failure_but_not_dry_run(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        cli,
        "load_profile_config",
        lambda profile: ProfileConfig(account_id="abc123def456", profile=profile, interval_seconds=300),
    )
    monkeypatch.setattr(cli, "resolve_token", lambda profile: ("secret-token", "file"))
    monkeypatch.setattr(cli, "detect_public_ip", lambda family: EXAMPLE_CURRENT_IP)
    monkeypatch.setattr(cli, "CloudflareClient", MatchingCloudflareClient)

    assert cli.main(["sync", "--profile", "laptop", "--dry-run"]) == 0
    assert load_sync_state("laptop", home=tmp_path) is None

    assert cli.main(["sync", "--profile", "laptop"]) == 0
    ok_state = load_sync_state("laptop", home=tmp_path)
    assert ok_state is not None
    assert ok_state.last_result == "ok"
    assert ok_state.last_success_at is not None
    first_success = ok_state.last_success_at

    monkeypatch.setattr(cli, "CloudflareClient", ErrorCloudflareClient)
    assert cli.main(["sync", "--profile", "laptop"]) == 1
    failed_state = load_sync_state("laptop", home=tmp_path)
    assert failed_state is not None
    assert failed_state.last_result == "error"
    assert failed_state.last_success_at == first_success
    assert "403" in (failed_state.last_error or "")


def test_status_json_emits_json_error_when_profile_is_missing(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))

    result = cli.main(["status", "--profile", "missing", "--json"])

    assert result == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["health"] == "failed"
    assert payload["profile"] == "missing"
    assert "config file not found" in payload["reason"]


def test_status_json_uses_matching_unmanaged_ip_when_managed_rule_is_stale(monkeypatch, capsys):
    recent = (datetime.now(timezone.utc) - timedelta(seconds=30)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    monkeypatch.setattr(
        cli,
        "load_profile_config",
        lambda profile: ProfileConfig(account_id="abc123def456", profile=profile, interval_seconds=300),
    )
    monkeypatch.setattr(
        cli,
        "load_sync_state",
        lambda profile: SyncState(profile=profile, last_attempt_at=recent, last_success_at=recent, last_result="ok"),
    )
    monkeypatch.setattr(cli, "resolve_token", lambda profile: ("secret-token", "file"))
    monkeypatch.setattr(
        cli,
        "detect_public_ip",
        lambda family: EXAMPLE_CURRENT_IP if family == "ipv4" else _raise_ipv6_unavailable(),
    )
    monkeypatch.setattr(cli, "CloudflareClient", FakeCloudflareClient)

    result = cli.main(["status", "--profile", "laptop", "--json"])

    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["health"] == "ok"
    assert payload["current_ip"] == EXAMPLE_CURRENT_IP
    assert payload["cloudflare_ip"] == EXAMPLE_CURRENT_IP
    assert payload["ip_matches"] is True
    assert payload["families"]["ipv4"]["covered"] is True
    assert payload["families"]["ipv4"]["cloudflare_ip"] == EXAMPLE_CURRENT_IP


def test_sync_warns_and_preserves_exit_and_error_when_state_write_fails(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        cli,
        "load_profile_config",
        lambda profile: ProfileConfig(account_id="abc123def456", profile=profile, interval_seconds=300),
    )
    monkeypatch.setattr(cli, "resolve_token", lambda profile: ("secret-token", "file"))
    monkeypatch.setattr(cli, "detect_public_ip", lambda family: EXAMPLE_CURRENT_IP)

    # Block state writes by placing a directory at the target state file path.
    app_support = tmp_path / "Library" / "Application Support" / "cf-ip-access-sync"
    app_support.mkdir(parents=True)
    (app_support / "laptop.state.json").mkdir()

    monkeypatch.setattr(cli, "CloudflareClient", MatchingCloudflareClient)
    rc_ok = cli.main(["sync", "--profile", "laptop"])
    captured_ok = capsys.readouterr()
    assert rc_ok == 0
    assert "action=unchanged" in captured_ok.out
    assert "warning:" in captured_ok.err

    monkeypatch.setattr(cli, "CloudflareClient", ErrorCloudflareClient)
    rc_fail = cli.main(["sync", "--profile", "laptop"])
    captured_fail = capsys.readouterr()
    assert rc_fail == 1
    assert "warning:" in captured_fail.err
    assert "Cloudflare HTTP 403: forbidden" in captured_fail.err


def test_status_json_emits_json_error_when_config_is_corrupt(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    app_support = tmp_path / "Library" / "Application Support" / "cf-ip-access-sync"
    app_support.mkdir(parents=True)
    config_file = app_support / "config.json"

    for raw in ("{corrupt", "[]"):
        config_file.write_text(raw, encoding="utf-8")
        result = cli.main(["status", "--profile", "laptop", "--json"])
        captured = capsys.readouterr()
        assert result == 1
        assert captured.err == ""
        payload = json.loads(captured.out)
        assert payload["health"] == "failed"
        assert payload["profile"] == "laptop"
        assert payload["reason"]
        assert payload["error"]


def test_status_json_dual_stack_reports_failing_family(monkeypatch, capsys):
    recent = (datetime.now(timezone.utc) - timedelta(seconds=30)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    monkeypatch.setattr(
        cli,
        "load_profile_config",
        lambda profile: ProfileConfig(
            account_id="abc123def456",
            profile=profile,
            ip_versions=["ipv4", "ipv6"],
            interval_seconds=300,
        ),
    )
    monkeypatch.setattr(
        cli,
        "load_sync_state",
        lambda profile: SyncState(profile=profile, last_attempt_at=recent, last_success_at=recent, last_result="ok"),
    )
    monkeypatch.setattr(cli, "resolve_token", lambda profile: ("secret-token", "file"))
    monkeypatch.setattr(
        cli,
        "detect_public_ip",
        lambda family: EXAMPLE_CURRENT_IP if family == "ipv4" else EXAMPLE_CURRENT_IPV6,
    )
    monkeypatch.setattr(cli, "CloudflareClient", DualStackIpv6StaleClient)

    result = cli.main(["status", "--profile", "laptop", "--json"])

    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["health"] == "failed"
    assert "ipv6" in payload["reason"]
    assert payload["current_ip"] == EXAMPLE_CURRENT_IPV6
    assert payload["cloudflare_ip"] == EXAMPLE_STALE_IPV6
    assert payload["ip_matches"] is False

    monkeypatch.setattr(
        cli,
        "detect_public_ip",
        lambda family: EXAMPLE_CURRENT_IP if family == "ipv4" else _raise_ipv6_unavailable(),
    )
    result = cli.main(["status", "--profile", "laptop", "--json"])

    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["health"] == "failed"
    assert "ipv6" in payload["reason"]
    assert payload["current_ip"] is None
    assert payload["cloudflare_ip"] == EXAMPLE_STALE_IPV6
    assert payload["ip_matches"] is False


def _raise_ipv6_unavailable():
    from cf_ip_access_sync.ip_detect import IPDetectionError

    raise IPDetectionError("no ipv6")


@pytest.mark.parametrize("extra", [["--interval", "600"], ["--ipv6"]])
def test_configure_token_only_rejects_flags_it_would_ignore(extra, capsys):
    rc = cli.main(["configure", "--profile", "laptop", "--token-stdin", *extra])

    assert rc == 1
    assert "--account-id is required" in capsys.readouterr().err


@pytest.mark.parametrize("bad_interval", ["-5", "0"])
def test_install_agent_rejects_non_positive_interval_without_corrupting_config(
    bad_interval, monkeypatch, tmp_path, capsys
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    save_profile_config(ProfileConfig(account_id="abc123def456", profile="work", interval_seconds=300))
    store_token("work", "dummy-token-123", home=tmp_path)
    monkeypatch.setattr(cli, "_console_script_path", lambda: tmp_path / "bin" / "cf-ip-access-sync")

    def fail_if_installed(*args, **kwargs):
        raise AssertionError("install_launch_agent must not run for an invalid interval")

    monkeypatch.setattr(cli, "install_launch_agent", fail_if_installed)

    rc = cli.main(["install-agent", "--profile", "work", "--interval", bad_interval])

    captured = capsys.readouterr()
    assert rc == 1
    assert len(captured.err.strip().splitlines()) == 1
    assert "positive" in captured.err
    assert load_profile_config("work").interval_seconds == 300
    assert cli.main(["status", "--profile", "work", "--local"]) == 0


@pytest.mark.parametrize("bad_account_id", ["", "   "])
def test_configure_rejects_empty_account_id_with_token_stdin(bad_account_id, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    save_profile_config(ProfileConfig(account_id="abc123def456", profile="work", interval_seconds=300))
    store_token("work", "good-existing-token", home=tmp_path)
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO("replacement-token\n"))

    rc = cli.main(["configure", "--profile", "work", "--account-id", bad_account_id, "--token-stdin"])

    captured = capsys.readouterr()
    assert rc == 1
    assert "account_id" in captured.err
    assert load_profile_config("work").account_id == "abc123def456"
    assert get_token("work", home=tmp_path) == "good-existing-token"


def test_configure_preserves_saved_ipv6_when_flag_is_absent(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    save_profile_config(
        ProfileConfig(
            account_id="abc123def456",
            profile="work",
            interval_seconds=900,
            ip_versions=["ipv4", "ipv6"],
        )
    )
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO("dummy-token-123\n"))

    rc = cli.main(
        [
            "configure",
            "--profile",
            "work",
            "--account-id",
            "abc123def456",
            "--interval",
            "300",
            "--token-stdin",
        ]
    )

    assert rc == 0
    cfg = load_profile_config("work")
    assert cfg.interval_seconds == 300
    assert cfg.ip_versions == ["ipv4", "ipv6"]
    assert get_token("work", home=tmp_path) == "dummy-token-123"
