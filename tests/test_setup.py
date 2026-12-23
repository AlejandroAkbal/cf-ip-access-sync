from __future__ import annotations

import io

import pytest

from cf_ip_access_sync.cli import build_parser, main
from cf_ip_access_sync.config import ConfigError, DEFAULT_INTERVAL_SECONDS, load_profile_config
from cf_ip_access_sync.setup import (
    DEFAULT_SETUP_INTERVAL_SECONDS,
    DEFAULT_SETUP_PROFILE,
    SetupAnswers,
    SetupError,
    build_profile_config,
    collect_setup_answers,
    ensure_interactive,
    parse_yes_no,
    run_setup,
)


class NonTTY:
    def isatty(self):
        return False


def input_from(values):
    iterator = iter(values)

    def _input(_prompt):
        return next(iterator)

    return _input


def test_collect_setup_answers_uses_safe_defaults_and_prints_token_guidance():
    output = io.StringIO()

    answers = collect_setup_answers(
        profile=None,
        account_id=None,
        interval=None,
        ipv6=False,
        no_agent=False,
        input_func=input_from(["", "abc123def456", "", "", ""]),
        secret_func=lambda _prompt: "secret-token",
        output=output,
    )

    assert answers == SetupAnswers(
        profile=DEFAULT_SETUP_PROFILE,
        account_id="abc123def456",
        token="secret-token",
        ip_versions=["ipv4"],
        interval_seconds=DEFAULT_SETUP_INTERVAL_SECONDS,
    )
    assert "cf-ip-access-sync work" in output.getvalue()
    assert "Open https://dash.cloudflare.com" in output.getvalue()
    assert "Copy the Account ID" in output.getvalue()
    assert "https://developers.cloudflare.com/fundamentals/account/find-account-and-zone-ids/" in output.getvalue()
    assert "https://dash.cloudflare.com/profile/api-tokens" in output.getvalue()
    assert "Account -> Account Firewall Access Rules -> Edit" in output.getvalue()


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("y", True),
        ("yes", True),
        ("Y", True),
        ("n", False),
        ("no", False),
        ("NO", False),
        ("maybe", None),
        ("", None),
    ],
)
def test_parse_yes_no_accepts_common_short_forms(value, expected):
    assert parse_yes_no(value) is expected


def test_ensure_interactive_rejects_non_tty_stdin():
    with pytest.raises(SetupError, match="interactive terminal"):
        ensure_interactive(NonTTY())


def test_build_profile_config_preserves_ipv6_and_setup_interval():
    config = build_profile_config(
        SetupAnswers(
            profile="home",
            account_id="abc123def456",
            token="secret-token",
            ip_versions=["ipv4", "ipv6"],
            interval_seconds=900,
        )
    )

    assert config.profile == "home"
    assert config.account_id == "abc123def456"
    assert config.ip_versions == ["ipv4", "ipv6"]
    assert config.interval_seconds == 900


def test_run_setup_skips_agent_install_when_dry_run_fails():
    calls = []
    output = io.StringIO()

    def save_config(config):
        calls.append(("save_config", config.profile, config.interval_seconds, tuple(config.ip_versions)))
        return "/tmp/config.json"

    def store_token(profile, token):
        calls.append(("store_token", profile, token))

    def status(profile):
        calls.append(("status", profile))
        return 0

    def dry_run(profile):
        calls.append(("dry_run", profile))
        return 1

    def install_agent(profile, interval):
        calls.append(("install_agent", profile, interval))
        return "/tmp/agent.plist"

    result = run_setup(
        profile=None,
        account_id=None,
        interval=None,
        ipv6=False,
        no_agent=False,
        stdin=type("TTY", (), {"isatty": lambda self: True})(),
        input_func=input_from(["", "abc123def456", "", "", ""]),
        secret_func=lambda _prompt: "secret-token",
        output=output,
        save_config_func=save_config,
        store_token_func=store_token,
        status_func=status,
        dry_run_func=dry_run,
        install_agent_func=install_agent,
    )

    assert result == 1
    assert ("install_agent", "work", 900) not in calls
    assert calls == [
        ("store_token", "work", "secret-token"),
        ("save_config", "work", 900, ("ipv4",)),
        ("status", "work"),
        ("dry_run", "work"),
    ]
    assert "token_source=file" in output.getvalue()
    assert "dry run failed" in output.getvalue()


def test_run_setup_asks_to_install_agent_after_successful_dry_run():
    events = []
    answers = iter(["", "abc123def456", "", "", "n"])
    output = io.StringIO()

    def input_func(prompt):
        events.append(("prompt", prompt))
        return next(answers)

    def save_config(config):
        events.append(("save_config", config.profile))
        return "/tmp/config.json"

    def store_token(profile, token):
        events.append(("store_token", profile))

    def status(profile):
        events.append(("status", profile))
        return 0

    def dry_run(profile):
        events.append(("dry_run", profile))
        return 0

    def install_agent(profile, interval):
        events.append(("install_agent", profile, interval))
        return "/tmp/agent.plist"

    result = run_setup(
        profile=None,
        account_id=None,
        interval=None,
        ipv6=False,
        no_agent=False,
        stdin=type("TTY", (), {"isatty": lambda self: True})(),
        input_func=input_func,
        secret_func=lambda _prompt: "secret-token",
        output=output,
        save_config_func=save_config,
        store_token_func=store_token,
        status_func=status,
        dry_run_func=dry_run,
        install_agent_func=install_agent,
    )

    install_prompt_index = next(
        index for index, event in enumerate(events) if event[0] == "prompt" and "Install automatic background sync" in event[1]
    )
    dry_run_index = events.index(("dry_run", "work"))
    assert result == 0
    assert install_prompt_index > dry_run_index
    assert all(event[0] != "install_agent" for event in events)
    assert "LaunchAgent install skipped" in output.getvalue()


def test_setup_parser_accepts_prefill_options():
    args = build_parser().parse_args(["setup", "--profile", "home", "--interval", "900", "--ipv6", "--no-agent"])

    assert args.command == "setup"
    assert args.profile == "home"
    assert args.interval == 900
    assert args.ipv6 is True
    assert args.no_agent is True


def test_test_agent_parser_accepts_profile():
    args = build_parser().parse_args(["test-agent", "--profile", "home"])

    assert args.command == "test-agent"
    assert args.profile == "home"


def test_project_default_interval_is_fifteen_minutes():
    assert DEFAULT_INTERVAL_SECONDS == 900


def test_configure_saves_fifteen_minute_default_interval(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))

    assert main(["configure", "--account-id", "abc123def456", "--profile", "work"]) == 0
    assert load_profile_config("work").interval_seconds == 900


@pytest.mark.parametrize("bad_interval", [0, -5])
def test_setup_rejects_non_positive_interval_before_prompting(bad_interval, capsys):
    def fail_if_prompted(_prompt):
        raise AssertionError("setup must reject non-positive --interval before prompting")

    with pytest.raises(ConfigError, match="positive"):
        collect_setup_answers(
            profile="work",
            account_id="abc123def456",
            interval=bad_interval,
            ipv6=False,
            no_agent=True,
            input_func=fail_if_prompted,
            secret_func=fail_if_prompted,
            output=io.StringIO(),
        )

    rc = main(["setup", "--profile", "work", "--account-id", "abc123def456", "--interval", str(bad_interval), "--no-agent"])
    assert rc == 1
    assert "positive" in capsys.readouterr().err
