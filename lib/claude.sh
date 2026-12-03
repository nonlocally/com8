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

# Stream every sidecar object on a device, newline-delimited, to stdout. On
# this machine it is the folder Claude Code and the bridge write,
# comm_sessions_dir (CLAUDE_CONFIG_DIR's when that is set), so every local
# check looks where the bridge plants.
_claude_sidecars_on() {
  local dev="$1"
  if comm_is_local "$dev"; then
    local f
    for f in "$(comm_sessions_dir)"/*.json; do [ -e "$f" ] && cat "$f" && echo; done
    return 0
  fi
  on_device "$dev" 'for f in "$HOME"/.claude/sessions/*.json; do [ -e "$f" ] && cat "$f" && echo; done'
}

# Pick one session sidecar JSON by selector. Selector: a name, a numeric pid, or
# empty/"newest" for the most recently started interactive session. Prints the
# chosen object as compact JSON, or nothing.
_claude_pick() {
  local dev="$1" sel="${2:-newest}"
  _claude_sidecars_on "$dev" | python3 -I -B -c '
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
# Given a device, it also writes the one key only the bridge writes,
# communicateBridge=<device>, over any such key in the far JSON: the mark by
# which re-plant and unbridge know their own plant from a session's sidecar
# (which can point at the same <socket folder>/<pid>.sock).
_rewrite_sock() { # <socket> [bridge-device]
  python3 -I -B -c 'import sys,json
d=json.load(sys.stdin); d["messagingSocketPath"]=sys.argv[1]
if len(sys.argv) > 2:
    d["communicateBridge"]=sys.argv[2]
json.dump(d,sys.stdout)' "$@"
}

# Sanity-check a remote-supplied socket path before we bind/forward/remove it.
_valid_sockpath() {
  case "$1" in
    *../*|*/..) return 1;;
    */cc-socks/*.sock) return 0;;
    *) return 1;;
  esac
}

# A pid as the bridge uses one: a positive integer, digits only (character
# lists, so no locale can widen them). It names local files, so nothing else
# passes: <sessions>/<pid>.json and <socket folder>/<pid>.sock.
_bridge_pid_ok() { [[ "$1" =~ ^[123456789][0123456789]{0,9}$ ]]; }

# This session's own messaging socket as the bridge records it: an absolute
# <folder>/cc-socks/<pid>.sock with no "." or ".." in it.
_bridge_own_sock_ok() {
  local sock="$1" base="${1##*/}"
  case "$sock" in /*) ;; *) return 1;; esac
  case "$sock" in */../*|*/..|*/./*) return 1;; esac
  case "${sock%/*}" in */cc-socks) ;; *) return 1;; esac
  case "$base" in *.sock) ;; *) return 1;; esac
  _bridge_pid_ok "${base%.sock}"
}

# Whether a value holds a control character (C0, DEL, C1) or is not valid
# text: what a far value must not carry into the bridge's meta file.
_comm_has_control() {
  python3 -I -B -c 'import sys, unicodedata
sys.exit(0 if any(unicodedata.category(c) in ("Cc", "Cs") for c in sys.argv[1]) else 1)' "$1"
}

# A far session's sidecar, checked before anything of it is used: its pid
# names local files and its fields are written into the bridge's meta file,
# one key per line. Prints "ok", or why it is refused, in fixed words that
# hold nothing of the sidecar. It is refused unless its pid is a positive
# integer and its name and socket path hold no control character, so no line
# break can add a line to meta.
_claude_far_sidecar_check() {
  python3 -I -B -c '
import json, re, sys, unicodedata
try:
    d = json.loads(sys.stdin.read())
except ValueError:
    d = None
if not isinstance(d, dict):
    print("its sidecar is not a JSON object"); raise SystemExit
pid = d.get("pid")
if isinstance(pid, int) and not isinstance(pid, bool):
    pid = str(pid)
if not isinstance(pid, str) or not re.fullmatch("[123456789][0123456789]{0,9}", pid):
    print("its pid is not a positive integer"); raise SystemExit
for key, what in (("name", "name"), ("messagingSocketPath", "socket path")):
    v = d.get(key)
    if v is None:
        continue
    if not isinstance(v, str):
        print("its %s is not text" % what); raise SystemExit
    if any(unicodedata.category(c) in ("Cc", "Cs") for c in v):
        print("its %s holds a control character" % what); raise SystemExit
# A sessionId names files here (a transcript glob, a card file): a plain id only.
sid = d.get("sessionId")
if sid is not None and not (isinstance(sid, str) and re.fullmatch("[A-Za-z0-9_-]+", sid)):
    print("its sessionId is not a plain id"); raise SystemExit
print("ok")
'
}

# Read a bridge's meta file into the bm_* variables. claude_bridge writes each
# of these keys once, one per line. A key written twice, or a line it never
# writes (a far value with a line break, in a meta file written before far
# sidecars were checked), is noted in bm_bad, and the file is refused.
_bridge_meta_read() { # <meta-file>
  bm_device=""; bm_remote_pid=""; bm_remote_name=""; bm_rpath=""; bm_mpath=""
  bm_lfwd=""; bm_rfwd=""; bm_my_sidecar=""; bm_local_planted=""; bm_bad=""
  local k v seen=" "
  while IFS='=' read -r k v; do
    case "$k" in
      device|remote_pid|remote_name|rpath|mpath|lfwd|rfwd|my_sidecar|local_planted) ;;
      *) bm_bad="${bm_bad:-its meta file holds a line the bridge does not write}"; continue;;
    esac
    case "$seen" in *" $k "*) bm_bad="${bm_bad:-its meta file names $k more than once}";; esac
    seen="$seen$k "
    printf -v "bm_$k" '%s' "$v"
  done < "$1"
}

# Why the meta file just read (_bridge_meta_read) is not what claude_bridge
# writes for the state folder <sd>, or nothing. Every value is checked against
# what the bridge itself would have written, not only its shape, before the
# supervisor or unbridge uses it to write, unlink, remove or dial. The words
# are fixed: nothing of the file is printed.
_bridge_meta_problem() { # <state-folder>
  local sd="${1%/}" sessions mypid
  sessions="$(comm_sessions_dir)"
  if [ -n "$bm_bad" ]; then printf '%s' "$bm_bad"; return; fi
  # The device unbridge acts on (on_device runs "local" here, through bash -c)
  # must be the far device this folder belongs to.
  if ! ( comm_check_dev "$bm_device" ) >/dev/null 2>&1; then printf 'its device is not a device name'; return; fi
  if comm_is_local "$bm_device"; then printf 'its device is this machine'; return; fi
  if [ "$(_bridge_state_dir "$bm_device")" != "$sd" ]; then printf 'its device is not the one this folder belongs to'; return; fi
  if ! _bridge_pid_ok "$bm_remote_pid"; then printf 'its remote pid is not a positive integer'; return; fi
  if ! _bridge_own_sock_ok "$bm_mpath"; then printf 'its own socket is not <folder>/cc-socks/<pid>.sock'; return; fi
  mypid="${bm_mpath##*/}"; mypid="${mypid%.sock}"
  if [ "$bm_remote_pid" = "$mypid" ]; then printf "its remote pid is this session's own"; return; fi
  if [ "$bm_lfwd" != "${bm_mpath%/*}/$bm_remote_pid.sock" ]; then printf 'its forward socket is not <socket folder>/<remote pid>.sock'; return; fi
  if [ "$bm_local_planted" != "$sessions/$bm_remote_pid.json" ]; then
    if [ "${bm_local_planted##*/}" = "$bm_remote_pid.json" ]; then
      # A bridge made under another CLAUDE_CONFIG_DIR: say which folders.
      printf 'its planted sidecar is in %s, but the sessions folder in effect is %s; run unbridge with the CLAUDE_CONFIG_DIR the bridge used' \
        "$(printf '%s' "${bm_local_planted%/*}" | comm_show_far --line)" "$sessions"
    else
      printf 'its planted sidecar is not <sessions>/<remote pid>.json'
    fi
    return
  fi
  if ! _valid_sockpath "$bm_rpath" || _comm_has_control "$bm_rpath"; then printf 'its far socket path is not a cc-socks socket'; return; fi
  if [ "$bm_rfwd" != "${bm_rpath%/*}/$mypid.sock" ]; then printf 'its reverse socket is not <far socket folder>/<own pid>.sock'; return; fi
  if [ "${bm_my_sidecar%/*}" != "$sessions" ] || [[ ! "${bm_my_sidecar##*/}" =~ ^[^/]+\.json$ ]]; then
    printf 'its own sidecar is not a file in <sessions>'; return
  fi
  if _comm_has_control "$bm_remote_name"; then printf 'its remote name holds a control character'; return; fi
}

# Whether <file> is a plant of the bridge to <dev>: a regular file, not a
# link, carrying communicateBridge=<dev>, the key only _rewrite_sock writes.
_bridge_planted_ours() { # <file> <dev>
  [ -f "$1" ] && [ ! -L "$1" ] || return 1
  python3 -I -B -c 'import json, sys
try:
    with open(sys.argv[1]) as f:
        d = json.load(f)
except Exception:
    sys.exit(1)
sys.exit(0 if isinstance(d, dict) and d.get("communicateBridge") == sys.argv[2] else 1)' "$1" "$2"
}

# Whether the forward socket <lfwd> is the bridge's to replace or remove: a
# socket (not a link), not this session's own (<mpath>, and
# $CLAUDE_CODE_MESSAGING_SOCKET when set), and no sidecar without the bridge's
# key for <dev> sits at <planted> (a local session would own that pid).
_bridge_fwd_ours() { # <lfwd> <planted> <mpath> <dev>
  [ -S "$1" ] && [ ! -L "$1" ] || return 1
  [ "$1" != "$3" ] && [ "$1" != "${CLAUDE_CODE_MESSAGING_SOCKET:-}" ] || return 1
  if [ -e "$2" ] || [ -L "$2" ]; then
    _bridge_planted_ours "$2" "$4" || return 1
  fi
  return 0
}

# The device of this machine's bridge whose meta names <planted> or <lfwd>
# (shown as one line), or nothing.
_bridge_holder_of() { # <planted> <lfwd>
  local meta
  for meta in "$COMM_STATE"/bridges/*/meta; do
    [ -f "$meta" ] || continue
    _bridge_meta_read "$meta"
    if [ "$bm_local_planted" = "$1" ] || [ "$bm_lfwd" = "$2" ]; then
      printf '%s' "$bm_device" | comm_show_far --line
      return 0
    fi
  done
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
  _bridge_own_sock_ok "$mysock" || die "this session's socket ($(printf '%s' "$mysock" | comm_show_far --line)) is not <folder>/cc-socks/<pid>.sock; cannot bridge"
  local my_sidecar; my_sidecar="$(_claude_my_sidecar)" || die "could not locate my own session sidecar"

  # Replace any existing bridge to this device first (avoid orphaned supervisors).
  local sd; sd="$(_bridge_state_dir "$dev")"
  [ -f "$sd/meta" ] && { warn "existing bridge to $dev — replacing it"; claude_unbridge "$dev" >/dev/null 2>&1 || true; }

  log "selecting session '$sel' on $dev ..."
  local remote_json; remote_json="$(_claude_pick "$dev" "$sel")"
  [ -n "$remote_json" ] || die "no matching Claude session '$sel' on $dev (try: communicate ls $dev)"
  # Its pid becomes local paths and its fields go into meta: checked first.
  local verdict; verdict="$(printf '%s' "$remote_json" | _claude_far_sidecar_check)"
  [ "$verdict" = "ok" ] || die "refusing the selected session on $dev: ${verdict:-its sidecar could not be checked}"

  local rpid rname rpath
  rpid="$(printf '%s' "$remote_json"  | json_get pid)"
  rname="$(printf '%s' "$remote_json" | json_get name)"
  rpath="$(printf '%s' "$remote_json" | json_get messagingSocketPath)"
  _bridge_pid_ok "$rpid" || die "refusing the selected session on $dev: its pid is not a positive integer"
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
  # The bridge creates <sessions>/<pid>.json and <socket folder>/<pid>.sock,
  # and unbridge removes them: never this session's own, and never over a
  # file that is already there (a COM8 identity's sidecar, another session's
  # socket, an earlier bridge's leftovers).
  [ "$rpid" != "$mypid" ] || die "refusing the selected session on $dev: its pid is this session's own"
  # An earlier bridge to this device may have left its own plant (marked with
  # its key) and, beside it, its forward socket: those are replaced. Anything
  # else there is refused; a socket with no such plant beside it among them.
  local planted taken="" holder stale=0
  planted="$(comm_sessions_dir)/$rpid.json"
  if [ -e "$planted" ] || [ -L "$planted" ]; then
    if _bridge_planted_ours "$planted" "$dev"; then stale=1; else taken="$planted"; fi
  fi
  if [ -z "$taken" ] && { [ -e "$lfwd" ] || [ -L "$lfwd" ]; }; then
    if [ "$stale" != 1 ] || ! _bridge_fwd_ours "$lfwd" "$planted" "$mysock" "$dev"; then taken="$lfwd"; fi
  fi
  if [ -n "$taken" ]; then
    holder="$(_bridge_holder_of "$planted" "$lfwd")"
    [ -z "$holder" ] || die "refusing the selected session on $dev: $taken is still held by the bridge to $holder; run first: communicate claude unbridge $holder"
    die "refusing the selected session on $dev: $taken already exists, and the bridge never replaces a file it did not create"
  fi
  rm -f "$planted" "$lfwd"   # nothing, or this device's stale plant and forward socket (checked above)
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
  # A stop file left by an earlier unbridge (one that was refused) would end
  # the new supervisor after its first cycle.
  rm -f "$sd/stop"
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
  # Nothing read back from meta is used before it is checked against what
  # the bridge wrote. The supervisor dials with its own checked argument, so
  # meta must name that device, and this session's socket when it has one.
  _bridge_meta_read "$sd/meta"
  local problem; problem="$(_bridge_meta_problem "$sd")"
  if [ -z "$problem" ] && [ "$bm_device" != "$dev" ]; then
    problem="its device is not the one being supervised"
  fi
  if [ -z "$problem" ] && [ -n "${CLAUDE_CODE_MESSAGING_SOCKET:-}" ] && [ "$bm_mpath" != "$CLAUDE_CODE_MESSAGING_SOCKET" ]; then
    problem="its own socket is not this session's"
  fi
  [ -z "$problem" ] || { err "refusing the bridge state for $dev: $problem"; return 1; }
  local remote_pid="$bm_remote_pid" rpath="$bm_rpath" mpath="$bm_mpath" lfwd="$bm_lfwd" rfwd="$bm_rfwd"
  local my_sidecar="$bm_my_sidecar" local_planted="$bm_local_planted"
  local mypid="${mpath##*/}"; mypid="${mypid%.sock}"

  _replant() {
    # Local: the far session's sidecar, checked as the bridge checked it, with
    # its socket path rewritten to our forward path.
    local j; j="$(_claude_pick "$dev" "$remote_pid" 2>/dev/null)"
    if [ -n "$j" ] && [ "$(printf '%s' "$j" | _claude_far_sidecar_check 2>/dev/null)" = "ok" ]; then
      # Written only where nothing is yet, or over this bridge's own plant.
      if { [ ! -e "$local_planted" ] && [ ! -L "$local_planted" ]; } \
          || _bridge_planted_ours "$local_planted" "$dev"; then
        printf '%s' "$j" | _rewrite_sock "$lfwd" "$dev" > "$local_planted" 2>/dev/null || true
      else
        err "not re-planting: $local_planted is not one the bridge wrote"
      fi
    fi
    # Remote: our sidecar, socket path rewritten to the remote forward path.
    _rewrite_sock "$rfwd" < "$my_sidecar" 2>/dev/null | write_file_on "$dev" ".claude/sessions/$mypid.json" 2>/dev/null || true
  }

  local tpid=""
  trap 'touch "$sd/stop"; [ -n "$tpid" ] && kill "$tpid" 2>/dev/null; exit 0' TERM INT
  while :; do
    _replant
    # The pid may since belong to a local session (its sidecar, without the
    # bridge's key, at the plant's path), and StreamLocalBindUnlink replaces
    # what is at the forward path: only ever the bridge's own. Else stop.
    if { [ -e "$local_planted" ] || [ -L "$local_planted" ]; } && ! _bridge_planted_ours "$local_planted" "$dev"; then
      err "stopping: $local_planted is not this bridge's plant (a local session may hold pid $remote_pid now)"
      break
    fi
    if { [ -e "$lfwd" ] || [ -L "$lfwd" ]; } && ! _bridge_fwd_ours "$lfwd" "$local_planted" "$mpath" "$dev"; then
      err "stopping: $lfwd is not this bridge's forward socket, and the tunnel would replace it"
      break
    fi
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

  local sd refused=0
  for sd in "${dirs[@]}"; do
    [ -f "$sd/meta" ] || continue
    _bridge_meta_read "$sd/meta"
    # The device is read back from the state file: shown as one line.
    local shown_dev; shown_dev="$(printf '%s' "$bm_device" | comm_show_far --line)"
    log "tearing down bridge to $shown_dev ..."
    touch "$sd/stop"
    [ -f "$sd/supervisor.pid" ] && comm_kill_hard "$(cat "$sd/supervisor.pid")"
    [ -f "$sd/tunnel.pid" ]     && comm_kill_hard "$(cat "$sd/tunnel.pid")"
    # Nothing is removed, here or on the device, unless every value read back
    # is what claude_bridge writes for this folder.
    local problem; problem="$(_bridge_meta_problem "$sd")"
    if [ -n "$problem" ]; then
      warn "not removing the bridge in ${sd%/}: $problem; its folder is left in place"
      refused=1
      continue
    fi
    local device="$bm_device" remote_pid="$bm_remote_pid" lfwd="$bm_lfwd" rfwd="$bm_rfwd"
    local local_planted="$bm_local_planted" mpath="$bm_mpath"
    local mypid="${mpath##*/}"; mypid="${mypid%.sock}"
    sleep 1
    # Only what the bridge made is removed: its plant (marked with its key for
    # this device) and its forward socket. Anything else at those paths (a
    # local session that holds the pid now, this session's own files) is
    # left, and said.
    if [ -e "$local_planted" ] || [ -L "$local_planted" ]; then
      if _bridge_planted_ours "$local_planted" "$device"; then
        rm -f "$local_planted" 2>/dev/null || true
      else
        warn "leaving $local_planted: it is not this bridge's plant"
      fi
    fi
    on_device "$device" "rm -f .claude/sessions/$mypid.json" 2>/dev/null || true
    if [ -e "$lfwd" ] || [ -L "$lfwd" ]; then
      if _bridge_fwd_ours "$lfwd" "$local_planted" "$mpath" "$device" \
          && [ -z "$(_claude_pick local "$remote_pid")" ]; then
        rm -f "$lfwd" 2>/dev/null || true
      else
        warn "leaving $lfwd: it is not this bridge's forward socket"
      fi
    fi
    on_device "$device" "rm -f $(comm_shq "$rfwd")" 2>/dev/null || true
    rm -rf "$sd"
    ok "bridge to $shown_dev removed"
  done
  return "$refused"
}
