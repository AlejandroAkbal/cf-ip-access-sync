from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import sys
from typing import Any

from .cloudflare import CloudflareAPIError, CloudflareClient
from .config import (
    ConfigError, DEFAULT_INTERVAL_SECONDS, ProfileConfig,
    config_path, load_profile_config, mask_account_id, save_profile_config,
)
from .ip_detect import IPDetectionError, detect_public_ip
from .launchd import (
    LaunchAgentError, install_launch_agent, plist_path,
    run_launch_agent_dry_run, uninstall_launch_agent,
)
from .logging_utils import configure_logging
from .setup import SetupError, run_setup
from .state import (
    default_stale_after_seconds, evaluate_health, format_iso_utc,
    load_sync_state, record_sync_failure, record_sync_success, state_path,
)
from .sync import SyncResult, filter_managed_rules, filter_matching_rules, profile_lock, sync_rules
from .token import TokenError, resolve_token, store_token


class CLIError(RuntimeError):
    """Raised for expected command-line failures."""


EXPECTED_ERRORS = (
    CLIError, ConfigError, CloudflareAPIError, IPDetectionError,
    TokenError, OSError, SetupError, LaunchAgentError, json.JSONDecodeError,
)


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
    configure.add_argument("--interval", type=int, default=DEFAULT_INTERVAL_SECONDS)
    configure.add_argument("--log-level", default="INFO")
    configure.add_argument("--ipv6", action="store_true", help="Enable IPv6 syncing in the saved profile")

    sync = subparsers.add_parser("sync", help="Perform one idempotent sync")
    sync.add_argument("--profile", default="default")
    sync.add_argument("--dry-run", action="store_true")
    sync.add_argument("--ipv6", action="store_true", help="Also sync IPv6 for this run")

    status = subparsers.add_parser("status", help="Show local and Cloudflare managed-rule state")
    status.add_argument("--profile", default="default")
    status.add_argument("--json", action="store_true", dest="as_json", help="Emit machine-readable JSON status")
    status.add_argument("--local", action="store_true", help="Check local config, token file, and sync state only")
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
    args = build_parser().parse_args(argv)
    handlers = {
        "setup": _setup,
        "configure": _configure,
        "sync": _sync,
        "status": _status,
        "install-agent": _install_agent,
        "test-agent": _test_agent,
        "uninstall-agent": _uninstall_agent,
        "remove-managed-rule": _remove_managed_rule,
    }
    try:
        return handlers[args.command](args)
    except EXPECTED_ERRORS as exc:
        if args.command == "status" and getattr(args, "as_json", False):
            print(json.dumps({
                "profile": getattr(args, "profile", "default"),
                "health": "failed",
                "reason": str(exc),
                "checked_at": format_iso_utc(),
                "error": str(exc),
            }, indent=2, sort_keys=True))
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
        status_func=lambda p: _status(argparse.Namespace(profile=p)),
        dry_run_func=lambda p: _sync(argparse.Namespace(profile=p, dry_run=True, ipv6=False)),
        install_agent_func=_install_agent_for_profile,
    )


def _configure(args: argparse.Namespace) -> int:
    token: str | None = None
    if args.token_stdin:
        token = sys.stdin.read().strip()
        if not token:
            raise CLIError("--token-stdin was provided but stdin was empty")

    if args.account_id:
        config = ProfileConfig(
            account_id=args.account_id,
            profile=args.profile,
            ip_versions=["ipv4", "ipv6"] if args.ipv6 else ["ipv4"],
            interval_seconds=args.interval,
            log_level=args.log_level,
        )
        path = save_profile_config(config)
    elif args.token_stdin:
        config = load_profile_config(args.profile)
        path = config_path()
    else:
        raise CLIError("--account-id is required unless updating a token with --token-stdin")

    if token is not None:
        store_token(config.profile, token)
    token_text = "token_source=file" if token is not None else "token_source=unchanged"
    print(f"configured profile={config.profile} config={path} {token_text}")
    return 0


def _sync(args: argparse.Namespace) -> int:
    config = load_profile_config(args.profile)
    configure_logging(config.log_level)
    if args.ipv6 and "ipv6" not in config.ip_versions:
        config.ip_versions.append("ipv6")
    with profile_lock(config.profile):
        try:
            token, source = resolve_token(config.profile)
            if not token:
                raise CLIError("Cloudflare token missing; run configure --token-stdin or set CLOUDFLARE_API_TOKEN")
            current_ips = {family: detect_public_ip(family) for family in config.ip_versions}
            results = sync_rules(config, CloudflareClient(token), current_ips, dry_run=args.dry_run)
        except (CLIError, CloudflareAPIError, IPDetectionError, TokenError, OSError) as exc:
            if not args.dry_run:
                _try_record_state(lambda: record_sync_failure(config.profile, str(exc)))
            raise
        if not args.dry_run:
            _try_record_state(lambda: record_sync_success(config.profile, results))
    for result in results:
        print(_format_result(result, token_source=source if args.dry_run else None))
    return 0


def _try_record_state(writer) -> None:
    try:
        writer()
    except OSError as exc:
        print(f"warning: failed to write sync state: {exc}", file=sys.stderr)


def _status(args: argparse.Namespace) -> int:
    stale_after = getattr(args, "stale_after", None)
    if stale_after is not None and stale_after <= 0:
        raise CLIError("--stale-after must be positive")
    local = bool(getattr(args, "local", False))
    payload = _collect_status(args.profile, stale_after=stale_after, local=local)
    if getattr(args, "as_json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0

    for label, value in (
        ("config_path", payload["config_path"]),
        ("account_id", payload["account_id"]),
        ("token_source", payload["token_source"]),
        ("health", f"{payload['health']} ({payload['reason']})"),
        ("last_success_at", payload["last_success_at"] or "never"),
        ("stale_after_seconds", payload["stale_after_seconds"]),
    ):
        print(f"{label}: {value}")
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
        val = info["current_ip"] or f"unavailable ({info['current_ip_error']})"
        print(f"current_{family}: {val}")

    if payload["token_source"] == "missing":
        print("managed_rules: skipped (token missing)")
        return 0
    if payload["cloudflare_error"]:
        print(f"managed_rules: error ({payload['cloudflare_error']})")
        return 0

    for family in ("ipv4", "ipv6"):
        info = families[family]
        for rule in info["managed_rules"] or [None]:
            if rule is None:
                print(f"managed_{family}: none")
            else:
                matches = str(rule["matches_current"]).lower()
                print(f"managed_{family}: id={rule['id']} value={rule['value']} matches_current={matches}")
        for rule in info["unmanaged_matching_rules"]:
            note = f" notes={'_'.join(rule['notes'].split())}" if rule["notes"] else ""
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
        token, source, cloudflare_error = None, "error", str(exc)

    if local:
        recorded = state.families if state else {}
        families_status = {
            family: {
                "configured": family in config.ip_versions,
                "current_ip": (recorded.get(family) or {}).get("current_ip"),
                "current_ip_error": None,
                "cloudflare_ip": (recorded.get(family) or {}).get("current_ip") if state and state.last_result == "ok" else None,
                "managed_rules": [],
                "unmanaged_matching_rules": [],
                "covered": None,
            }
            for family in ("ipv4", "ipv6")
        }
    else:
        families_status, api_error = _live_families_status(config, token)
        cloudflare_error = cloudflare_error or api_error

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
        (f for f in config.ip_versions if not families_status[f]["current_ip"] or not families_status[f]["covered"]),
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


def _live_families_status(config: ProfileConfig, token: str | None) -> tuple[dict[str, dict[str, Any]], str | None]:
    detected: dict[str, str | None] = {}
    detect_errors: dict[str, str | None] = {}
    for family in ("ipv4", "ipv6"):
        try:
            detected[family], detect_errors[family] = detect_public_ip(family), None
        except IPDetectionError as exc:
            detected[family], detect_errors[family] = None, str(exc)

    rules, api_error = None, None
    if token:
        try:
            rules = CloudflareClient(token).list_access_rules(config.account_id)
        except CloudflareAPIError as exc:
            api_error = str(exc)

    families_status: dict[str, dict[str, Any]] = {}
    for family in ("ipv4", "ipv6"):
        target = "ip6" if family == "ipv6" else "ip"
        current_ip = detected[family]
        managed_items, unmanaged_items = [], []
        cloudflare_ip, covered = None, False
        if rules is not None:
            managed = filter_managed_rules(rules, config.profile, family)
            managed_ids = {rule.id for rule in managed}
            for rule in managed:
                matches = rule.mode == "whitelist" and rule.target == target and current_ip is not None and rule.value == current_ip
                managed_items.append({"id": rule.id, "value": rule.value, "matches_current": matches, "modified_on": rule.modified_on})
                if matches:
                    covered, cloudflare_ip = True, rule.value
            if current_ip is not None:
                for rule in filter_matching_rules(rules, target, current_ip):
                    if rule.id not in managed_ids:
                        unmanaged_items.append({"id": rule.id, "value": rule.value, "notes": rule.notes})
                        covered = True
                        cloudflare_ip = cloudflare_ip or rule.value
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
    return families_status, api_error


def _install_agent(args: argparse.Namespace) -> int:
    config = load_profile_config(args.profile)
    interval = args.interval or config.interval_seconds
    path = _install_agent_for_profile(config.profile, interval)
    print(f"installed profile={config.profile} plist={path} interval={interval}")
    return 0


def _install_agent_for_profile(profile: str, interval: int) -> Path:
    config = load_profile_config(profile)
    if config.interval_seconds != interval:
        config.interval_seconds = interval
        save_profile_config(config)
    return install_launch_agent(config.profile, _console_script_path(), interval)


def _test_agent(args: argparse.Namespace) -> int:
    print(f"plist: {plist_path(args.profile)}")
    result = run_launch_agent_dry_run(args.profile)
    if result.stdout:
        print(result.stdout, end="")
    if result.stderr:
        print(result.stderr, end="", file=sys.stderr)
    print(f"exit_code: {result.returncode}")
    return int(result.returncode)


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
    seen: set[str] = set()
    deleted: list[str] = []
    for family in ("ipv4", "ipv6"):
        for rule in filter_managed_rules(rules, config.profile, family):
            if rule.id not in seen:
                seen.add(rule.id)
                deleted.append(client.delete_access_rule(config.account_id, rule.id))
    if not deleted:
        print(f"removed profile={config.profile} count=0")
    for rule_id in deleted:
        print(f"removed profile={config.profile} rule_id={rule_id}")
    return 0


def _format_result(result: SyncResult, token_source: str | None = None) -> str:
    parts = [f"family={result.family}", f"current_ip={result.current_ip}", f"action={result.action}"]
    if result.rule_id:
        parts.append(f"rule_id={result.rule_id}")
    if result.detail:
        parts.append(f"detail={result.detail}")
    if token_source:
        parts.append(f"token_source={token_source}")
    return " ".join(parts)


def _console_script_path() -> Path:
    path = shutil.which("cf-ip-access-sync")
    if path:
        return Path(path).resolve()
    candidate = Path(sys.argv[0])
    if candidate.is_absolute() and candidate.name == "cf-ip-access-sync":
        return candidate.resolve()
    raise CLIError("could not find absolute cf-ip-access-sync executable; install with pip first")
