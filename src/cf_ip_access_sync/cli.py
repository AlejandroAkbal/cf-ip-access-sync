from __future__ import annotations

import argparse
import json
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
    load_profile_config,
    mask_account_id,
    save_profile_config,
)
from .ip_detect import IPDetectionError, detect_public_ip
from .keychain import KeychainError, resolve_token, store_token
from .launchd import LaunchAgentError, install_launch_agent, plist_path, run_launch_agent_dry_run, uninstall_launch_agent
from .logging_utils import configure_logging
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


class CLIError(RuntimeError):
    """Raised for expected command-line failures."""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cf-ip-access-sync")
    subparsers = parser.add_subparsers(dest="command", required=True)

    setup = subparsers.add_parser("setup", help="Interactively configure this tool for first use")
    setup.add_argument("--profile", help="Profile name to prefill")
    setup.add_argument("--account-id", help="Cloudflare Account ID to prefill")
    setup.add_argument("--interval", type=int, help="Sync interval in seconds to prefill")
    setup.add_argument("--ipv6", action="store_true", help="Preselect IPv6 syncing")
    setup.add_argument("--no-agent", action="store_true", help="Do not install the LaunchAgent")

    configure = subparsers.add_parser("configure", help="Save profile config and optionally store the token in Keychain")
    configure.add_argument("--account-id", required=True)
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
    except (CLIError, ConfigError, CloudflareAPIError, IPDetectionError, KeychainError, OSError, SetupError, LaunchAgentError, json.JSONDecodeError) as exc:
        if args.command == "status" and getattr(args, "as_json", False):
            error_payload = {
                "profile": getattr(args, "profile", "default"),
                "health": "failed",
                "reason": str(exc),
                "checked_at": format_iso_utc(),
                "error": str(exc),
            }
            print(json.dumps(error_payload, indent=2, sort_keys=True))
            return 1
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 2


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
    families = ["ipv4"]
    if args.ipv6:
        families.append("ipv6")
    config = ProfileConfig(
        account_id=args.account_id,
        profile=args.profile,
        ip_versions=families,
        interval_seconds=args.interval,
        log_level=args.log_level,
    )
    path = save_profile_config(config)
    if args.token_stdin:
        token = sys.stdin.read().strip()
        if not token:
            raise CLIError("--token-stdin was provided but stdin was empty")
        store_token(config.account_id, config.profile, token)
        token_text = "token_source=keychain"
    else:
        token_text = "token_source=unchanged"
    print(f"configured profile={config.profile} config={path} {token_text}")
    return 0


def _sync(args: argparse.Namespace) -> int:
    config = load_profile_config(args.profile)
    configure_logging(config.log_level)
    if args.ipv6 and "ipv6" not in config.ip_versions:
        config.ip_versions.append("ipv6")
    with profile_lock(config.profile):
        try:
            token, source = resolve_token(config.account_id, config.profile)
            if not token:
                raise CLIError("Cloudflare token missing; run configure --token-stdin or set CLOUDFLARE_API_TOKEN")
            current_ips = _detect_current_ips(config.ip_versions)
            client = CloudflareClient(token)
            results = sync_rules(config, client, current_ips, dry_run=args.dry_run)
        except (CLIError, CloudflareAPIError, IPDetectionError, KeychainError, OSError) as exc:
            if not args.dry_run:
                try:
                    record_sync_failure(config.profile, str(exc))
                except OSError as state_exc:
                    print(f"warning: failed to write sync state: {state_exc}", file=sys.stderr)
            raise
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
    payload = _collect_status(args.profile, stale_after=stale_after)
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
    now: datetime | None = None,
) -> dict[str, Any]:
    checked_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    config = load_profile_config(profile)
    state = load_sync_state(config.profile)
    effective_stale_after = stale_after if stale_after is not None else default_stale_after_seconds(config.interval_seconds)

    cloudflare_error: str | None = None
    try:
        token, source = resolve_token(config.account_id, config.profile)
    except KeychainError as exc:
        token, source = None, "error"
        cloudflare_error = str(exc)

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

    families_status: dict[str, dict[str, Any]] = {}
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
        now=checked_now,
    )

    primary_family = next(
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
        "ip_matches": bool(primary["covered"]),
        "cloudflare_error": cloudflare_error,
        "families": families_status,
    }


def _install_agent(args: argparse.Namespace) -> int:
    config = load_profile_config(args.profile)
    interval = args.interval or config.interval_seconds
    if args.interval:
        config.interval_seconds = args.interval
        save_profile_config(config)
    executable = _console_script_path()
    path = install_launch_agent(config.profile, executable, interval)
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
    config = load_profile_config(profile)
    config.interval_seconds = interval
    save_profile_config(config)
    executable = _console_script_path()
    return install_launch_agent(config.profile, executable, interval)


def _uninstall_agent(args: argparse.Namespace) -> int:
    path = uninstall_launch_agent(args.profile)
    print(f"uninstalled profile={args.profile} plist={path}")
    return 0


def _remove_managed_rule(args: argparse.Namespace) -> int:
    if not args.confirm:
        raise CLIError("remove-managed-rule requires --confirm")
    config = load_profile_config(args.profile)
    token, _source = resolve_token(config.account_id, config.profile)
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


def _console_script_path() -> Path:
    path = shutil.which("cf-ip-access-sync")
    if path:
        return Path(path).resolve()
    candidate = Path(sys.argv[0])
    if candidate.is_absolute() and candidate.name == "cf-ip-access-sync":
        return candidate.resolve()
    raise CLIError("could not find absolute cf-ip-access-sync executable; install with pip first")
