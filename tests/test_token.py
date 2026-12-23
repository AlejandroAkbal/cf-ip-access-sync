from __future__ import annotations

import os
import stat

import pytest

from cf_ip_access_sync.token import (
    TokenError,
    get_token,
    resolve_token,
    store_token,
    token_path,
)


def test_store_and_get_token_enforces_private_permissions(tmp_path):
    path = store_token("work", "  cf-test-token-123  ", home=tmp_path)

    assert path == token_path("work", home=tmp_path)
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert get_token("work", home=tmp_path) == "cf-test-token-123"


def test_store_token_rejects_empty_value(tmp_path):
    with pytest.raises(TokenError, match="empty"):
        store_token("work", "   ", home=tmp_path)


def test_get_token_rejects_insecure_permissions(tmp_path):
    path = store_token("work", "secret-token", home=tmp_path)
    os.chmod(path, 0o644)

    with pytest.raises(TokenError, match="insecure permissions 0644"):
        get_token("work", home=tmp_path)

    os.chmod(path, 0o640)
    with pytest.raises(TokenError, match="insecure permissions 0640"):
        get_token("work", home=tmp_path)


def test_get_token_rejects_non_regular_file_and_bad_utf8(tmp_path):
    path = token_path("work", home=tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.mkdir()

    with pytest.raises(TokenError, match="not a regular file"):
        get_token("work", home=tmp_path)

    path.rmdir()
    path.write_bytes(b"\xff\xfe")
    os.chmod(path, 0o600)
    with pytest.raises(TokenError, match="failed to read"):
        get_token("work", home=tmp_path)


def test_resolve_token_prefers_env_then_file_then_missing(monkeypatch, tmp_path):
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    assert resolve_token("work", home=tmp_path) == (None, "missing")

    store_token("work", "file-token", home=tmp_path)
    assert resolve_token("work", home=tmp_path) == ("file-token", "file")

    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "env-token")
    assert resolve_token("work", home=tmp_path) == ("env-token", "env")


@pytest.mark.parametrize(
    "bad_token",
    [
        "secret-line1\nsecret-line2",
        "secret part",
        "secret\tpart",
        "secret\x00part",
        "\x07secret",
        "secret\x7fpart",
        "secretépart",
        "\u00a0secret",
    ],
)
def test_store_token_rejects_internal_whitespace_control_chars_and_non_ascii(tmp_path, bad_token):
    with pytest.raises(TokenError) as exc_info:
        store_token("work", bad_token, home=tmp_path)
    assert "secret" not in str(exc_info.value)
    assert not token_path("work", home=tmp_path).exists()


def test_get_and_resolve_token_reject_malformed_values_without_leaking(monkeypatch, tmp_path):
    path = token_path("work", home=tmp_path)
    path.parent.mkdir(parents=True, mode=0o700)
    path.write_text("secret-a\nsecret-b\n", encoding="utf-8")
    os.chmod(path, 0o600)

    with pytest.raises(TokenError) as file_exc:
        get_token("work", home=tmp_path)
    assert "secret-a" not in str(file_exc.value)
    assert "secret-b" not in str(file_exc.value)

    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "secret-env line2")
    with pytest.raises(TokenError) as env_exc:
        resolve_token("work", home=tmp_path)
    assert "secret-env" not in str(env_exc.value)


def test_insecure_permissions_error_leads_with_cause_and_fix(tmp_path):
    path = store_token("work", "example-token", home=tmp_path)
    os.chmod(path, 0o644)

    with pytest.raises(TokenError) as excinfo:
        get_token("work", home=tmp_path)

    # The menu bar cuts this line at 60 characters, including "Reason: ".
    assert str(excinfo.value)[:52].startswith("insecure permissions 0644 on token file; chmod 600")


def test_token_read_errors_lead_with_cause_and_never_leak_token(tmp_path):
    deep_home = tmp_path / "very-long-home-directory-name-for-swiftbar-truncation-check"
    secret = "super-secret-token-xyz"
    path = store_token("work", secret, home=deep_home)

    os.chmod(path, 0o000)
    try:
        with pytest.raises(TokenError) as perm_exc:
            get_token("work", home=deep_home)
    finally:
        os.chmod(path, 0o600)

    # SwiftBar cuts "Reason: <msg>" at 60 chars, leaving 52 chars for the error message.
    assert "Permission denied" in str(perm_exc.value)[:52]
    assert secret not in str(perm_exc.value)

    path.write_bytes(f"{secret}\xff\xfe".encode("latin1"))
    os.chmod(path, 0o600)
    with pytest.raises(TokenError) as utf8_exc:
        get_token("work", home=deep_home)

    assert "UTF-8" in str(utf8_exc.value)[:52]
    assert secret not in str(utf8_exc.value)
