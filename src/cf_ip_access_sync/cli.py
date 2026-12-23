from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .cloudflare import CloudflareAPIError, CloudflareClient
from .config import (
    ConfigError,
    DEFAULT_INTERVAL_SECONDS,
    ProfileConfig,
    config_path,
    default_profile_name,
    load_profile_config,
    mask_account_id,
    save_profile_config,
    validate_interval,
)
from .ip_detect import IPDetectionError, detect_public_ip
from .launchd import LaunchAgentError, install_launch_agent, logs_dir, plist_path, run_launch_agent_dry_run, uninstall_launch_agent
from .setup import SetupError, run_setup
from .state import (
    default_stale_after_seconds,
    evaluate_health,
    format_iso_utc,
    load_sync_state,
    record_sync_failure,
    record_sync_success,
    state_path,
)
from .sync import SyncResult, filter_matching_rules, filter_managed_rules, profile_lock, sync_rules
from .token import TokenError, resolve_token, store_token, validate_token


class CLIError(RuntimeError):
    """Raised for expected command-line failures."""


EXPECTED_ERRORS = (
    CLIError,
    ConfigError,
    CloudflareAPIError,
    IPDetectionError,
    TokenError,
    OSError,
    SetupError,
    LaunchAgentError,
)

_SWIFTBAR_HEADERS = {
    "ok": ("| sfimage=checkmark.shield", "Cloudflare IP Sync — OK | sfimage=checkmark.circle"),
    "stale": (
        ":exclamationmark.shield.fill: | sfcolor=orange",
        ":exclamationmark.triangle.fill: Cloudflare IP Sync — Stale | sfcolor=orange",
    ),
    "failed": (
        ":xmark.shield.fill: | sfcolor=red",
        ":xmark.octagon.fill: Cloudflare IP Sync — Failed | sfcolor=red color=red",
    ),
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cf-ip-access-sync")
    subparsers = parser.add_subparsers(dest="command", required=True)

    setup = subparsers.add_parser("setup", help="Interactively configure this tool for first use")
    setup.add_argument("--profile", help="Profile name to prefill")
    setup.add_argument("--account-id", help="Cloudflare Account ID to prefill")
    setup.add_argument("--interval", type=int, help="Sync interval in seconds to prefill")
    setup.add_argument("--ipv6", action="store_true", help="Preselect IPv6 syncing")
    setup.add_argument("--no-agent", action="store_true", help="Do not install the LaunchAgent")

    configure = subparsers.add_parser("configure", help="Save profile config and/or store the token file (0600)")
    configure.add_argument("--account-id", help="Cloudflare Account ID (omit with --token-stdin to update token only)")
    configure.add_argument("--profile", default="default")
    configure.add_argument("--token-stdin", action="store_true")
    configure.add_argument("--interval", type=int, help="Sync interval in seconds (needs --account-id)")
    configure.add_argument("--ipv6", action=argparse.BooleanOptionalAction, default=None, help="Enable or disable IPv6 syncing in the saved profile (needs --account-id)")

    sync = subparsers.add_parser("sync", help="Perform one idempotent sync")
    sync.add_argument("--profile", default="default")
    sync.add_argument("--dry-run", action="store_true")
    sync.add_argument("--ipv6", action="store_true", help="Also sync IPv6 for this run")

    status = subparsers.add_parser("status", help="Show local and Cloudflare managed-rule state")
    status.add_argument("--profile")
    status.add_argument("--json", action="store_true", dest="as_json", help="Emit machine-readable JSON status")
    status.add_argument("--local", action="store_true", help="Check local config, token file, and sync state only")
    status.add_argument("--swiftbar", action="store_true", help="Emit a SwiftBar menu from local state")
    status.add_argument("--stale-after", type=int, help="Mark status stale after this many seconds since last success")

    install = subparsers.add_parser("install-agent", help="Install a per-user LaunchAgent")
    install.add_argument("--profile", default="default")
    install.add_argument("--interval", type=int)

    test_agent = subparsers.add_parser("test-agent", help="Run the installed LaunchAgent command with --dry-run")
    test_agent.add_argument("--profile", default="default")

    uninstall = subparsers.add_parser("uninstall-agent", help="Unload and remove the LaunchAgent")
    uninstall.add_argument("--profile", default="default")

    remove = subparsers.add_parser("remove-managed-rule", help="Delete only this profile's managed Cloudflare rules")
    remove.add_argument("--profile", default="default")
    remove.add_argument("--confirm", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if getattr(args, "interval", None) is not None:
            validate_interval(args.interval)
        if args.command == "setup":
            return _setup(args)
        if args.command == "configure":
            return _configure(args)
        if args.command == "sync":
            return _sync(args)
        if args.command == "status":
            return _status(args)
        if args.command == "install-agent":
            return _install_agent(args)
        if args.command == "test-agent":
            return _test_agent(args)
        if args.command == "uninstall-agent":
            return _uninstall_agent(args)
        if args.command == "remove-managed-rule":
            return _remove_managed_rule(args)
        raise CLIError(f"unsupported command: {args.command}")
    except EXPECTED_ERRORS as exc:
        if args.command == "status" and getattr(args, "swiftbar", False):
            print(_render_swiftbar_error(str(exc)))
            return 1
        if args.command == "status" and getattr(args, "as_json", False):
            print(
                json.dumps(
                    {
                        "profile": getattr(args, "profile", None) or "default",
                        "health": "failed",
                        "reason": str(exc),
                        "checked_at": format_iso_utc(),
                        "error": str(exc),
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            return 1
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _setup(args: argparse.Namespace) -> int:
    return run_setup(
        profile=args.profile,
        account_id=args.account_id,
        interval=args.interval,
        ipv6=args.ipv6,
        no_agent=args.no_agent,
        status_func=_status_for_profile,
        dry_run_func=_dry_run_for_profile,
        install_agent_func=_install_agent_for_profile,
    )


def _configure(args: argparse.Namespace) -> int:
    if args.account_id is None and (args.interval is not None or args.ipv6 is not None):
        raise CLIError("--account-id is required with --interval, --ipv6, or --no-ipv6")
    if args.account_id is not None:
        try:
            existing = load_profile_config(args.profile)
        except ConfigError:
            existing = None
        if args.ipv6 is not None:
            ip_versions = ["ipv4", "ipv6"] if args.ipv6 else ["ipv4"]
        elif existing is not None:
            ip_versions = list(existing.ip_versions)
        else:
            ip_versions = ["ipv4"]
        if args.interval is not None:
            interval_seconds = args.interval
        elif existing is not None:
            interval_seconds = existing.interval_seconds
        else:
            interval_seconds = DEFAULT_INTERVAL_SECONDS
        config = ProfileConfig(
            account_id=args.account_id,
            profile=args.profile,
            managed_note_marker=existing.managed_note_marker if existing is not None else None,
            ip_versions=ip_versions,
            interval_seconds=interval_seconds,
            cleanup_duplicates=existing.cleanup_duplicates if existing is not None else True,
        )
    elif args.token_stdin:
        config = load_profile_config(args.profile)
    else:
        raise CLIError("--account-id is required unless updating a token with --token-stdin")
    token: str | None = None
    if args.token_stdin:
        token = validate_token(sys.stdin.read())
    path = save_profile_config(config) if args.account_id is not None else config_path()
    token_status = "unchanged"
    if token is not None:
        store_token(config.profile, token)
        token_status = "file"
    print(f"configured profile={config.profile} config={path} token_source={token_status}")
    return 0


def _redact_secret(text: str, secret: str | None) -> str:
    return text.replace(secret, "[redacted]") if secret else text


def _sync(args: argparse.Namespace) -> int:
    config = load_profile_config(args.profile)
    if args.ipv6 and "ipv6" not in config.ip_versions:
        config.ip_versions.append("ipv6")
    with profile_lock(config.profile):
        token: str | None = None
        try:
            token, source = resolve_token(config.profile)
            if not token:
                raise CLIError("Cloudflare token missing; run configure --token-stdin or set CLOUDFLARE_API_TOKEN")
            current_ips = _detect_current_ips(config.ip_versions)
            client = CloudflareClient(token)
            results = sync_rules(config, client, current_ips, dry_run=args.dry_run)
        except Exception as exc:
            safe_msg = _redact_secret(str(exc), token)
            if not isinstance(exc, EXPECTED_ERRORS):
                safe_msg = f"{type(exc).__name__}: {safe_msg}" if safe_msg else type(exc).__name__
            if not args.dry_run:
                try:
                    record_sync_failure(config.profile, safe_msg)
                except OSError as state_exc:
                    print(f"warning: failed to write sync state: {state_exc}", file=sys.stderr)
            if isinstance(exc, EXPECTED_ERRORS) and safe_msg == str(exc):
                raise
            raise CLIError(safe_msg) from None
        if not args.dry_run:
            try:
                record_sync_success(config.profile, results)
            except OSError as state_exc:
                print(f"warning: failed to write sync state: {state_exc}", file=sys.stderr)
    for result in results:
        print(_format_result(result, token_source=source if args.dry_run else None))
    return 0


def _status(args: argparse.Namespace) -> int:
    stale_after = getattr(args, "stale_after", None)
    if stale_after is not None and stale_after <= 0:
        raise CLIError("--stale-after must be positive")
    swiftbar = bool(getattr(args, "swiftbar", False))
    profile = getattr(args, "profile", None) or (default_profile_name() if swiftbar else "default")
    local = bool(getattr(args, "local", False) or swiftbar)
    payload = _collect_status(profile, stale_after=stale_after, local=local)
    if swiftbar:
        print(_render_swiftbar_menu(payload))
        return 0
    if getattr(args, "as_json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0

    print(f"config_path: {payload['config_path']}")
    print(f"account_id: {payload['account_id']}")
    print(f"token_source: {payload['token_source']}")
    print(f"health: {payload['health']} ({payload['reason']})")
    print(f"last_success_at: {payload['last_success_at'] or 'never'}")
    print(f"stale_after_seconds: {payload['stale_after_seconds']}")
    if payload["last_error"]:
        print(f"last_error: {payload['last_error']}")

    families = payload["families"]
    if local:
        for family in ("ipv4", "ipv6"):
            if families[family]["current_ip"]:
                print(f"last_synced_{family}: {families[family]['current_ip']}")
        return 0

    for family in ("ipv4", "ipv6"):
        info = families[family]
        if info["current_ip"]:
            print(f"current_{family}: {info['current_ip']}")
        else:
            print(f"current_{family}: unavailable ({info['current_ip_error']})")

    if payload["token_source"] == "missing":
        print("managed_rules: skipped (token missing)")
        return 0
    if payload["cloudflare_error"]:
        print(f"managed_rules: error ({payload['cloudflare_error']})")
        return 0

    for family in ("ipv4", "ipv6"):
        info = families[family]
        managed = info["managed_rules"]
        if not managed:
            print(f"managed_{family}: none")
        else:
            for rule in managed:
                matches = str(rule["matches_current"]).lower()
                print(f"managed_{family}: id={rule['id']} value={rule['value']} matches_current={matches}")
        for rule in info["unmanaged_matching_rules"]:
            note = f" notes={_format_detail_value(rule['notes'])}" if rule["notes"] else ""
            print(f"unmanaged_{family}_allow_for_current_ip: id={rule['id']} value={rule['value']}{note}")
    return 0


def _collect_status(
    profile: str,
    *,
    stale_after: int | None = None,
    local: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    checked_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    config = load_profile_config(profile)
    state = load_sync_state(config.profile)
    effective_stale_after = stale_after if stale_after is not None else default_stale_after_seconds(config.interval_seconds)

    cloudflare_error: str | None = None
    try:
        token, source = resolve_token(config.profile)
    except TokenError as exc:
        token, source = None, "error"
        cloudflare_error = str(exc)

    if local:
        recorded = state.families if state else {}
        families_status = {
            family: {
                "configured": family in config.ip_versions,
                "current_ip": (recorded.get(family) or {}).get("current_ip"),
                "current_ip_error": None,
                "cloudflare_ip": None,
                "managed_rules": [],
                "unmanaged_matching_rules": [],
                "covered": None,
            }
            for family in ("ipv4", "ipv6")
        }
    else:
        detected: dict[str, str | None] = {}
        detect_errors: dict[str, str | None] = {}
        for family in ("ipv4", "ipv6"):
            try:
                detected[family] = detect_public_ip(family)
                detect_errors[family] = None
            except IPDetectionError as exc:
                detected[family] = None
                detect_errors[family] = str(exc)

        rules = None
        if token:
            client = CloudflareClient(token)
            try:
                rules = client.list_access_rules(config.account_id)
            except CloudflareAPIError as exc:
                cloudflare_error = str(exc)

        families_status = {}
        for family in ("ipv4", "ipv6"):
            target = "ip6" if family == "ipv6" else "ip"
            current_ip = detected[family]
            managed_items: list[dict[str, Any]] = []
            unmanaged_items: list[dict[str, Any]] = []
            cloudflare_ip: str | None = None
            covered = False
            if rules is not None:
                managed = filter_managed_rules(rules, config.profile, family)
                managed_rule_ids = {rule.id for rule in managed}
                for rule in managed:
                    matches = rule.mode == "whitelist" and rule.target == target and current_ip is not None and rule.value == current_ip
                    managed_items.append(
                        {
                            "id": rule.id,
                            "value": rule.value,
                            "matches_current": matches,
                            "modified_on": rule.modified_on,
                        }
                    )
                    if matches:
                        covered = True
                        cloudflare_ip = rule.value
                if current_ip is not None:
                    for rule in filter_matching_rules(rules, target, current_ip):
                        if rule.id not in managed_rule_ids:
                            unmanaged_items.append(
                                {
                                    "id": rule.id,
                                    "value": rule.value,
                                    "notes": rule.notes,
                                }
                            )
                            covered = True
                            if cloudflare_ip is None:
                                cloudflare_ip = rule.value
                if cloudflare_ip is None and managed:
                    cloudflare_ip = managed[0].value
            families_status[family] = {
                "configured": family in config.ip_versions,
                "current_ip": current_ip,
                "current_ip_error": detect_errors[family],
                "cloudflare_ip": cloudflare_ip,
                "managed_rules": managed_items,
                "unmanaged_matching_rules": unmanaged_items,
                "covered": covered,
            }

    health, reason, age_seconds = evaluate_health(
        state=state,
        configured_families=config.ip_versions,
        families_status=families_status,
        token_source=source,
        cloudflare_error=cloudflare_error,
        stale_after_seconds=effective_stale_after,
        live=not local,
        now=checked_now,
    )

    primary_family = config.ip_versions[0] if local else next(
        (
            family
            for family in config.ip_versions
            if not families_status[family]["current_ip"] or not families_status[family]["covered"]
        ),
        config.ip_versions[0],
    )
    primary = families_status[primary_family]
    return {
        "profile": config.profile,
        "mode": "local" if local else "live",
        "health": health,
        "reason": reason,
        "checked_at": format_iso_utc(checked_now),
        "config_path": str(config_path()),
        "state_path": str(state_path(config.profile)),
        "account_id": mask_account_id(config.account_id),
        "token_source": source,
        "interval_seconds": config.interval_seconds,
        "stale_after_seconds": effective_stale_after,
        "last_attempt_at": state.last_attempt_at if state else None,
        "last_success_at": state.last_success_at if state else None,
        "last_result": state.last_result if state else None,
        "last_error": state.last_error if state else None,
        "age_seconds": age_seconds,
        "current_ip": primary["current_ip"],
        "cloudflare_ip": primary["cloudflare_ip"],
        "ip_matches": None if local else bool(primary["covered"]),
        "cloudflare_error": cloudflare_error,
        "families": families_status,
    }


def _sanitize_swiftbar(text: str) -> str:
    return " ".join(text.replace("|", "/").split())


def _escape_sq(text: str) -> str:
    return text.replace("'", "\\'")


def _format_age(seconds: int | None) -> str:
    if seconds is None:
        return "never"
    if seconds < 0:
        return "in the future"
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit} ago"
    return f"{seconds}s ago"


def _swiftbar_executable() -> str | None:
    if env_bin := os.environ.get("CF_IP_SYNC_BIN"):
        return env_bin
    found = _find_executable()
    return str(found) if found else None


def _render_swiftbar_menu(payload: dict[str, Any]) -> str:
    health = str(payload.get("health") or "failed")
    reason = str(payload.get("reason") or "")
    bar, status_line = _SWIFTBAR_HEADERS.get(health, _SWIFTBAR_HEADERS["failed"])
    lines = [bar, "---", status_line]
    if health != "ok" and reason:
        lines.append(f"Reason: {_sanitize_swiftbar(reason)} | length=60")
    ip = payload.get("current_ip")
    lines.append(f"Last synced IP: {_sanitize_swiftbar(str(ip))}" if ip else "Last synced IP: unknown")
    lines.append(f"Last sync: {_format_age(payload.get('age_seconds'))}")
    last_error = payload.get("last_error") or payload.get("cloudflare_error")
    if last_error and _sanitize_swiftbar(str(last_error)) != _sanitize_swiftbar(reason):
        lines.append(f"Error: {_sanitize_swiftbar(str(last_error))} | color=red length=60")
    lines.append("---")
    if exe := _swiftbar_executable():
        eb, sp = _escape_sq(exe), _sanitize_swiftbar(str(payload["profile"]))
        lines.append(f"Sync Now | sfimage=arrow.clockwise shell='{eb}' param1=sync param2=--profile param3={sp} terminal=false refresh=true")
        lines.append(f"Check Live Status | sfimage=network shell='{eb}' param1=status param2=--profile param3={sp} terminal=true")
    lines.append(f"Open Logs | sfimage=doc.text shell=/usr/bin/open param1='{_escape_sq(str(logs_dir()))}' terminal=false")
    return "\n".join(lines)


def _render_swiftbar_error(reason: str) -> str:
    bar, status_line = _SWIFTBAR_HEADERS["failed"]
    return "\n".join([
        bar,
        "---",
        status_line,
        f"Reason: {_sanitize_swiftbar(reason) or 'unknown error'} | length=60",
        "---",
        f"Open Logs | sfimage=doc.text shell=/usr/bin/open param1='{_escape_sq(str(logs_dir()))}' terminal=false",
    ])


def _install_agent(args: argparse.Namespace) -> int:
    config = load_profile_config(args.profile)
    interval = config.interval_seconds if args.interval is None else validate_interval(args.interval)
    executable = _console_script_path()
    path = install_launch_agent(config.profile, executable, interval)
    if args.interval is not None:
        config.interval_seconds = interval
        save_profile_config(config)
    print(f"installed profile={config.profile} plist={path} interval={interval}")
    return 0


def _test_agent(args: argparse.Namespace) -> int:
    path = plist_path(args.profile)
    print(f"plist: {path}")
    result = run_launch_agent_dry_run(args.profile)
    if result.stdout:
        print(result.stdout, end="")
    if result.stderr:
        print(result.stderr, end="", file=sys.stderr)
    print(f"exit_code: {result.returncode}")
    return int(result.returncode)


def _status_for_profile(profile: str) -> int:
    return _status(argparse.Namespace(profile=profile))


def _dry_run_for_profile(profile: str) -> int:
    return _sync(argparse.Namespace(profile=profile, dry_run=True, ipv6=False))


def _install_agent_for_profile(profile: str, interval: int) -> Path:
    validate_interval(interval)
    config = load_profile_config(profile)
    executable = _console_script_path()
    path = install_launch_agent(config.profile, executable, interval)
    config.interval_seconds = interval
    save_profile_config(config)
    return path


def _uninstall_agent(args: argparse.Namespace) -> int:
    path = uninstall_launch_agent(args.profile)
    print(f"uninstalled profile={args.profile} plist={path}")
    return 0


def _remove_managed_rule(args: argparse.Namespace) -> int:
    if not args.confirm:
        raise CLIError("remove-managed-rule requires --confirm")
    config = load_profile_config(args.profile)
    token, _source = resolve_token(config.profile)
    if not token:
        raise CLIError("Cloudflare token missing; run configure --token-stdin or set CLOUDFLARE_API_TOKEN")
    client = CloudflareClient(token)
    rules = client.list_access_rules(config.account_id, notes=config.managed_note_marker)
    to_delete = []
    for family in ("ipv4", "ipv6"):
        to_delete.extend(filter_managed_rules(rules, config.profile, family))
    seen = set()
    deleted = []
    for rule in to_delete:
        if rule.id in seen:
            continue
        seen.add(rule.id)
        deleted.append(client.delete_access_rule(config.account_id, rule.id))
    if not deleted:
        print(f"removed profile={config.profile} count=0")
    for rule_id in deleted:
        print(f"removed profile={config.profile} rule_id={rule_id}")
    return 0


def _detect_current_ips(families: list[str]) -> dict[str, str]:
    current_ips = {}
    for family in families:
        current_ips[family] = detect_public_ip(family)
    return current_ips


def _format_result(result: SyncResult, token_source: str | None = None) -> str:
    parts = [
        f"family={result.family}",
        f"current_ip={result.current_ip}",
        f"action={result.action}",
    ]
    if result.rule_id:
        parts.append(f"rule_id={result.rule_id}")
    if result.detail:
        parts.append(f"detail={result.detail}")
    if token_source:
        parts.append(f"token_source={token_source}")
    return " ".join(parts)


def _format_detail_value(value: str) -> str:
    return "_".join(value.split())


def _find_executable() -> Path | None:
    path = shutil.which("cf-ip-access-sync")
    if path:
        return Path(path).resolve()
    candidate = Path(sys.argv[0])
    if candidate.is_absolute() and candidate.name == "cf-ip-access-sync":
        return candidate.resolve()
    return None


def _console_script_path() -> Path:
    found = _find_executable()
    if found:
        return found
    raise CLIError("could not find absolute cf-ip-access-sync executable; install with pip first")
