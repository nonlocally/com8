#!/usr/bin/env bash
# `communicate codex ask --thread NAME` (also the MCP codex_ask `thread`)
# names a file in the codex state folder. Only letters, digits and . _ - are
# accepted, and the file must sit directly in $COMM_STATE/codex. A fake Codex
# CLI answers on device `local`; no real codex, ssh or network is used. Every
# refused thread must leave a canary folder outside the state root, and the
# state root itself, exactly as they were.
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CLI="$ROOT/bin/communicate"
T="$(mktemp -d /tmp/com8-codex-thread.XXXXXX)"
trap 'rm -rf "$T"' EXIT
mkdir -p "$T/bin" "$T/home" "$T/state" "$T/canary"
: > "$T/canary/keep"

cat > "$T/bin/codex" <<'SH'
#!/usr/bin/env bash
if [ "${1:-}" = "--version" ]; then echo "codex-cli 0.0.0-fixture"; exit 0; fi
cat >/dev/null
printf '%s\n' '{"type":"thread.started","thread_id":"FIXTURE-THREAD-ID"}'
printf '%s\n' '{"type":"item.completed","item":{"type":"agent_message","text":"fixture reply"}}'
SH
# A real ssh or codex must never run here.
printf '#!/bin/sh\necho "fixture: no ssh" >&2\nexit 97\n' > "$T/bin/ssh"
chmod +x "$T/bin/codex" "$T/bin/ssh"

unset CLAUDE_CODE_MESSAGING_SOCKET TMUX TMUX_PANE
export HOME="$T/home" COMM_STATE="$T/state" COMM_CODEX_PATH="$T/bin" PATH="$T/bin:$PATH"

pass=0; fail=0
ok()  { pass=$((pass+1)); printf 'ok   %s\n' "$*"; }
bad() { fail=$((fail+1)); printf 'FAIL %s\n' "$*"; }
listing() { (cd "$T" && find canary state | LC_ALL=C sort); }

# Each refused thread: non-zero exit, a clear refusal, nothing written anywhere.
# `../../../canary/pwn` from $COMM_STATE/codex/local. reaches $T/canary.
for thread in "/../../../canary/pwn" "../../../canary/pwn" "$T/canary/abs" "a/b" "" \
              $'evil\nname' $'a\033[31mb'; do
  shown="$(printf %q "$thread")"
  before="$(listing)"
  out="$("$CLI" codex ask local --thread "$thread" -- hello 2>&1)"; rc=$?
  after="$(listing)"
  if [ "$rc" -ne 0 ] && printf '%s' "$out" | grep -q "invalid codex thread"; then
    ok "thread $shown refused"
  else
    bad "thread $shown refused (rc=$rc, out: $(printf %q "$out"))"
  fi
  if [ "$before" = "$after" ]; then ok "thread $shown wrote nothing"
  else bad "thread $shown wrote: $(diff <(printf '%s\n' "$before") <(printf '%s\n' "$after") | tr '\n' ' ')"; fi
  if printf '%s' "$out" | LC_ALL=C grep -q $'[\001-\010\013-\037\177]'; then
    bad "thread $shown: the refusal echoed a raw control byte"
  fi
done

# Ordinary names still work, and the id lands in the codex state folder.
for thread in default work-1 a.b_c; do
  out="$("$CLI" codex ask local --thread "$thread" -- hello 2>&1)"; rc=$?
  if [ "$rc" -eq 0 ] && [ "$out" = "fixture reply" ] \
     && [ "$(cat "$T/state/codex/local.$thread.id" 2>/dev/null)" = "FIXTURE-THREAD-ID" ]; then
    ok "thread $thread works; its id is in the codex state folder"
  else bad "thread $thread (rc=$rc, out: $(printf %q "$out"))"; fi
done
[ "$(ls -A "$T/canary")" = "keep" ] && ok "canary untouched" || bad "canary changed: $(ls -A "$T/canary" | tr '\n' ' ')"

# The path builder refuses on its own too, whatever calls it.
for thread in "../x" "a/b" ""; do
  if out="$(bash -c '. "$1/lib/common.sh"; . "$1/lib/codex.sh"; _codex_thread_file local "$2"' _ "$ROOT" "$thread" 2>&1)"; then
    bad "_codex_thread_file accepted $(printf %q "$thread"): $out"
  else ok "_codex_thread_file refuses $(printf %q "$thread")"; fi
done

printf '\npass=%d fail=%d\n' "$pass" "$fail"
[ "$fail" -eq 0 ]
