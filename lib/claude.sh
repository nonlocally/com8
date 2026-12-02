# shellcheck shell=bash
# communicate :: claude — bridge a remote Claude Code session so it appears as a
# native local peer to `SendMessage` / `ListAgents`.
#
# Mechanism (see docs/MECHANISM.md):
#   1. Claude discovers peers by reading sidecar JSON files in ~/.claude/sessions/
#      and probing the `messagingSocketPath` each names for liveness.
#   2. So we forward the remote session's unix socket to the *same absolute path*
#      on this machine (ssh -L), and forward our own socket to the same path on
#      the remote (ssh -R) for the reply direction.
#   3. Then we plant each session's sidecar on the other machine, so both
#      discovery layers list the other as a local peer.
#   4. A supervisor keeps the tunnel up and re-plants sidecars so the periodic
#      "dead peer" sweep self-heals.

# Stream every remote sidecar object, newline-delimited, to stdout.
_claude_sidecars_on() {
  local dev="$1"
  on_device "$dev" 'for f in "$HOME"/.claude/sessions/*.json; do [ -e "$f" ] && cat "$f" && echo; done'
}

# Pick one session sidecar JSON by selector. Selector: a name, a numeric pid, or
# empty/"newest" for the most recently started interactive session. Prints the
# chosen object as compact JSON, or nothing.
_claude_pick() {
  local dev="$1" sel="${2:-newest}"
  _claude_sidecars_on "$dev" | python3 -c '
import sys, json
sel = sys.argv[1]
rows = []
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        rows.append(json.loads(line))
    except Exception:
        pass
def is_pid(s): return s.isdigit()
chosen = None
if sel in ("", "newest"):
    cand = [r for r in rows if r.get("kind") == "interactive" and r.get("messagingSocketPath")]
    chosen = max(cand, key=lambda r: r.get("startedAt", 0)) if cand else None
elif is_pid(sel):
    chosen = next((r for r in rows if str(r.get("pid")) == sel), None)
else:
    m = [r for r in rows if r.get("name") == sel and r.get("messagingSocketPath")]
    chosen = max(m, key=lambda r: r.get("startedAt", 0)) if m else None
if chosen:
    sys.stdout.write(json.dumps(chosen))
' "$sel"
}

# List Claude sessions on a device in a readable table. Each field a far
# sidecar supplies (name, pid, status, cwd) is far text inside COM8's row:
# shown's one-line rule, from com8_text in this checkout's lib/. If that
# cannot be loaded, no row is printed (fail closed), and a notice says why.
claude_list() {
  local dev="$1"
  device_reachable "$dev" || die "device '$dev' not reachable over ssh"
  _claude_sidecars_on "$dev" | python3 -I -B -c '
import sys, json, time
lib = sys.argv[1]
sys.path.insert(0, lib)
try:
    from com8_text import shown
except Exception:
    sys.stdin.read()
    sys.stderr.write("communicate: text from another machine was not shown: its filter "
                     "(%s/com8_text.py) could not run\n" % lib)
    raise SystemExit(70)
rows = []
for line in sys.stdin:
    line = line.strip()
    if not line: continue
    try: rows.append(json.loads(line))
    except Exception: pass
rows.sort(key=lambda r: r.get("startedAt",0), reverse=True)
if not rows:
    print("  (no Claude sessions)"); raise SystemExit
def field(value, width=None):
    text = value if isinstance(value, str) else str(value)
    return shown(text[:width] if width else text, 500)
print("  %-22s %-7s %-12s %s" % ("NAME","PID","STATUS","CWD"))
for r in rows:
    print("  %-22s %-7s %-12s %s" % (
        field(r.get("name") or "(unnamed)", 22),
        field(r.get("pid","?")),
        field(r.get("status") or "?", 12),
        field(r.get("cwd","?"))))
' "$COMM_HOME/lib"
}

# Path to our own live sidecar (the session we are running inside).
_claude_my_sidecar() {
  local dir; dir="$(comm_sessions_dir)"
  # Prefer the sidecar whose messagingSocketPath matches our env socket.
  local mysock="${CLAUDE_CODE_MESSAGING_SOCKET:-}"
  [ -n "$mysock" ] || return 1
  local f
  for f in "$dir"/*.json; do
    [ -e "$f" ] || continue
    if grep -q "\"messagingSocketPath\":\"$mysock\"" "$f" 2>/dev/null; then
      printf '%s\n' "$f"; return 0
    fi
  done
  return 1
}

_bridge_state_dir() {
  local dev="$1"
  printf '%s/bridges/%s\n' "$COMM_STATE" "$(printf '%s' "$dev" | tr '/@: ' '____')"
}

# Rewrite the messagingSocketPath field of a sidecar JSON (stdin -> stdout), so a
# planted sidecar points at the local forward path rather than the peer's path.
_rewrite_sock() {
  python3 -c 'import sys,json; d=json.load(sys.stdin); d["messagingSocketPath"]=sys.argv[1]; json.dump(d,sys.stdout)' "$1"
}

# Sanity-check a remote-supplied socket path before we bind/forward/remove it.
_valid_sockpath() {
  case "$1" in
    *../*|*/..) return 1;;
    */cc-socks/*.sock) return 0;;
    *) return 1;;
  esac
}

# Establish the bridge. Usage: claude_bridge <device> [selector]
claude_bridge() {
  comm_need_python
  local dev="$1" sel="${2:-newest}"
  [ -n "$dev" ] || die "usage: communicate claude bridge <device> [name|pid|newest]"
  comm_is_local "$dev" && die "bridging to 'local' is a no-op (local sessions are already peers)"
  device_reachable "$dev" || die "device '$dev' not reachable over ssh"

  local mysock="${CLAUDE_CODE_MESSAGING_SOCKET:-}"
  [ -n "$mysock" ] || die "not inside a Claude session (\$CLAUDE_CODE_MESSAGING_SOCKET unset); bridge from within one"
  local my_sidecar; my_sidecar="$(_claude_my_sidecar)" || die "could not locate my own session sidecar"

  # Replace any existing bridge to this device first (avoid orphaned supervisors).
  local sd; sd="$(_bridge_state_dir "$dev")"
  [ -f "$sd/meta" ] && { warn "existing bridge to $dev — replacing it"; claude_unbridge "$dev" >/dev/null 2>&1 || true; }

  log "selecting session '$sel' on $dev ..."
  local remote_json; remote_json="$(_claude_pick "$dev" "$sel")"
  [ -n "$remote_json" ] || die "no matching Claude session '$sel' on $dev (try: communicate ls $dev)"

  local rpid rname rpath
  rpid="$(printf '%s' "$remote_json"  | json_get pid)"
  rname="$(printf '%s' "$remote_json" | json_get name)"
  rpath="$(printf '%s' "$remote_json" | json_get messagingSocketPath)"
  [ -n "$rpath" ] || die "selected session has no messagingSocketPath"
  # Far values inside COM8's own lines: each shown as one line.
  _valid_sockpath "$rpath" || die "remote socket path looks unsafe, refusing: $(printf '%s' "$rpath" | comm_show_far --line)"
  ok "target: $(printf '%s' "${rname:-unnamed}" | comm_show_far --line) (pid $rpid) @ $(printf '%s' "$rpath" | comm_show_far --line)"

  # Forward each socket into the OTHER host's real socket dir — the dirs can
  # differ (macOS /tmp/cc-socks vs Linux /run/user/<uid>/cc-socks). The planted
  # sidecars get messagingSocketPath rewritten to these local paths, so discovery
  # connects to the right place regardless of the remote's absolute path.
  local mybase="${mysock##*/}"
  local mypid="${mybase%.sock}"
  local ldir rdir lfwd rfwd
  ldir="$(comm_socket_dir)"; rdir="${rpath%/*}"
  lfwd="$ldir/$rpid.sock"; rfwd="$rdir/$mypid.sock"
  [ "$ldir" != "$rdir" ] && warn "socket dirs differ (mine=$ldir theirs=$(printf '%s' "$rdir" | comm_show_far --line)); messages flow, receipts may be suppressed"
  [ -n "$(_claude_pick local "$rpid")" ] && die "local pid $(printf '%s' "$rpid" | comm_show_far --line) collides with the remote session id; cannot bridge safely"

  comm_ensure_socket_dir "$ldir"
  on_device "$dev" "mkdir -p $(comm_shq "$rdir") && chmod 700 $(comm_shq "$rdir")" 2>/dev/null || true
  # Clear a stale reverse-bind path on the remote iff no real remote session owns it.
  [ -z "$(_claude_pick "$dev" "$mypid")" ] && on_device "$dev" "rm -f $(comm_shq "$rfwd")" 2>/dev/null || true

  mkdir -p "$sd"
  {
    printf 'device=%s\n' "$dev"; printf 'remote_pid=%s\n' "$rpid"; printf 'remote_name=%s\n' "$rname"
    printf 'rpath=%s\n' "$rpath"; printf 'mpath=%s\n' "$mysock"
    printf 'lfwd=%s\n' "$lfwd"; printf 'rfwd=%s\n' "$rfwd"
    printf 'my_sidecar=%s\n' "$my_sidecar"
    printf 'local_planted=%s/%s.json\n' "$(comm_sessions_dir)" "$rpid"
  } > "$sd/meta"

  log "planting sidecars + launching supervised tunnel ..."
  # Launch the supervisor detached. It owns the tunnel + periodic re-planting.
  nohup "$COMM_HOME/bin/communicate" __supervise-claude "$dev" >"$sd/supervisor.log" 2>&1 &
  local sup=$!
  echo "$sup" > "$sd/supervisor.pid"
  disown "$sup" 2>/dev/null || true

  # Wait for the forwarded socket + planted local sidecar to appear.
  local i
  for i in $(seq 1 20); do
    if [ -S "$lfwd" ] && [ -e "$(comm_sessions_dir)/$rpid.json" ]; then
      ok "bridge up: '$(printf '%s' "$rname" | comm_show_far --line)' now reachable via SendMessage/ListAgents"
      log "  tear down with: communicate claude unbridge $dev"
      return 0
    fi
    sleep 0.5
  done
  warn "bridge started but socket/sidecar not confirmed yet; check: communicate status  (log: $sd/supervisor.log)"
}

# The supervisor loop (internal). Keeps the tunnel alive and re-plants sidecars.
# Runs in the foreground of a detached process.
_claude_supervise() {
  local dev="$1"
  comm_check_dev "$dev"
  local sd; sd="$(_bridge_state_dir "$dev")"
  [ -f "$sd/meta" ] || { err "no bridge state for $dev"; return 1; }
  local device remote_pid remote_name rpath mpath lfwd rfwd my_sidecar local_planted
  while IFS='=' read -r k v; do
    case "$k" in
      device) device="$v";; remote_pid) remote_pid="$v";; remote_name) remote_name="$v";;
      rpath) rpath="$v";; mpath) mpath="$v";; lfwd) lfwd="$v";; rfwd) rfwd="$v";;
      my_sidecar) my_sidecar="$v";; local_planted) local_planted="$v";;
    esac
  done < "$sd/meta"
  local mypid="${mpath##*/}"; mypid="${mypid%.sock}"

  _replant() {
    # Local: remote session's sidecar, socket path rewritten to our forward path.
    _claude_pick "$dev" "$remote_pid" 2>/dev/null | _rewrite_sock "$lfwd" > "$local_planted" 2>/dev/null || true
    # Remote: our sidecar, socket path rewritten to the remote forward path.
    _rewrite_sock "$rfwd" < "$my_sidecar" 2>/dev/null | write_file_on "$dev" ".claude/sessions/$mypid.json" 2>/dev/null || true
  }

  local tpid=""
  trap 'touch "$sd/stop"; [ -n "$tpid" ] && kill "$tpid" 2>/dev/null; exit 0' TERM INT
  while :; do
    _replant
    ssh "${COMM_SSH_OPTS[@]}" -o StreamLocalBindUnlink=yes -o ExitOnForwardFailure=yes -N \
        -L "$lfwd:$rpath" -R "$rfwd:$mpath" -- "$dev" 2> >(comm_show_far >&2) &
    tpid=$!
    echo "$tpid" > "$sd/tunnel.pid"
    # Re-plant every 5s while the tunnel is alive (self-heals the discovery sweep).
    while kill -0 "$tpid" 2>/dev/null; do
      sleep 5
      [ -f "$sd/stop" ] && break
      [ -e "$local_planted" ] || _replant
    done
    wait "$tpid" 2>/dev/null
    [ -f "$sd/stop" ] && break
    sleep 2
  done
}

# Tear down one bridge (or all). Usage: claude_unbridge <device|all>
claude_unbridge() {
  local target="${1:-}"
  [ -n "$target" ] || die "usage: communicate claude unbridge <device|all>"
  local dirs=()
  if [ "$target" = "all" ]; then
    for d in "$COMM_STATE"/bridges/*/; do [ -d "$d" ] && dirs+=("$d"); done
  else
    dirs=("$(_bridge_state_dir "$target")/")
  fi
  [ "${#dirs[@]}" -gt 0 ] || { warn "no active bridges"; return 0; }

  local sd
  for sd in "${dirs[@]}"; do
    [ -f "$sd/meta" ] || continue
    local device remote_pid rpath mpath lfwd rfwd local_planted
    while IFS='=' read -r k v; do
      case "$k" in device) device="$v";; remote_pid) remote_pid="$v";;
        rpath) rpath="$v";; mpath) mpath="$v";; lfwd) lfwd="$v";; rfwd) rfwd="$v";;
        local_planted) local_planted="$v";; esac
    done < "$sd/meta"
    local mypid="${mpath##*/}"; mypid="${mypid%.sock}"

    # The device is read back from the state file: shown as one line.
    local shown_dev; shown_dev="$(printf '%s' "$device" | comm_show_far --line)"
    log "tearing down bridge to $shown_dev ..."
    touch "$sd/stop"
    [ -f "$sd/supervisor.pid" ] && comm_kill_hard "$(cat "$sd/supervisor.pid")"
    [ -f "$sd/tunnel.pid" ]     && comm_kill_hard "$(cat "$sd/tunnel.pid")"
    sleep 1
    # Remove the sidecars we planted (never touch real ones).
    [ -n "$local_planted" ] && rm -f "$local_planted" 2>/dev/null || true
    on_device "$device" "rm -f .claude/sessions/$mypid.json" 2>/dev/null || true
    # Remove forwarded sockets (ours), never a real local session's socket.
    [ -n "$lfwd" ] && [ -S "$lfwd" ] && [ -z "$(_claude_pick local "$remote_pid")" ] && rm -f "$lfwd" 2>/dev/null || true
    [ -n "$rfwd" ] && on_device "$device" "rm -f $(comm_shq "$rfwd")" 2>/dev/null || true
    rm -rf "$sd"
    ok "bridge to $shown_dev removed"
  done
}
