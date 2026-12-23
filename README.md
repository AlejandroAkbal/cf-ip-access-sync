# cf-ip-access-sync

Keep your current Mac public IP allowed in Cloudflare with one account-level IP Access Rule.

`cf-ip-access-sync` is a small macOS CLI for laptops with changing public IPs. It detects your current public IP, stores your Cloudflare API token in a `0600` per-profile token file, and creates or updates a Cloudflare account-level IP Access Rule using:

```text
mode = whitelist
configuration.target = ip   # IPv4
configuration.target = ip6  # IPv6, optional
```

It intentionally does not use Zero Trust Access, DNS DDNS, or WAF IP Lists.

## What You Get

- Account-wide Cloudflare Allow rule for your current laptop IP.
- Safe IP changes by recreating the managed rule when your public IP changes.
- Zero-prompt token storage in a `0600` file (`~/Library/Application Support/cf-ip-access-sync/<profile>.token`) or `CLOUDFLARE_API_TOKEN` env var, never in `config.json`.
- A per-user LaunchAgent for automatic background sync while logged in.
- Dry-run and status commands before touching Cloudflare.
- Duplicate cleanup that only touches rules with this tool's exact managed marker.

## Important Safety Note

Cloudflare account-level Allow rules are broad. They can bypass many Cloudflare security checks for the allowed source IP across websites in the account. Use the smallest practical Cloudflare token scope, keep this tool's marker intact, and remove the managed rule when you no longer need it.

This tool will only modify or delete rules whose notes contain the exact managed marker for the selected profile and IP family:

```text
cf-ip-access-sync profile=work managed=true family=ipv4
```

It will not delete manually created rules or rules that merely contain `cf-ip-access-sync` without the exact marker.

## Quick Start

### 1. Install the CLI

Install with [`uv`](https://docs.astral.sh/uv/) using a uv-managed Python so Homebrew Python upgrades or removals cannot break the LaunchAgent's interpreter:

```bash
brew install uv
uv python install 3.12
uv tool install --python-preference only-managed --python 3.12 \
  "git+https://github.com/AlejandroAkbal/cf-ip-access-sync.git"
```

Why not a Homebrew-linked `.venv` or default `pipx`? On macOS, `brew upgrade` replaces `/opt/homebrew/opt/python@3.x` paths, leaving virtualenv symlinks dangling so `launchd` fails to spawn the process silently with exit code `78` (`posix_spawn` ENOENT) and empty logs. Pinning `--python-preference only-managed` keeps the interpreter inside `uv`'s standalone toolchain directory, isolated from Homebrew.

For local development from a checkout:

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'
```

Check that the command is available:

```bash
cf-ip-access-sync --help
```

### 2. Create the Cloudflare Token

Open the API Tokens page:

<https://dash.cloudflare.com/profile/api-tokens>

Create a custom token with these values:

```text
Token name: cf-ip-access-sync work
Permission: Account -> Account Firewall Access Rules -> Edit
Account Resources: Include -> <your Cloudflare account>
```

Copy the token secret once. Cloudflare only shows it at creation time.

You also need the Cloudflare Account ID for the same account. Use the Account ID, not a Zone ID. If you do not know where it is, see Cloudflare's account ID guide:

<https://developers.cloudflare.com/fundamentals/account/find-account-and-zone-ids/>

### 3. Run Setup

Run:

```bash
cf-ip-access-sync setup
```

Setup prompts for the Account ID and token, stores the token in a `0600` file, saves local config, shows current status, runs a dry run, and then asks before installing automatic background sync.

Useful defaults:

```text
profile: work
ip family: IPv4
sync interval: 900 seconds
LaunchAgent: install after successful dry run
```

You can prefill common values:

```bash
cf-ip-access-sync setup --profile work --account-id '<cloudflare_account_id>'
```

Typical dry-run output:

```text
family=ipv4 current_ip=<your_public_ipv4> action=dry_run detail=would_create
```

When setup installs automatic sync, it writes:

```text
~/Library/LaunchAgents/com.cf-ip-access-sync.work.plist
```

Logs go to:

```text
~/Library/Logs/cf-ip-access-sync/work.out.log
~/Library/Logs/cf-ip-access-sync/work.err.log
```

The LaunchAgent uses `RunAtLoad = true`. With the setup default, `StartInterval = 900`, so it runs at login and then every fifteen minutes while your user session is active.

## Scripted Setup

For non-interactive setup, keep using `configure --token-stdin`. Do not paste the token directly into your shell history as a bare command argument.

```bash
printf '%s' '<cloudflare_api_token>' | cf-ip-access-sync configure \
  --profile work \
  --account-id '<cloudflare_account_id>' \
  --interval 900 \
  --token-stdin

cf-ip-access-sync sync --profile work --dry-run
cf-ip-access-sync install-agent --profile work --interval 900
```

## Daily Use

Check current state (human-readable or machine-readable JSON):

```bash
cf-ip-access-sync status --profile work
cf-ip-access-sync status --profile work --local --json
```

`status` computes an overall `health` (`ok`, `stale`, or `failed`) from the current public IP, Cloudflare's managed rule, and the local sync state file. Pass `--local` for a fast offline check (config, `0600` token file, and sync state freshness) without network calls. If the last successful sync timestamp is older than `2 * interval_seconds + 60` seconds (or `--stale-after <seconds>`), health becomes `stale` even if the IP has not changed.

## Menu Bar Status (SwiftBar)

To keep sync health visible in the macOS menu bar independently of the LaunchAgent, use [SwiftBar](https://github.com/swiftbar/SwiftBar) with the bundled plugin (`integrations/swiftbar/cf-ip-access-sync.1m.sh`):

```bash
brew install --cask swiftbar
mkdir -p ~/.config/swiftbar
curl -fsSL https://raw.githubusercontent.com/AlejandroAkbal/cf-ip-access-sync/main/integrations/swiftbar/cf-ip-access-sync.1m.sh \
  -o ~/.config/swiftbar/cf-ip-access-sync.1m.sh
chmod +x ~/.config/swiftbar/cf-ip-access-sync.1m.sh
```

Point SwiftBar at `~/.config/swiftbar` on first launch. The plugin refreshes every minute and runs `cf-ip-access-sync status --local --swiftbar` (no network or Keychain calls every minute; falls back to the red icon if the CLI is missing, fails, or hangs):

- Monochrome Cloudflare cloud (`templateImage`): last recorded sync succeeded and is within the staleness limit — icon-only, adapts to Light/Dark mode.
- Orange Cloudflare cloud with `!` triangle badge (`image`): last successful sync is missing, in the future, or older than the staleness limit.
- Red Cloudflare cloud with `×` circle badge (`image`): last sync failed, token file is missing or has insecure permissions, config is corrupt, or the CLI failed to run.

The embedded Retina (`52×36` px at 144 DPI / `26×18` pt) icons are derived from [Simple Icons](https://github.com/simple-icons/simple-icons) (`cloudflare.svg`, CC0-1.0). Cloudflare and the Cloudflare logo are trademarks and/or registered trademarks of Cloudflare, Inc.; this project is not affiliated with or endorsed by Cloudflare, Inc.

Because the menu checks local state every minute instead of querying Cloudflare, a changed IP or deleted rule can still show OK for up to one sync interval plus 1 minute while the LaunchAgent is running, or up to `2 * interval_seconds + 60` seconds plus 1 minute (about 32 minutes at the 900 s default, or 12 minutes at 300 s) if the LaunchAgent stops.

The dropdown displays **Last synced IP** and **Last sync** age, with **Sync Now** to run an immediate sync and **Check Live Status** to verify live against Cloudflare in Terminal.

After sleep longer than the staleness limit, the icon can stay orange for up to one sync interval (or turn red if the first sync runs before the network is back) until the next successful sync or **Sync Now**.

Optional environment overrides for the plugin:

- `CF_IP_SYNC_PROFILE`: profile name (defaults to the sole configured profile in `config.json`, or `default`).
- `CF_IP_SYNC_BIN`: explicit path to `cf-ip-access-sync`.
- `CF_IP_SYNC_STALE_AFTER`: override staleness threshold in seconds.

Run a manual sync:

```bash
cf-ip-access-sync sync --profile work
```

Preview a manual sync:

```bash
cf-ip-access-sync sync --profile work --dry-run
```

Test the installed LaunchAgent command without changing Cloudflare:

```bash
cf-ip-access-sync test-agent --profile work
```

This reads the installed plist, runs its exact `ProgramArguments` with `--dry-run`, and uses a sparse launchd-like environment instead of your interactive shell environment. It is the best local check that automatic sync can find the executable, config, token file, and network access.

Enable IPv6 for one run:

```bash
cf-ip-access-sync sync --profile work --ipv6
```

Uninstall the LaunchAgent:

```bash
cf-ip-access-sync uninstall-agent --profile work
```

Remove only this profile's managed Cloudflare rules:

```bash
cf-ip-access-sync remove-managed-rule --profile work --confirm
```

## IPv4 and IPv6

IPv4 is the default because it matches the usual manual workflow: allowlist the public IPv4 address of the laptop's current network.

If Cloudflare still challenges you after IPv4 is allowlisted, your browser may be reaching Cloudflare over IPv6. Run:

```bash
cf-ip-access-sync sync --profile work --ipv6
```

IPv6 rules use the same profile safety model, but with this marker:

```text
cf-ip-access-sync profile=work managed=true family=ipv6
```

## How It Works

1. Acquires a per-profile lock file so two syncs do not race.
2. Reads non-secret config from Application Support.
3. Reads the token from `CLOUDFLARE_API_TOKEN` or `~/Library/Application Support/cf-ip-access-sync/<profile>.token` (`0600`).
4. Detects the current public IP with multiple public IP resolvers.
5. Lists account-level Cloudflare IP Access Rules.
6. Filters locally by the exact managed note marker.
7. Creates, recreates, leaves unchanged, or safely cleans up duplicate managed rules.

The Cloudflare API base URL is:

```text
https://api.cloudflare.com/client/v4
```

The account-level endpoint is:

```text
/accounts/{account_id}/firewall/access_rules/rules
```

## Files Created on Your Mac

Config:

```text
~/Library/Application Support/cf-ip-access-sync/config.json
```

Lock file:

```text
~/Library/Application Support/cf-ip-access-sync/<profile>.lock
```

Sync state file (last attempt, last success timestamp, last error):

```text
~/Library/Application Support/cf-ip-access-sync/<profile>.state.json
```

LaunchAgent:

```text
~/Library/LaunchAgents/com.cf-ip-access-sync.<profile>.plist
```

Logs:

```text
~/Library/Logs/cf-ip-access-sync/<profile>.out.log
~/Library/Logs/cf-ip-access-sync/<profile>.err.log
```

Token file (`0600` in a `0700` dir; never in `config.json`, avoids macOS Keychain prompts under LaunchAgents):

```text
~/Library/Application Support/cf-ip-access-sync/<profile>.token
```

## Troubleshooting

### `401` or `403` from Cloudflare

Check:

- The token has `Account -> Account Firewall Access Rules -> Edit`.
- The token is scoped to the right Cloudflare account.
- You configured the Account ID, not a Zone ID.
- The token has not expired or been rolled.

Token docs: <https://developers.cloudflare.com/fundamentals/api/get-started/create-token/>

### `firewallaccessrules.api.duplicate_of_existing`

Cloudflare already has an IP Access Rule for the same IP address. Check:

```bash
cf-ip-access-sync status --profile work
```

If the output shows `unmanaged_ipv4_allow_for_current_ip`, the current IP is already allowed by a rule that does not contain this tool's managed marker. You can leave it as-is, delete the manual rule and rerun sync, or edit the existing rule's note to this tool's marker if you want this tool to manage it.

### No Public IP Detected

The tool aborts without changing Cloudflare if IP detection fails.

Try:

```bash
curl https://api.ipify.org
curl https://ipv4.icanhazip.com
curl https://checkip.amazonaws.com
```

If all fail, your network may be blocking these resolvers.

### IPv6 Still Gets Challenged

Check whether your network has IPv6:

```bash
curl https://api6.ipify.org
```

If it returns an IPv6 address, run:

```bash
cf-ip-access-sync sync --profile work --ipv6
```

### LaunchAgent Is Not Running

Test the installed LaunchAgent command:

```bash
cf-ip-access-sync test-agent --profile work
```

Inspect launchd:

```bash
launchctl print gui/$(id -u)/com.cf-ip-access-sync.work
```

Check logs:

```bash
tail -n 100 ~/Library/Logs/cf-ip-access-sync/work.err.log
tail -n 100 ~/Library/Logs/cf-ip-access-sync/work.out.log
```

Reload:

```bash
cf-ip-access-sync uninstall-agent --profile work
cf-ip-access-sync install-agent --profile work --interval 900
```

### Token Missing or Migrating from Keychain

Store or update the token for an existing profile without changing its other settings:

```bash
read -rs T; printf '%s' "$T" | cf-ip-access-sync configure --profile work --token-stdin; unset T
```

To migrate an existing Keychain install (replace `work` with your profile name):

1. Create a second Cloudflare token. Keep the old token and the Keychain item until step 7.
2. Install the new CLI. Automatic syncs fail until step 3; your Cloudflare rule is not changed.
3. Store the new token (no macOS prompt, works over SSH):
   ```bash
   read -rs T; printf '%s' "$T" | cf-ip-access-sync configure --profile work --token-stdin; unset T
   ```
4. Verify the LaunchAgent dry run shows `token_source=file` and exits 0 (a dry run does not clear a recorded failure):
   ```bash
   cf-ip-access-sync test-agent --profile work
   ```
5. Trigger a real sync and confirm `status --profile work` shows a new `last_success_at` and `matches_current=true`:
   ```bash
   launchctl kickstart -k gui/$(id -u)/com.cf-ip-access-sync.work
   cf-ip-access-sync status --profile work
   ```
6. Install the SwiftBar plugin and wait for one more automatic sync to succeed.
7. Only after that automatic sync succeeds, delete the old Keychain item as a separate step and revoke the old token:
   ```bash
   security delete-generic-password -s "cf-ip-access-sync:work"
   ```

To reuse the old token instead of creating a second one, run `security find-generic-password -s "cf-ip-access-sync:work" -w` at the Mac's screen (expect a password prompt there; over SSH it will usually fail), pipe it into step 3, and still run step 7 separately only after step 6 succeeds.

If the token file permissions are too open, fix them with:

```bash
chmod 600 ~/Library/Application\ Support/cf-ip-access-sync/<profile>.token
```

For a one-off override, set `CLOUDFLARE_API_TOKEN='<cloudflare_api_token>'`.

## Development

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'
pytest -q
```

The test suite covers IP validation, rule selection safety, Cloudflare payloads, duplicate cleanup, dry-run behavior, and LaunchAgent plist generation.
