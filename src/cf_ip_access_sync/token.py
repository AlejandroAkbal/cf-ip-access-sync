from __future__ import annotations

import os
from pathlib import Path
import stat

from .config import app_support_dir, validate_profile, write_private_file


class TokenError(RuntimeError):
    """Raised when local token storage operations fail."""


def token_path(profile: str, home: Path | None = None) -> Path:
    validate_profile(profile)
    return app_support_dir(home) / f"{profile}.token"


def validate_token(token: str) -> str:
    cleaned = token.strip(" \t\r\n")
    if not cleaned:
        raise TokenError("refusing to use an empty token")
    if any(not (0x21 <= ord(ch) <= 0x7E) for ch in cleaned):
        raise TokenError("token must contain only printable non-whitespace ASCII characters")
    return cleaned


def store_token(profile: str, token: str, *, home: Path | None = None) -> Path:
    cleaned = validate_token(token)
    return write_private_file(token_path(profile, home), f"{cleaned}\n", dir_mode=0o700)


def get_token(profile: str, *, home: Path | None = None) -> str | None:
    path = token_path(profile, home)
    try:
        st = path.stat()
        if not stat.S_ISREG(st.st_mode):
            raise TokenError(f"token path is not a regular file: {path}")
        mode = stat.S_IMODE(st.st_mode)
        if mode & 0o077:
            raise TokenError(f"insecure permissions {mode:04o} on token file; chmod 600 '{path}'")
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except UnicodeDecodeError as exc:
        raise TokenError(f"failed to read token file: invalid UTF-8 ({path})") from exc
    except OSError as exc:
        reason = exc.strerror or str(exc)
        raise TokenError(f"failed to read token file: {reason} ({path})") from exc
    if not raw.strip(" \t\r\n"):
        return None
    return validate_token(raw)


def resolve_token(profile: str, *, home: Path | None = None) -> tuple[str | None, str]:
    env_raw = os.environ.get("CLOUDFLARE_API_TOKEN", "")
    if env_raw.strip(" \t\r\n"):
        return validate_token(env_raw), "env"
    token = get_token(profile, home=home)
    if token:
        return token, "file"
    return None, "missing"
