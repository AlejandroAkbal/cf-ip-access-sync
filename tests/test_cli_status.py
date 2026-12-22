from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json

from cf_ip_access_sync import cli
from cf_ip_access_sync.cloudflare import AccessRule, CloudflareAPIError
from cf_ip_access_sync.config import ProfileConfig
from cf_ip_access_sync.keychain import KeychainError
from cf_ip_access_sync.state import SyncState, load_sync_state


EXAMPLE_CURRENT_IP = "203.0.113.10"
EXAMPLE_STALE_IP = "192.0.2.30"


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


def test_status_reports_unmanaged_allow_rule_for_current_ip(monkeypatch, capsys):
    monkeypatch.setattr(
        cli,
        "load_profile_config",
        lambda profile: ProfileConfig(account_id="abc123def456", profile=profile),
    )
    monkeypatch.setattr(cli, "load_sync_state", lambda profile: None)
    monkeypatch.setattr(cli, "resolve_token", lambda account_id, profile: ("secret-token", "keychain"))
    monkeypatch.setattr(
        cli,
        "detect_public_ip",
        lambda family: EXAMPLE_CURRENT_IP if family == "ipv4" else (_raise_ipv6_unavailable()),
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
        lambda profile: SyncState(
            profile=profile,
            last_attempt_at=recent,
            last_success_at=recent,
            last_result="ok",
        ),
    )
    monkeypatch.setattr(cli, "resolve_token", lambda account_id, profile: ("secret-token", "keychain"))
    monkeypatch.setattr(
        cli,
        "detect_public_ip",
        lambda family: EXAMPLE_CURRENT_IP if family == "ipv4" else (_raise_ipv6_unavailable()),
    )
    monkeypatch.setattr(cli, "CloudflareClient", MatchingCloudflareClient)

    result = cli.main(["status", "--profile", "laptop", "--json"])

    assert result == 0
    payload = json.loads(capsys.readouterr().out)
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
        lambda profile: SyncState(
            profile=profile,
            last_attempt_at=old,
            last_success_at=old,
            last_result="ok",
        ),
    )
    monkeypatch.setattr(cli, "resolve_token", lambda account_id, profile: ("secret-token", "keychain"))
    monkeypatch.setattr(
        cli,
        "detect_public_ip",
        lambda family: EXAMPLE_CURRENT_IP if family == "ipv4" else (_raise_ipv6_unavailable()),
    )
    monkeypatch.setattr(cli, "CloudflareClient", MatchingCloudflareClient)

    result = cli.main(["status", "--profile", "laptop", "--json", "--stale-after", "600"])

    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["health"] == "stale"
    assert payload["stale_after_seconds"] == 600
    assert payload["age_seconds"] >= 899


def test_status_json_reports_failed_on_cloudflare_or_keychain_error(monkeypatch, capsys):
    monkeypatch.setattr(
        cli,
        "load_profile_config",
        lambda profile: ProfileConfig(account_id="abc123def456", profile=profile),
    )
    monkeypatch.setattr(cli, "load_sync_state", lambda profile: None)
    monkeypatch.setattr(
        cli,
        "detect_public_ip",
        lambda family: EXAMPLE_CURRENT_IP if family == "ipv4" else (_raise_ipv6_unavailable()),
    )
    monkeypatch.setattr(cli, "resolve_token", lambda account_id, profile: ("secret-token", "keychain"))
    monkeypatch.setattr(cli, "CloudflareClient", ErrorCloudflareClient)

    result = cli.main(["status", "--profile", "laptop", "--json"])
    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["health"] == "failed"
    assert "403" in payload["cloudflare_error"]

    def raise_keychain(account_id, profile):
        raise KeychainError("Keychain locked")

    monkeypatch.setattr(cli, "resolve_token", raise_keychain)
    result = cli.main(["status", "--profile", "laptop", "--json"])
    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["health"] == "failed"
    assert payload["token_source"] == "error"
    assert "Keychain locked" in payload["reason"]


def test_sync_records_state_on_success_and_failure_but_not_dry_run(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        cli,
        "load_profile_config",
        lambda profile: ProfileConfig(account_id="abc123def456", profile=profile, interval_seconds=300),
    )
    monkeypatch.setattr(cli, "resolve_token", lambda account_id, profile: ("secret-token", "keychain"))
    monkeypatch.setattr(cli, "detect_public_ip", lambda family: EXAMPLE_CURRENT_IP)
    monkeypatch.setattr(cli, "CloudflareClient", MatchingCloudflareClient)

    # Dry run does not write state
    assert cli.main(["sync", "--profile", "laptop", "--dry-run"]) == 0
    assert load_sync_state("laptop", home=tmp_path) is None

    # Real sync records success
    assert cli.main(["sync", "--profile", "laptop"]) == 0
    ok_state = load_sync_state("laptop", home=tmp_path)
    assert ok_state is not None
    assert ok_state.last_result == "ok"
    assert ok_state.last_success_at is not None
    first_success = ok_state.last_success_at

    # Failed sync records error while preserving last_success_at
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


def _raise_ipv6_unavailable():
    from cf_ip_access_sync.ip_detect import IPDetectionError

    raise IPDetectionError("no ipv6")
