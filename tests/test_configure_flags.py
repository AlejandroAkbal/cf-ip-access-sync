from __future__ import annotations

import io

import pytest

from cf_ip_access_sync import cli
from cf_ip_access_sync.config import load_profile_config
from cf_ip_access_sync.setup import collect_setup_answers
from cf_ip_access_sync.token import get_token


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))


def _configure(*flags: str) -> int:
    return cli.main(["configure", "--profile", "work", "--account-id", "acct12345678", *flags])


def test_ipv6_is_kept_when_flag_is_absent_and_can_be_turned_off() -> None:
    assert _configure("--ipv6") == 0
    assert _configure("--interval", "300") == 0
    assert load_profile_config("work").ip_versions == ["ipv4", "ipv6"]
    assert _configure("--no-ipv6") == 0
    assert load_profile_config("work").ip_versions == ["ipv4"]


def test_no_ipv6_requires_account_id_without_storing_token(tmp_path, monkeypatch, capsys) -> None:
    assert _configure("--ipv6") == 0
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO("dummy-token\n"))
    assert cli.main(["configure", "--profile", "work", "--no-ipv6", "--token-stdin"]) == 1
    err = capsys.readouterr().err
    assert "--account-id is required" in err
    assert "--no-ipv6" in err
    assert load_profile_config("work").ip_versions == ["ipv4", "ipv6"]
    assert get_token("work", home=tmp_path) is None


@pytest.mark.parametrize("interval", ["1", "86400"])
def test_boundary_intervals_are_accepted(interval: str) -> None:
    assert _configure("--interval", interval) == 0
    assert load_profile_config("work").interval_seconds == int(interval)


@pytest.mark.parametrize(
    "command",
    [
        ["configure", "--account-id", "acct12345678", "--token-stdin"],
        ["install-agent"],
        ["setup", "--account-id", "acct12345678", "--no-agent"],
    ],
)
@pytest.mark.parametrize("bad_interval", ["86401", "99999999999999999999"])
def test_over_cap_interval_is_rejected_before_saving(command, bad_interval, tmp_path, monkeypatch, capsys) -> None:
    assert _configure("--interval", "300") == 0
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO("dummy-token\n"))
    assert cli.main([*command, "--profile", "work", "--interval", bad_interval]) == 1
    assert "at most 86400" in capsys.readouterr().err
    assert load_profile_config("work").interval_seconds == 300
    assert get_token("work", home=tmp_path) is None


def test_setup_prompt_reprompts_on_interval_above_cap() -> None:
    answers_iter = iter(["work", "acct12345678", "n", "86401", "99999999999999999999", "86400"])
    output = io.StringIO()
    answers = collect_setup_answers(
        profile=None,
        account_id=None,
        interval=None,
        ipv6=False,
        no_agent=True,
        input_func=lambda _prompt: next(answers_iter),
        secret_func=lambda _prompt: "dummy-token",
        output=output,
    )
    assert answers.interval_seconds == 86400
    assert output.getvalue().count("at most 86400") == 2


def test_install_agent_failure_does_not_change_saved_interval(monkeypatch, capsys) -> None:
    assert _configure("--interval", "300") == 0
    monkeypatch.setattr(cli, "_find_executable", lambda: None)
    assert cli.main(["install-agent", "--profile", "work", "--interval", "86400"]) == 1
    assert "could not find absolute cf-ip-access-sync executable" in capsys.readouterr().err
    assert load_profile_config("work").interval_seconds == 300
