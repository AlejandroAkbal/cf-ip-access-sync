from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os

import pytest

from cf_ip_access_sync.state import (
    SyncState,
    default_stale_after_seconds,
    evaluate_health,
    load_sync_state,
    record_sync_failure,
    record_sync_success,
    state_path,
)
from cf_ip_access_sync.sync import SyncResult


EXAMPLE_IP = "203.0.113.10"


def test_record_sync_success_writes_state_file_with_restricted_permissions(tmp_path):
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    state = record_sync_success(
        "work",
        [SyncResult(family="ipv4", current_ip=EXAMPLE_IP, action="unchanged", rule_id="rule-1")],
        now=now,
        home=tmp_path,
    )

    path = state_path("work", home=tmp_path)
    assert path.exists()
    assert os.stat(path).st_mode & 0o777 == 0o600
    loaded = load_sync_state("work", home=tmp_path)
    assert loaded == state
    assert loaded is not None
    assert loaded.last_success_at == "2026-06-01T12:00:00Z"
    assert loaded.last_attempt_at == "2026-06-01T12:00:00Z"
    assert loaded.last_result == "ok"
    assert loaded.last_error is None
    assert loaded.families["ipv4"]["current_ip"] == EXAMPLE_IP


def test_record_sync_failure_preserves_previous_last_success(tmp_path):
    t1 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 6, 1, 12, 10, 0, tzinfo=timezone.utc)
    record_sync_success(
        "work",
        [SyncResult(family="ipv4", current_ip=EXAMPLE_IP, action="created", rule_id="rule-1")],
        now=t1,
        home=tmp_path,
    )

    failed = record_sync_failure("work", "Cloudflare HTTP 403", now=t2, home=tmp_path)

    assert failed.last_success_at == "2026-06-01T12:00:00Z"
    assert failed.last_attempt_at == "2026-06-01T12:10:00Z"
    assert failed.last_result == "error"
    assert failed.last_error == "Cloudflare HTTP 403"
    assert failed.families["ipv4"]["rule_id"] == "rule-1"


def test_load_sync_state_returns_none_for_corrupt_json(tmp_path):
    path = state_path("work", home=tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not-json", encoding="utf-8")

    assert load_sync_state("work", home=tmp_path) is None


def test_default_stale_after_seconds_allows_two_intervals_plus_margin():
    assert default_stale_after_seconds(300) == 660
    assert default_stale_after_seconds(900) == 1860


def test_evaluate_health_ok_when_fresh_and_covered():
    now = datetime(2026, 6, 1, 12, 5, 0, tzinfo=timezone.utc)
    state = SyncState(
        profile="work",
        last_attempt_at="2026-06-01T12:02:00Z",
        last_success_at="2026-06-01T12:02:00Z",
        last_result="ok",
    )
    families = {"ipv4": {"current_ip": EXAMPLE_IP, "covered": True}}

    health, reason, age = evaluate_health(
        state=state,
        configured_families=["ipv4"],
        families_status=families,
        token_source="file",
        cloudflare_error=None,
        stale_after_seconds=660,
        now=now,
    )

    assert health == "ok"
    assert reason == "synced and fresh"
    assert age == 180


def test_evaluate_health_stale_when_last_success_exceeds_threshold():
    now = datetime(2026, 6, 1, 12, 30, 0, tzinfo=timezone.utc)
    old = (now - timedelta(seconds=700)).isoformat().replace("+00:00", "Z")
    state = SyncState(profile="work", last_attempt_at=old, last_success_at=old, last_result="ok")
    families = {"ipv4": {"current_ip": EXAMPLE_IP, "covered": True}}

    health, reason, age = evaluate_health(
        state=state,
        configured_families=["ipv4"],
        families_status=families,
        token_source="file",
        cloudflare_error=None,
        stale_after_seconds=660,
        now=now,
    )

    assert health == "stale"
    assert "700s ago" in reason
    assert age == 700


def test_evaluate_health_stale_when_no_state_recorded_yet():
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    families = {"ipv4": {"current_ip": EXAMPLE_IP, "covered": True}}

    health, reason, age = evaluate_health(
        state=None,
        configured_families=["ipv4"],
        families_status=families,
        token_source="file",
        cloudflare_error=None,
        stale_after_seconds=660,
        now=now,
    )

    assert health == "stale"
    assert "no recorded" in reason
    assert age is None


def test_evaluate_health_failed_on_ip_mismatch_or_error_conditions():
    now = datetime(2026, 6, 1, 12, 5, 0, tzinfo=timezone.utc)
    fresh = SyncState(
        profile="work",
        last_attempt_at="2026-06-01T12:04:00Z",
        last_success_at="2026-06-01T12:04:00Z",
        last_result="ok",
    )

    health, _, _ = evaluate_health(
        state=fresh,
        configured_families=["ipv4"],
        families_status={"ipv4": {"current_ip": EXAMPLE_IP, "covered": False}},
        token_source="file",
        cloudflare_error=None,
        stale_after_seconds=660,
        now=now,
    )
    assert health == "failed"

    health, _, _ = evaluate_health(
        state=fresh,
        configured_families=["ipv4"],
        families_status={"ipv4": {"current_ip": EXAMPLE_IP, "covered": True}},
        token_source="missing",
        cloudflare_error=None,
        stale_after_seconds=660,
        now=now,
    )
    assert health == "failed"

    health, _, _ = evaluate_health(
        state=fresh,
        configured_families=["ipv4"],
        families_status={"ipv4": {"current_ip": EXAMPLE_IP, "covered": True}},
        token_source="file",
        cloudflare_error="Cloudflare HTTP 401",
        stale_after_seconds=660,
        now=now,
    )
    assert health == "failed"

    failed_state = SyncState(
        profile="work",
        last_attempt_at="2026-06-01T12:04:00Z",
        last_success_at="2026-06-01T12:00:00Z",
        last_result="error",
        last_error="network timeout",
    )
    health, reason, _ = evaluate_health(
        state=failed_state,
        configured_families=["ipv4"],
        families_status={"ipv4": {"current_ip": EXAMPLE_IP, "covered": True}},
        token_source="file",
        cloudflare_error=None,
        stale_after_seconds=660,
        now=now,
    )
    assert health == "failed"
    assert reason == "network timeout"


def test_load_sync_state_returns_none_for_non_utf8_file(tmp_path):
    path = state_path("laptop", tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xfe{")

    assert load_sync_state("laptop", tmp_path) is None


def test_evaluate_health_stale_when_last_success_is_in_the_future():
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    families = {"ipv4": {"current_ip": EXAMPLE_IP, "covered": True}}

    for delta in (timedelta(milliseconds=500), timedelta(seconds=120)):
        future = (now + delta).isoformat().replace("+00:00", "Z")
        state = SyncState(profile="work", last_attempt_at=future, last_success_at=future, last_result="ok")
        health, reason, age = evaluate_health(
            state=state,
            configured_families=["ipv4"],
            families_status=families,
            token_source="file",
            cloudflare_error=None,
            stale_after_seconds=660,
            now=now,
        )
        assert health == "stale"
        assert "future" in reason
        assert age is not None and age < 0


@pytest.mark.parametrize(
    "payload",
    [
        {"profile": "work", "families": {"ipv4": EXAMPLE_IP}},
        {"profile": "work", "families": ["ipv4"]},
        {"profile": "work", "families": {"ipv4": {"current_ip": 12345}}},
        {"profile": "work", "last_success_at": 12345},
        {"profile": "work", "last_attempt_at": ["2026-06-01T12:00:00Z"]},
        {"profile": "work", "last_result": 1},
        {"profile": "work", "last_error": {"msg": "boom"}},
        {"profile": 123, "last_result": "ok"},
    ],
)
def test_load_sync_state_returns_none_for_wrong_typed_state_data(tmp_path, payload):
    path = state_path("work", tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert load_sync_state("work", tmp_path) is None
