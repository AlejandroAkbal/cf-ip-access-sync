#!/usr/bin/env bash
# <xbar.title>Cloudflare IP Access Sync</xbar.title>
# <xbar.version>v2.0</xbar.version>
# <xbar.desc>Shows cf-ip-access-sync health from local state without network or Keychain calls.</xbar.desc>
# <swiftbar.hideAbout>true</swiftbar.hideAbout>
# <swiftbar.hideRunInTerminal>true</swiftbar.hideRunInTerminal>
# <swiftbar.hideLastUpdated>true</swiftbar.hideLastUpdated>
# <swiftbar.hideDisablePlugin>true</swiftbar.hideDisablePlugin>
# <swiftbar.hideSwiftBar>false</swiftbar.hideSwiftBar>

set -u
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"

LOGS_DIR="$HOME/Library/Logs/cf-ip-access-sync"
TIMEOUT="${CF_IP_SYNC_TIMEOUT:-10}"

fail() {
  local reason escaped_logs
  reason="$(printf '%s' "$1" | tr '|\r\n\t' '/   ' | tr -s ' ' | sed 's/^ //; s/ $//')"
  escaped_logs="$(printf '%s' "$LOGS_DIR" | sed "s/'/\\\\'/g")"
  printf ':xmark.shield.fill: | sfcolor=red\n---\n'
  printf ':xmark.octagon.fill: Cloudflare IP Sync — Failed | sfcolor=red color=red\n'
  printf 'Reason: %s | length=60\n---\n' "${reason:-unknown error}"
  printf "Open Logs | sfimage=doc.text shell=/usr/bin/open param1='%s' terminal=false\n" "$escaped_logs"
  exit 0
}

BIN="${CF_IP_SYNC_BIN:-$(command -v cf-ip-access-sync || true)}"
[[ -n "$BIN" ]] || fail "cf-ip-access-sync executable not found"

args=(status --local --swiftbar)
[[ -n "${CF_IP_SYNC_PROFILE:-}" ]] && args+=(--profile "$CF_IP_SYNC_PROFILE")
[[ -n "${CF_IP_SYNC_STALE_AFTER:-}" ]] && args+=(--stale-after "$CF_IP_SYNC_STALE_AFTER")

tmp="$(mktemp -d)" || fail "failed to create temp dir"
trap 'rm -rf "$tmp"' EXIT

CF_IP_SYNC_BIN="$BIN" "$BIN" "${args[@]}" >"$tmp/out" 2>"$tmp/err" &
pid=$!
(
  spid=""
  trap '[ -n "$spid" ] && kill "$spid" 2>/dev/null; exit 0' TERM
  sleep "$TIMEOUT" &
  spid=$!
  wait "$spid" 2>/dev/null
  : >"$tmp/timeout"
  kill -TERM "$pid" 2>/dev/null || true
  sleep 1 &
  spid=$!
  wait "$spid" 2>/dev/null
  kill -KILL "$pid" 2>/dev/null || true
) >/dev/null 2>&1 </dev/null &
wd=$!

wait "$pid" 2>/dev/null
rc=$?
kill "$wd" 2>/dev/null || true
wait "$wd" 2>/dev/null || true

[[ ! -e "$tmp/timeout" ]] || fail "status timed out after ${TIMEOUT}s"

first=""
IFS= read -r first <"$tmp/out" || true
if [[ $rc -eq 0 && -n "$first" && "$first" != "---" ]] && grep -qx -- '---' "$tmp/out"; then
  cat "$tmp/out"
  exit 0
fi

if [[ $rc -ne 0 && "$first" == :xmark.shield.fill:* ]] && grep -qx -- '---' "$tmp/out"; then
  cat "$tmp/out"
  exit 0
fi

err="$(awk 'NF{line=$0} END{print line}' "$tmp/err" 2>/dev/null || true)"
fail "${err:-status exited with code $rc}"
