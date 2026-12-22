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


def store_token(profile: str, token: str, *, home: Path | None = None) -> Path:
    cleaned = token.strip()
    if not cleaned:
        raise TokenError("refusing to store an empty token")
    return write_private_file(token_path(profile, home), f"{cleaned}\n", dir_mode=0o700)


def get_token(profile: str, *, home: Path | None = None) -> str | None:
    path = token_path(profile, home)
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise TokenError(f"failed to stat token file {path}: {exc}") from exc

    if not stat.S_ISREG(st.st_mode):
        raise TokenError(f"token path is not a regular file: {path}")

    mode = stat.S_IMODE(st.st_mode)
    if mode & 0o077:
        raise TokenError(f"token file {path} has insecure permissions {mode:04o}; run: chmod 600 '{path}'")

    try:
        token = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise TokenError(f"failed to read token file {path}: {exc}") from exc
    return token or None


def resolve_token(profile: str, *, home: Path | None = None) -> tuple[str | None, str]:
    env_token = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
    if env_token:
        return env_token, "env"
    token = get_token(profile, home=home)
    if token:
        return token, "file"
    return None, "missing"


def delete_token(profile: str, *, home: Path | None = None) -> bool:
    path = token_path(profile, home)
    if not path.exists():
        return False
    path.unlink()
    return True
