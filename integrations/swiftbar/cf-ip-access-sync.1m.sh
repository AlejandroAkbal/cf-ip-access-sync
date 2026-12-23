#!/usr/bin/env bash
# <xbar.title>Cloudflare IP Access Sync</xbar.title>
# <xbar.version>v2.1</xbar.version>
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

# Embedded 52x36px (26x18pt @ 144 DPI) PNGs derived from Simple Icons cloudflare.svg (CC0-1.0);
# Cloudflare and the Cloudflare logo are trademarks of Cloudflare, Inc.
ICON_OK_B64='iVBORw0KGgoAAAANSUhEUgAAADQAAAAkCAYAAADGrhlwAAAACXBIWXMAABYlAAAWJQFJUiTwAAABWElEQVR42u2Y7W2DMBCGH6QOQDfIBmWDZoO2G7BB2YBsUjpB0wlIJyAbkA1oJ3D/nCVEzDfGIPmVTkgoiHvMvXd2wMvLy8trRwpWeMcLcASixv0L8A1c97JYKVABqidK4HXLIJEkqUbGFxBuEaaaAKOj2BLUYSaMjnwrQPkCMDpOLr5GvTTiBWGUfOlVSu+9YfhKulm+MJACEtswHxaS7msQ1pSsDKOAm5RdCjwbBvMsFQ6AToaFLAVwtr+UgzgA546mcdwTUDbwvfHYqW+rg3XFb62khrT3Xm+Fsq9yUWbXhj+ysTuLwABTSP3a0E/L/ZscJzJDPon4JQSeWp5/E7/dAeUjzdb22z9L5xwNFTf882nyU+yozHTZRIbk04EjwziEzw6B9IyZc6a689BqG8IOPcq1nJBLsIXhaVrljGnbJAAeBnSgtXSrHU3G5nLx/3d5eXl57VL/pqIGmA3cI48AAAAASUVORK5CYII='
ICON_STALE_B64='iVBORw0KGgoAAAANSUhEUgAAADQAAAAkCAYAAADGrhlwAAAACXBIWXMAABYlAAAWJQFJUiTwAAADOUlEQVR42u2YsY4TVxSGv7trRUIYZ6LQQMPZjlRsRYujvIDzBJgHiGxqij1LQzpvitSYvMA6bYSEaShQpN1VilWKyDdSoFvh9YwEWg9zU8zYGszYHju2Y0t7mhnpzh3ff85//vMfw2Wsd5h1P2CgsuvgqYGfimqbGw3IqXg+HBkQgALsXFFrJ+3ZWuvsQH0ABiCEpxubofcq0o+z440sfXtNbXvjMhRCw4B3eub44bcLntsopuGULK0lIF+lDFQAfv69z/POR3581R9QSgKV+qZlqDG46V3E1zd+NFyMYM+peBsBKFCpArtTCt8LQLPWCsss6hBqyeHKI8stY2hfdTwzarsjMt3IqVS1QKVZVHu81Ay9VxFf5TCEDlDPAANQcY4DHzrnunN3RKY/odLdG/ERv5Ptz/tUippLke1ApRol6pSrcYItqd1JZbST9dzpmeObr824d3xfUttaeIYClWpiUby8ewzYaU3z9MzR+jMcyvYkAVkYIF+l7HJ08Yz4KiXTWdTkyas+v/wR8qh9Me6jiK+iCwU0JxiAO75KY9L+AdVuFs2k368NZHymGnIqXrDFHYBCxN9X1NoB1ZYp5a/fRty+vkXpi4n0fVhUe1DIDQT2AqgTDTlPT6UZQXnxhtD8A+6vodLdzEWkdu4+FMCLrGZnoLqUsQEXltSWlzLgJQW3t2LDcFKASgg1DF0DdtvxctoslAtQT6WTnklWNEY/HNM420mtHM9tTlcNBuAqNF3itkei7OAo2JfaJrnt/cTf3RtbY46DdO+Zak6DfbnvHBU3ptkts3aKcJDQ7dzAlxOe3eupHKdtz2eAApXdCA6di2m2yvncwbNrUB+4bwNNYrc+bW5qZYpCAubFDF7sBOj+Bwzt5ADdbWhlKVhPpWJGxg8HYuBWCsCD9N9bhdQUeDiLscRwmLpvz6VmEeeTFKuktuU/lnfEfRDjEBxVUoAS8Wh+kqFApZ41W6yIat2tWIqbI8Nhg2ylGzuCDFXO5di4xJ7jRamPGahU+3BEzjONtpUB5e79nzptwHMq3gfwwnimmjvWpg8Ztd1wPtd+kpWhX5lFEBYf7VRNv5wxuy0u4zIuY2HxLxzONHTmfsyfAAAAAElFTkSuQmCC'
ICON_FAILED_B64='iVBORw0KGgoAAAANSUhEUgAAADQAAAAkCAYAAADGrhlwAAAACXBIWXMAABYlAAAWJQFJUiTwAAAEKklEQVR42u1YzW8bdRB9s+u2xJHWjgRIcSLVH1035dJFQMuNHBAXJGQKJySE+QuaHIgihSrlhrgkCO52hMQBqiaVOFUVcTnBKc6BEBwau9KuIyQkfxDHjvFvp4fE8e7aTh3juAZlLt6v33rfzrz3Zhb4nwUN8sPtTEz4gdpFYbJfligjBBXGt7aS/zlA2XAowmzOA9BaPHGGiBZ9v29/OfCAcprm3dsrxsAc6eDypCRfeHd0czMzsIAMNbDWMittgoH88LAnMJJM5uvHpEEBo6vBRQDac2++BV9qGy/++BNcV16yl5Oi4IV7P8CX2oYydwsEeEulwvJAkt9QA2yoAa788jPXQxQK/Oc7b7OhBjj7ylWubvx6dK66scH1Nboaig5UhoSoTtW3//6qwXVJUfD8N9/i3KuvHfxaMra7FGtkjszIQHFIVwMJAt6o7w/deB8jn3/R4IoQIFluiMfsDMp379juMbaVpoHJkBUMAJTv3kFudqZx/ilgGp4FuE6TF0JUbwKsETBpR0ArREgMDSlLVoWyRuXBfdSyU3D5fEfHzHIZ//y20eYfa34AGToNIKZZXejESxjIE8mfAuITMC5a1czJmSNQxSL++vAD1BzATqXkdDUUFWJ/rUNjBAFesPiaGenjwJS+/65JKGySTnjcc5XT1VCUYMYI8HbBoWv1bc/cLRuY3OwMCnOzNk5JimITDYDiPQW0M3FpkmDG/sUt3ADKTa2QRQCcQlEzjHrZFtxuZbGnsm2EA2kw/L2wJFIU2X3jPQjdQOXB/aYLzl9/HReuXcfuUgxcLIIhfTy+9SjeFaCcpnkrld2rB3uux6Obm5l6qT0LuXeC6RhQTtO8pVJxnsBTjuqPg3iyR9mx3lcHePwY0q1Lkjw1uvlHwnmqIx/aKxVWqWUXzFHwaTgt15hdLxOJCDNbPIySsiyttALSMSAjHLwNZq3P1VSQZTkvhPAQ0SqDMrJ07qFz9ulqwOsh4TtPkETTAMAmLziMOAG4po8bw6UOmOfvN9mHhpS4aTabMwGThNpa9nLwZveA+t6p0mcjyWTe2bDa3rHJi0Y4eLtjQHo49JERDi7raiDX57Z7vW6SDBSOrxyez4ZDkWMB6aqqGeFAmtiMgznSTRvTfWKw5HZ7JhvdN8WfzgZzoa0o6KqqAbXVjkEQ1pmR7x4AJQ6B5InOr7RSsGw4FGGwZpVuIvitnbnTXF2NC2vL4JNkhJbp8HVIkpTobvSmwliqvWL5Uo9WdiYu5QCsAoAw2c9sRgmWUeNg/La3PtnLwSmnRPavfUEekKatb/kkMxUImbFUOmDjUCuJ7OP47YWFCyedqZy2Qocf+BjPONzDnpFKpeI1xX76pGvr0+pA+dBIMpkXYj/WRYrXm3s5wj3m/kl0O8UDQAw8PMlaiWgFZ3EWZ9GzeAKkqOGd6ICgVQAAAABJRU5ErkJggg=='

emit_menu() {
  printf '%s\n' "$1"
  tail -n +2 "$tmp/out"
  exit 0
}

fail() {
  local reason escaped_logs
  reason="$(printf '%s' "$1" | tr '|\r\n\t' '/   ' | tr -s ' ' | sed 's/^ //; s/ $//')"
  escaped_logs="$(printf '%s' "$LOGS_DIR" | sed "s/'/\\\\'/g")"
  printf '| image=%s\n---\n' "$ICON_FAILED_B64"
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
  case "$first" in
    '| sfimage=checkmark.shield')
      emit_menu "| templateImage=$ICON_OK_B64"
      ;;
    ':exclamationmark.shield.fill: | sfcolor=orange')
      emit_menu "| image=$ICON_STALE_B64"
      ;;
    ':xmark.shield.fill: | sfcolor=red')
      emit_menu "| image=$ICON_FAILED_B64"
      ;;
    *)
      emit_menu "$first"
      ;;
  esac
fi

if [[ $rc -ne 0 && "$first" == :xmark.shield.fill:* ]] && grep -qx -- '---' "$tmp/out"; then
  emit_menu "| image=$ICON_FAILED_B64"
fi

err="$(awk 'NF{line=$0} END{print line}' "$tmp/err" 2>/dev/null || true)"
fail "${err:-status exited with code $rc}"
