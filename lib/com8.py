#!/usr/bin/env python3
"""com8 — the communicate fabric daemon (agent-fabric v1).

One per-device daemon that gives agents durable identity and a durable
address, independent of any process or session:

  * identities   `claim <name>` binds a STABLE socket <sockdir>/com8-<name>.sock
                 and plants a sweep-proof Claude sidecar, so the name is
                 messageable (SendMessage / cc-socks) even when no session
                 backs it. Never pid-derived paths.
  * mailboxes    every inbound frame is appended durably to
                 $COM8_STATE/mail/<name>/inbox.jsonl before anything else.
  * store→wake   when a REAL session with that name is alive (sidecar name
                 match + live socket), the com8 unplants its own sidecar
                 and drains undelivered mail into the session as protocol
                 turns; when the session dies it replants and holds.
  * liveness     measured, never inferred from a file existing. probe =
                 connect + recv(1): fast EOF => dead, timeout => a live
                 listener holds the line. The com8 probes ITS OWN
                 published sockets too (self-probe), provenance-labelled.
  * links        com8↔com8, one per device pair. Outbound only
                 (`ssh -N -L` toward the peer's inbound socket for THIS
                 device) so inbound and outbound fail independently.

State layout ($COM8_STATE = ${COMM_STATE:-~/.local/state/communicate}/com8):
  daemon.pid daemon.log daemon.lock/   singleton bookkeeping
  com8.sock                              control socket (CLI ops, one JSON/conn)
  identities.json                      claimed names (reloaded on start)
  mail/<name>/inbox.jsonl + .cursor    the durable address
  in/<device>.sock                     link inbound (arrival-line attribution)
  links.json  links/<device>.sock      link outbound state + local ends
  out/<device>/<ts>-<id>.json          outbound queue (at-least-once + ack)
  seen/<device>                        dedup ring of received msg_ids
  routes.json                          materialized routes + measured liveness

Identity sockets live in a per-user directory (see resolve_sock_dir), never a
newly created shared /tmp/cc-socks; the device name is resolve_device's.

Env: COMM_STATE, COM8_SOCK_DIR, COM8_SESSIONS_DIR, COM8_SELF, COM8_TICK, COM8_PROBE.
"""
from concurrent.futures import ThreadPoolExecutor
import copy
import json
import os
import re
import select
import shlex
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import uuid
import zlib

# Installed release payloads are immutable. Service managers invoke this file
# directly, so correctness cannot depend on a shell setting Python's -B flag.
sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cc_peer  # deliver, _sidecar_obj, _read_line, _extract_text, _addr_from
import com8_text  # how text from another machine is shown (one module, shared)
import com8_seat  # the seat plane (tmux driver); imported lazily-usable, no tmux at import
import com8_workspace  # the workspace axis (git interrogation, worktrees)
from com8_payload import KERNEL_FILES


# ---- paths / env -------------------------------------------------------------

def state_root():
    base = os.environ.get("COMM_STATE") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"),
        "communicate")
    return os.path.join(base, "com8")


# ---- where COM8 binds its own sockets --------------------------------------------
#
# COM8's own sockets are identity plants (<dir>/com8-<name>.sock), proxies and
# the sockets boxed identities publish. Claude Code's sessions keep their
# sockets wherever Claude Code puts them (${XDG_RUNTIME_DIR:-/tmp}/cc-socks by
# default) and are found through their sidecars' messagingSocketPath, so the
# two need not share a directory: a plant elsewhere is still listed, messaged
# and answered by its sidecar's path (only Claude Code's delivery receipts,
# which COM8 does not read, need one directory).
#
# The shared /tmp/cc-socks belongs to whichever account creates it first, and
# a 0700 directory of one account blocks every other account on the machine.
# So COM8 never creates it, and keeps sockets there only when it is where an
# earlier daemon's identities already live (so their addresses keep working)
# and it is this account's own, not group- or world-writable. Otherwise:
#
#   1. COM8_SOCK_DIR, when set;
#   2. the directory an earlier daemon of this state root kept its identities
#      in (routes.json), if it still exists and is this account's own;
#   3. $XDG_RUNTIME_DIR/cc-socks, if XDG_RUNTIME_DIR is this account's own;
#   4. ~/.local/run/cc-socks.

_CLAUDE_ADDRESS_RE = re.compile(r"[A-Za-z0-9%:_/.\-]+\Z")  # what Claude Code accepts after "uds:"


def private_dir_ok(d, uid=None):
    """An existing directory COM8 may keep sockets in without taking it from
    anyone: a real directory (not a link), owned by this account and writable
    by nobody else."""
    try:
        st = os.lstat(d)
    except OSError:
        return False
    uid = os.getuid() if uid is None else uid
    return stat.S_ISDIR(st.st_mode) and st.st_uid == uid and not st.st_mode & 0o022


def _recorded_sock_dir(root):
    """The socket directory an earlier daemon of this state root reported in
    routes.json, when it left identities whose addresses point there."""
    routes = _read_json(os.path.join(root, "routes.json"), None)
    me = routes.get("self") if isinstance(routes, dict) else None
    d = me.get("sock_dir") if isinstance(me, dict) else None
    if not isinstance(d, str) or not os.path.isabs(d):
        return None
    identities = _read_json(os.path.join(root, "identities.json"), None)
    return d if isinstance(identities, dict) and identities else None


def resolve_sock_dir(root=None, uid=None):
    """Where COM8 binds its own sockets, and why: (dir, source), source one of
    "explicit", "recorded", "runtime", "per-user". Reads only."""
    explicit = os.environ.get("COM8_SOCK_DIR")
    if explicit:
        return explicit, "explicit"
    recorded = _recorded_sock_dir(root or state_root())
    if recorded and private_dir_ok(recorded, uid):
        return recorded, "recorded"
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime and os.path.isabs(runtime) and private_dir_ok(runtime, uid):
        return os.path.join(runtime, "cc-socks"), "runtime"
    return os.path.join(os.path.expanduser("~"), ".local", "run", "cc-socks"), "per-user"


def sock_dir():
    return resolve_sock_dir()[0]


def sessions_dir():
    d = os.environ.get("COM8_SESSIONS_DIR")
    if d:
        return d
    return os.path.join(os.environ.get("CLAUDE_CONFIG_DIR")
                        or os.path.expanduser("~/.claude"), "sessions")


def ensure_dir_0700(d):
    """comm_ensure_socket_dir semantics: exists, owned by us, mode 0700.
    Refuses a pre-created dir owned by someone else or group/world-accessible."""
    os.makedirs(d, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    st = os.stat(d)
    if st.st_uid != os.getuid():
        raise RuntimeError("refusing dir %s: not owned by us (uid=%d)" % (d, st.st_uid))
    if stat.S_IMODE(st.st_mode) != 0o700:
        raise RuntimeError("refusing dir %s: mode %o is not 700" % (d, stat.S_IMODE(st.st_mode)))


# ---- the device name -----------------------------------------------------------
#
# A device name travels: it is the `device` in name@device addresses and reply
# tokens, the key every peer files its link to this device under, and the
# `device` of a card. It must not change underneath them, and by default it
# must not carry a person's name. So it is chosen once and saved:
#
#   1. COM8_SELF, when set (an explicit name always wins);
#   2. the name the installed managed service pins for this state root (its
#      COM8_SELF in the installer's ledger, install.json);
#   3. the name saved in <state>/device.json at an earlier start;
#   4. the name an earlier daemon of this state root ran under, from its
#      routes.json (an upgrade from a release that did not save the name keeps
#      it, even a DHCP-looking hostname; a running daemon writes it every tick);
#   5. otherwise the neutral default, default_device_name().
#
# This is the one order: `com8 start`, the installer (which asks
# `com8.py selfname --json`), the setup plan and doctor all use it. The daemon
# saves the name it runs under at start; selfname only reads, so a preview
# saves nothing.

DEVICE_FILE = "device.json"
_DEVICE_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")


def _machine_identifier():
    """This machine's own stable identifier, never shown or sent anywhere:
    macOS's IOPlatformUUID, else systemd/dbus's machine-id, else a hardware
    network address. None if there is none (a container without a machine-id,
    whose address is random)."""
    if sys.platform == "darwin":
        try:
            out = subprocess.run(["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
                                 capture_output=True, text=True, timeout=5,
                                 stdin=subprocess.DEVNULL)
            m = re.search(r'"IOPlatformUUID"\s*=\s*"([0-9A-Fa-f-]{36})"', out.stdout or "")
            if m:
                return m.group(1).upper()
        except (OSError, subprocess.SubprocessError):
            pass
    for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            with open(path, encoding="ascii", errors="replace") as f:
                value = f.read().strip()
            if value:
                return value
        except OSError:
            pass
    node = uuid.getnode()
    if not (node >> 40) & 1:  # Python sets the multicast bit on an address it made up
        return "node-%012x" % node
    return None


def default_device_name(identifier=None, uid=None, platform=None, hostname=None):
    """The neutral default: "mac-" or "linux-" and ten hex digits (40 bits). It
    is derived, not drawn at random: a salted hash of the machine's identifier
    and this account's uid. So a computation gives the name a first start will
    save (a preview, a hub enrollment), two accounts on one machine get
    different names, and the name reveals neither the hostname, the account nor
    the identifier. Without any stable identifier, the hostname at that moment
    stands in for it; the first start saves the result either way. Cloned
    machines that share an identifier share this name: a link refuses to
    re-point to another device without confirmation (_do_link)."""
    import hashlib
    identifier = identifier or _machine_identifier()
    if not identifier:
        import platform as platform_module
        identifier = "host-" + (hostname or platform_module.node() or "localhost")
    uid = os.getuid() if uid is None else uid
    # surrogateescape: a hostname that is not UTF-8 is hashed as its own bytes.
    digest = hashlib.sha256(("com8-device-name-v1\0%s\0%d" % (identifier, uid))
                            .encode("utf-8", "surrogateescape")).hexdigest()[:10]
    platform = platform or sys.platform
    return "%s-%s" % ({"darwin": "mac", "linux": "linux"}.get(platform, "device"), digest)


def _recorded_device(root):
    """The device name an earlier daemon of this state root reported in its
    routes.json, or None."""
    routes = _read_json(os.path.join(root, "routes.json"), None)
    me = routes.get("self") if isinstance(routes, dict) else None
    name = me.get("device") if isinstance(me, dict) else None
    return name if isinstance(name, str) and _DEVICE_RE.match(name) else None


def _service_device(root):
    """The name the installed managed service pins (COM8_SELF in the
    installer's ledger), when that service runs this same state root."""
    data = os.environ.get("COMMUNICATE_DATA") or os.path.join(
        os.path.expanduser("~"), ".local", "share", "communicate")
    ledger = _read_json(os.path.join(data, "install.json"), None)
    service = ledger.get("service") if isinstance(ledger, dict) else None
    env = service.get("environment") if isinstance(service, dict) else None
    if not isinstance(env, dict):
        return None
    state = env.get("COMM_STATE") or service.get("state")
    if (not isinstance(state, str) or not state
            or os.path.realpath(os.path.join(state, "com8")) != os.path.realpath(root)):
        return None
    name = env.get("COM8_SELF")
    # As recorded: resolve_device checks it before trimming spaces, so a control
    # character at either end is refused, not trimmed away.
    return name if isinstance(name, str) and name.strip() else None


class DeviceNameError(ValueError):
    """A device name COM8 will not use. The message says where it came from, the
    character and how to fix it."""


DEVICE_NAME_LIMIT = 128  # UTF-8 bytes: the bus hub's limit for the same name


def device_name_problem(name, source, root=None):
    """Why `name` cannot be this device's name, or None. A device name is part
    of every name@device address and the label other devices show, so it
    follows the bus hub's display rule for names: no Unicode control (Cc),
    format (Cf: zero-width and bidi marks) or surrogate (Cs) character, not
    empty, at most 128 UTF-8 bytes. `source` is a resolve_device source, or the
    command-line flag that gave the name."""
    import unicodedata
    root = root or state_root()
    where, fix = {
        "explicit": ("The device name in COM8_SELF", "Set COM8_SELF to a name without it, or unset it."),
        "service": ("The device name the installed service records (COM8_SELF in %s)" % os.path.join(
            os.environ.get("COMMUNICATE_DATA") or os.path.join(os.path.expanduser("~"), ".local", "share", "communicate"),
            "install.json"), "Run com8 setup --service with COM8_SELF set to another name."),
        "saved": ("The device name saved in %s" % os.path.join(root, DEVICE_FILE),
                  "Set COM8_SELF to choose another name."),
        "recorded": ("The device name an earlier daemon recorded in %s" % os.path.join(root, "routes.json"),
                     "Set COM8_SELF to choose another name."),
    }.get(source, ("The name given with %s" % source, "Choose a name without it."))
    for position, character in enumerate(name, 1):
        if unicodedata.category(character) in ("Cc", "Cf", "Cs"):
            return ("%s has U+%04X at character %d, an invisible or control character. A device name is part of "
                    "every name@device address, so COM8 does not use it. %s" % (where, ord(character), position, fix))
    if not name.strip():
        return "%s is empty. %s" % (where, fix)
    size = len(name.encode("utf-8"))
    if size > DEVICE_NAME_LIMIT:
        return "%s is %d bytes long; a device name is at most %d bytes (UTF-8). %s" % (where, size, DEVICE_NAME_LIMIT, fix)
    return None


def check_device_name(name, source, root=None):
    """`name`, or DeviceNameError with device_name_problem's message."""
    problem = device_name_problem(name, source, root)
    if problem:
        raise DeviceNameError(problem)
    return name


def resolve_device(root=None):
    """The device name and where it came from: (name, source), source one of
    "explicit", "service", "saved", "recorded", "default". Reads only. A name
    with an invisible or control character, an empty or an over-long one is
    refused (DeviceNameError), whatever its source, never replaced."""
    root = root or state_root()
    explicit = os.environ.get("COM8_SELF")
    if explicit:
        return check_device_name(explicit, "explicit", root), "explicit"
    service = _service_device(root)
    if service:
        return check_device_name(service, "service", root).strip(), "service"
    saved = _read_json(os.path.join(root, DEVICE_FILE), None)
    name = saved.get("device") if isinstance(saved, dict) else None
    if isinstance(name, str) and _DEVICE_RE.match(name):
        return check_device_name(name, "saved", root), "saved"
    recorded = _recorded_device(root)
    if recorded:
        return check_device_name(recorded, "recorded", root), "recorded"
    return check_device_name(default_device_name(), "default", root), "default"


def save_device(root, name, source):
    """Record the name this daemon runs under, so the next start without
    COM8_SELF keeps it. Never records a name a peer would refuse."""
    if not _DEVICE_RE.match(name or ""):
        return False
    saved = _read_json(os.path.join(root, DEVICE_FILE), None)
    if isinstance(saved, dict) and saved.get("device") == name:
        return True
    _atomic_write(os.path.join(root, DEVICE_FILE),
                  json.dumps({"device": name, "source": source,
                              "saved_at": time.time()}, indent=1) + "\n")
    return True


def self_device():
    return resolve_device()[0]


_DIAL_HOST_RE = re.compile(r"[A-Za-z0-9_.:%\-]{1,253}\Z")


def self_dial_host(device=None):
    """The host part a peer should ssh to when nothing better is known (a
    card's addr, pair's and adopt's reverse leg). This is not the device name,
    which may be the neutral default and never resolve: COM8_DIAL_HOST when
    set, else the Tailscale MagicDNS name when Tailscale is up, else the short
    hostname, as earlier releases used for both. pair --addr-me still overrides
    it for one pairing."""
    explicit = os.environ.get("COM8_DIAL_HOST")
    if explicit:
        if _DIAL_HOST_RE.match(explicit) and not explicit.startswith("-"):
            return explicit
        sys.stderr.write("com8: ignoring COM8_DIAL_HOST %r: not a host name\n" % explicit)
    try:
        out = subprocess.run(["tailscale", "status", "--json"],
                             capture_output=True, text=True, timeout=5,
                             stdin=subprocess.DEVNULL)
        dns = (json.loads(out.stdout or "{}").get("Self") or {}).get("DNSName", "")
        if dns:
            return dns.split(".")[0]
    except Exception:
        pass
    import platform
    return (platform.node().split(".")[0] or device or "localhost").lower()


def getpass_user():
    for k in ("COM8_FLEET_USER", "USER", "LOGNAME"):
        v = os.environ.get(k)
        if v:
            return v
    try:
        import getpass
        return getpass.getuser()
    except Exception:
        return "user"


# The daemon's code version, surfaced in status so a stale running daemon is
# detectable (a git pull or npm upgrade never restarts a KeepAlive'd daemon —
# without this field nothing can even say the code on disk moved on).
COM8_VERSION = "0.8.0"
# Resolve once at module load. A running daemon must continue to report its
# actual code even after the installer's /current symlink changes underneath it.
COM8_SOURCE_FILE = os.path.realpath(__file__)
try:
    with open(os.path.join(os.path.dirname(os.path.dirname(COM8_SOURCE_FILE)),
                           "release.json")) as _release_file:
        COM8_RELEASE = json.load(_release_file)
except (OSError, ValueError):
    COM8_RELEASE = {}

# A handle names the PERSON (the operator/user); every device and agent hangs
# under it, and other fleets reach local agents as <agent>@<handle>. Handles
# share the fleet-petname suffix namespace, so they keep the conservative
# grammar (no dots/underscores — those stay legal in agent/device names).
_HANDLE_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}\Z")


def load_user(root):
    """Read user.json — the persisted person record (the fleet.json the
    crossfleet design specified and never built). Returns the dict, or None.
    NEVER creates or repairs the file: the claim ceremony (com8 init) is the
    only writer. A missing/invalid record means degraded mode (cards carry
    user: null, trust verbs refuse), not a silently regenerated identity —
    lazy regeneration here is how one human quietly becomes two."""
    p = os.path.join(root, "user.json")
    try:
        with open(p) as f:
            u = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(u, dict):
        return None
    handle = u.get("handle")
    # A non-string handle (hand-edit, partial write, future writer) must
    # degrade to unclaimed, never crash run() before the control server is up
    # (KeepAlive would then crash-loop) — `or ""` sanitizes falsy, not wrong-type.
    if not isinstance(handle, str) or not _HANDLE_RE.match(handle) \
            or handle in Com8._RESERVED:
        return None
    return u


def _tailscale_ip():
    try:
        out = subprocess.run(["tailscale", "ip", "-4"],
                             capture_output=True, text=True, timeout=5)
        ip = (out.stdout or "").strip().split("\n")[0].strip()
        if ip.startswith("100."):
            return ip
    except Exception:
        pass
    return None


def probe(path, timeout=0.35):
    """Measured liveness (never file-existence): connect then recv(1).
    A dead listener EOFs in milliseconds; a live one holds the line until we
    time out. No socket / connection refused => dead."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(path)
        try:
            b = s.recv(1)
            return "dead" if b == b"" else "live"
        except socket.timeout:
            return "live"
    except OSError:
        return "dead"
    finally:
        try:
            s.close()
        except OSError:
            pass


PROBES_AT_ONCE = 8   # how many sockets this process asks about side by side at the same time
_probers = None
_probers_lock = threading.Lock()


def _probe_pool():
    """The helpers that ask about sockets side by side. One set for the
    process: several statuses at once share it and wait their turn, so the
    side-by-side probes in flight are never more than PROBES_AT_ONCE, however
    many callers there are. More than that many statuses at once are
    therefore slower than they were. A caller with a single socket, and
    every single `probe` elsewhere, asks for itself as before."""
    global _probers
    with _probers_lock:
        if _probers is None:
            _probers = ThreadPoolExecutor(max_workers=PROBES_AT_ONCE,
                                          thread_name_prefix="com8-probe")
        return _probers


def probe_many(paths, timeout=0.35):
    """`probe` for several sockets side by side: {path: state}, in the order
    the paths were given, each path once.

    Every socket gets the probe a single `probe` makes, with the same wait,
    so what is said of one does not depend on how many others are asked
    about. What changes is the time: a live socket costs a probe its whole
    wait, and one after another a status waited that long for each. Side by
    side it is one wait for every PROBES_AT_ONCE sockets."""
    paths = list(dict.fromkeys(paths))
    if len(paths) < 2:
        return {path: probe(path, timeout) for path in paths}
    # map() answers in the order asked, whichever probe finishes first.
    return dict(zip(paths, _probe_pool().map(lambda path: probe(path, timeout), paths)))


def _decode_seat_reply(line):
    """A send cannot safely infer success from contradictory fields."""
    def unique_fields(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("duplicate field in seat receipt")
        return fields
    return json.loads(line.decode("utf-8"), object_pairs_hook=unique_fields)


def _atomic_write(path, data):
    # Unique temp name: concurrent writers must not clobber each other's
    # in-flight temp file (interleaved persists could drop the newest state).
    tmp = "%s.tmp-%s" % (path, uuid.uuid4().hex[:8])
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(data)
    os.replace(tmp, path)


def _acknowledged(conn, seconds, clock=time.monotonic):
    """Whether the caller on `conn` answers `{"ack": true}` within `seconds`.

    The time is for the whole answer. However its bytes arrive, the wait ends
    then: a caller that keeps sending without ever finishing a line does not
    stretch it. `clock` is the test's own when a test supplies one."""
    end, said = clock() + seconds, b""
    try:
        while b"\n" not in said and len(said) < 4096:
            left = end - clock()
            if left <= 0:
                break   # however much it has said, it has not acknowledged in time
            conn.settimeout(left)
            part = conn.recv(4096)
            if not part:
                break
            said += part
        if b"\n" not in said:
            return False   # not a whole line: the caller closed, or its time ran out first
        reply = json.loads(said.split(b"\n", 1)[0].decode("utf-8", "replace"))
        return isinstance(reply, dict) and reply.get("ack") is True
    except (OSError, ValueError):
        return False


class NegativeAck(Exception):
    """The far com8 answered with a well-formed refusal ({"ok": false}).
    Retrying is pointless — the envelope must be dead-lettered, not requeued,
    or one poison message wedges every later message to that device."""


def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


# from-name attribution inside a cross-session-message wrapper (cc_peer._wrap).
_FROM_NAME_RE = re.compile(r'<cross-session-message\b[^>]*\bfrom-name="([^"]*)"')


# ---- the daemon ----------------------------------------------------------------

def _ask_timeout(value):
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    # Reserve space for the client's socket grace period.
    if not isinstance(value, bool) and 0 < seconds <= threading.TIMEOUT_MAX - 15:
        return seconds
    return None


class Com8:
    def __init__(self):
        self.root = state_root()
        self.sockdir, self.sockdir_source = resolve_sock_dir(self.root)
        self.sessdir = sessions_dir()
        self.device, self.device_source = resolve_device(self.root)
        self.pid = os.getpid()
        self.tick_s = float(os.environ.get("COM8_TICK") or 2)
        self.probe_s = float(os.environ.get("COM8_PROBE") or 30)
        self.mu = threading.Lock()
        self.spawning = set()  # guarded by mu, never hold mu while waiting on tmux
        self.retiring = set()  # pane IDs fenced during a supervised handover
        self.mail_mu = threading.Lock()
        self.mail_cv = threading.Condition()   # signals wait_for_message pollers
        # Cross-fleet: per-fleet grant sets (which local names a foreign fleet
        # may address) and a control-plane token (gates com8.sock once a fleet
        # link exists). Both loaded/created in run().
        self.grants = {}       # fleet -> set of names (HUMAN grants, permanent)
        self.grant_auto = {}   # fleet -> {name: expiry} (return paths, TTL'd)
        self.grant_auto_saved = {}  # fleet -> {name: last-PERSISTED expiry}
        self.grant_fp = {}     # fleet -> key fingerprint pinned at first grant
        # One lock for all three grant maps: sends auto-grant on the control
        # thread while link threads check _is_granted — an unlocked rebind of
        # grant_auto measurably lost return paths (21/400 under concurrency).
        # Order: grants_mu OUTER, self.mu inner (only _pin_grant_fp nests).
        self.grants_mu = threading.Lock()
        self.control_token = ""
        # The person this fabric belongs to (user.json) — None until the claim
        # ceremony runs. Loaded in run(); user-set is the only writer.
        self.user = None
        self.claim_mu = threading.RLock()   # serializes claim/proxy/release/rebind
        self.deliver_mu = {}                # name -> Lock (one drain per name)
        self.stop_ev = threading.Event()
        self.identities = {}   # name -> {"sock", "claimed_at", "kind", ["home"]}
        # Records that failed to re-bind at load (e.g. a now-too-long socket
        # path): kept verbatim so persist round-trips them instead of ERASING
        # the durable record (workspace/card/mail) of an identity we merely
        # can't serve this session.
        self._parked_idents = {}
        self._parked_why = {}    # name -> why a parked identity is not answering
        self._bind_errs = {}     # name -> the last proxy bind error
        self._parked_links = {}
        self.seen = {}         # name -> set of received msg_ids (dedup)
        self.links = {}        # device -> {"addr", "sock", "created_at"}
        self.link_in = {}      # device -> inbound server socket (arrival line)
        self.seen_dev = {}     # device -> set of received envelope msg_ids
        self.link_state = {}   # device -> {"backoff_s","backoff_until","last_ok","last_err"}
        self.ssh_procs = {}    # device -> Popen of the ssh -N -L child
        self.out_ev = threading.Event()
        # Reply slots keyed by correlation ID. Strict slots also record the
        # outbound link before the request becomes visible to its recipient.
        self.pending = {}
        self.pending_by_asker = {}   # asker -> [corr, ...] FIFO for natural-reply fallback
        self.pending_mu = threading.Lock()
        self._seat = None            # lazily-built SeatDriver (needs tmux at runtime)
        self.routes = {}       # latest materialized snapshot (dict)
        self.log_f = None

    # -- logging --
    def log(self, *parts):
        line = "%s %s\n" % (time.strftime("%H:%M:%S"), " ".join(str(p) for p in parts))
        try:
            self.log_f.write(line)
            self.log_f.flush()
        except Exception:
            sys.stderr.write(line)

    # -- filesystem layout --
    def path(self, *p):
        return os.path.join(self.root, *p)

    def setup_dirs(self):
        ensure_dir_0700(self.root)
        if self.sockdir_source == "per-user":
            # ~/.local/run is this account's runtime folder, as adopt and pair
            # make it on a shared machine: private from its first moment.
            os.makedirs(os.path.dirname(self.sockdir), mode=0o700, exist_ok=True)
        ensure_dir_0700(self.sockdir)
        for sub in ("mail", "in", "links", "out", "seen"):
            os.makedirs(self.path(sub), exist_ok=True)
        self.log_f = open(self.path("daemon.log"), "a", encoding="utf-8")

    # -- singleton --
    def _pid_is_com8(self, pid):
        """Is this pid actually a com8 daemon of ours? Pids get reused —
        especially across reboots — so a live pid alone proves nothing."""
        try:
            out = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)],
                                 capture_output=True, text=True, timeout=5)
            return "com8" in (out.stdout or "")
        except Exception:
            return False

    def acquire_singleton(self):
        lockdir = self.path("daemon.lock")
        pidfile = self.path("daemon.pid")
        for attempt in (1, 2, 3):
            try:
                os.mkdir(lockdir)
                break
            except FileExistsError:
                # The truth test is "does the control socket answer" — never
                # pid arithmetic alone (kill -9 + reboot leaves a stale lock,
                # and the old pid may now belong to anything, even another
                # user's process, where kill(0) raises PermissionError).
                if probe(self.path("com8.sock")) == "live":
                    sys.stderr.write("com8 already running (control socket answers)\n")
                    sys.exit(3)
                oldpid = None
                try:
                    with open(pidfile) as f:
                        oldpid = int(f.read().strip())
                except (OSError, ValueError):
                    pass
                if oldpid is None:
                    # Lock present but no pidfile yet = ANOTHER daemon is between
                    # its mkdir and its pidfile write (the concurrent-autostart
                    # window two MCP clients can hit). Do NOT reclaim the lock —
                    # that would delete the winner's lock and split-brain. Back
                    # off and re-probe; the winner binds com8.sock within a beat.
                    if attempt < 3:
                        time.sleep(0.4 * attempt)
                        continue
                    sys.stderr.write("another com8 is starting; giving way\n")
                    sys.exit(3)
                if oldpid:
                    try:
                        os.kill(oldpid, 0)
                        alive = True
                    except (ProcessLookupError, PermissionError, OSError):
                        alive = False
                    if alive and self._pid_is_com8(oldpid):
                        sys.stderr.write("com8 lock held by live com8 pid %d "
                                         "with a dead control socket — refusing "
                                         "to double-bind\n" % oldpid)
                        sys.exit(3)
                # stale lock (dead pid, reused pid, or foreign pid): reclaim
                try:
                    os.rmdir(lockdir)
                except OSError:
                    pass
                if attempt == 2:
                    sys.stderr.write("could not acquire daemon lock\n")
                    sys.exit(3)
        with open(pidfile, "w") as f:
            f.write(str(self.pid))

    # -- sockets --
    # The AF_UNIX sun_path cap: 104 bytes on macOS (→103 usable after the NUL),
    # 108 on Linux (→107). Guard at the real per-platform limit — a lower bound
    # would reject paths that bound fine before and, worse, make restore treat
    # a live record as unloadable.
    _SUN_PATH_MAX = 103 if sys.platform == "darwin" else 107

    def bind_unix(self, path, backlog=64):
        if len(path.encode()) > self._SUN_PATH_MAX:
            raise OSError(
                "socket path too long (%d bytes; this platform caps sun_path at "
                "%d): %s — shorten the name, or move its parent to a shorter "
                "folder of your own (COM8_SOCK_DIR for identity sockets, "
                "COMM_STATE for the state root; e.g. ~/.c8)"
                % (len(path.encode()), self._SUN_PATH_MAX, path))
        if os.path.exists(path):
            os.unlink(path)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(path)
        os.chmod(path, 0o600)
        srv.listen(backlog)
        return srv

    # -- identities ------------------------------------------------------------
    #
    # A claimed identity is: a STABLE socket <sockdir>/com8-<name>.sock (bound for
    # the daemon's whole life — cached senders and links keep working), a
    # sweep-proof sidecar (our live pid; version "communicate-com8" so the
    # reconciler can tell our plants from real sessions), and a mailbox dir.

    _NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
    _RESERVED = {"pm", "self", "all", "com8"}

    def identity_sock(self, name, short_ok=False):
        """<sockdir>/com8-<name>.sock. A name that does not fit the platform's
        socket-path cap there (a name restored after the folder moved, a
        proxy, mail for a name claimed elsewhere) gets a short stable socket
        instead when short_ok: c8h-<hash>.sock, never a name's plant. Its
        sidecar and the reply addresses it sends carry that path, so Claude
        Code lists, messages and answers the name as usual."""
        self._check_mailbox_name(name)
        path = os.path.join(self.sockdir, "com8-%s.sock" % name)
        if short_ok and len(path.encode()) > self._SUN_PATH_MAX:
            import hashlib
            path = os.path.join(self.sockdir, "c8h-%s.sock"
                                % hashlib.sha256(name.encode("utf-8")).hexdigest()[:16])
        return path

    def name_room(self):
        """How many bytes of a name fit in <sockdir>/com8-<name>.sock here."""
        return self._SUN_PATH_MAX - len(os.path.join(self.sockdir, "com8-").encode()) - len(".sock")

    def sidecar_path(self, name):
        """Discovery only LISTS sidecars whose filename is pid-shaped (verified
        live 2026-08-15: a com8-<name>.json plant survives the sweep but never
        appears in ListAgents; the same object as 3999901.json is listed).
        So: deterministic numeric filenames well above any real pid
        (macOS pid_max is 99998), linear-probed on cross-name collision."""
        n = 3000000 + (zlib.crc32(name.encode("utf-8")) % 900000)
        while True:
            p = os.path.join(self.sessdir, "%d.json" % n)
            d = _read_json(p, None)
            if d is not None and d.get("name") != name:
                n += 1
                continue
            if d is None:
                # Linux pid_max can be 4194304, overlapping this window; never
                # squat a slot whose number IS a live pid — a real session
                # could later write its own sidecar at that filename.
                try:
                    os.kill(n, 0)
                    alive = True
                except ProcessLookupError:
                    alive = False
                except OSError:
                    alive = True
                if alive:
                    n += 1
                    continue
            return p

    # One daemon per process. Serialize from snapshot through replace so an
    # older writer cannot restore relay consent after a disarm. Keep disk I/O
    # outside mu, which other operations need while waiting for the filesystem.
    _identity_writes = threading.Lock()

    def _persist_identities(self):
        with self._identity_writes:
            self._write_identity_snapshot()

    def _write_identity_snapshot(self):
        with self.mu:
            data = {n: {"claimed_at": e["claimed_at"],
                        "kind": e.get("kind", "local"),
                        "home": e.get("home"),
                        "seat": e.get("seat"),
                        "seat_relay": e.get("seat_relay", False),
                        **({"relay_pane": e["relay_pane"]} if e.get("relay_pane") else {}),
                        "boxed": e.get("boxed", False),
                        "aliases": e.get("aliases") or [],
                        "workspace": e.get("workspace"),
                        "place": e.get("place") or {
                            "kind": "boxed" if e.get("boxed") else "local",
                            "device": e.get("home")},
                        "surface": e.get("surface"),
                        "card": e.get("card"),
                        "supervision": e.get("supervision"),
                        "session": e.get("session")}
                    for n, e in self.identities.items()}
            # Persist an in-flight keyboard attempt as an ordinary disabled
            # binding, even when another identity triggered this snapshot.
            # Keep the live binding intact for the driver's ownership checks.
            epochs = getattr(self, "_relay_epochs", {})
            for name, record in data.items():
                if epochs.get(name, 0) % 2:
                    record["seat_relay"] = False
                    record.pop("relay_pane", None)
            # A name that became live supersedes its parked copy; round-trip the rest.
            for n in [n for n in self._parked_idents if n in data]:
                self._parked_idents.pop(n, None)
            for n, e in self._parked_idents.items():
                data.setdefault(n, e)
        _atomic_write(self.path("identities.json"), json.dumps(data, indent=1))

    def _plant(self, name):
        """Write the sidecar (compact separators — claude.sh greps it raw)."""
        ent = self.identities.get(name)
        if not ent:
            return
        obj = cc_peer._sidecar_obj(ent["sock"], name, self.pid)
        obj["version"] = "communicate-com8"
        os.makedirs(self.sessdir, exist_ok=True)
        tmp = self.sidecar_path(name) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, separators=(",", ":"))
        os.replace(tmp, self.sidecar_path(name))

    def _unplant(self, name):
        try:
            os.unlink(self.sidecar_path(name))
        except OSError:
            pass

    def _identity_server(self, name, srv):
        while not self.stop_ev.is_set():
            try:
                conn, _ = srv.accept()
            except OSError:
                return  # released or shutting down
            threading.Thread(target=self._identity_conn, args=(name, conn),
                             daemon=True).start()

    def _identity_conn(self, name, conn):
        raw = cc_peer._read_line(conn, timeout=2.0)
        try:
            conn.close()
        except OSError:
            pass
        line = raw.split(b"\n", 1)[0].strip()
        if not line:
            return  # liveness probe
        try:
            msg = json.loads(line.decode("utf-8", "replace"))
        except Exception:
            return
        if msg.get("type") != "user":
            return
        content = cc_peer._extract_text((msg.get("message") or {}).get("content"))
        if not content:
            return
        # Only a LEADING wrapper is attribution (that is where cc_peer._wrap
        # and Claude's own PCr() put it); a wrapper quoted mid-text is content
        # and must be neither trusted nor stripped.
        if content.startswith("<cross-session-message"):
            m = _FROM_NAME_RE.match(content)
            from_name = m.group(1) if m else None
            text = cc_peer._WRAP_INNER(content)
        else:
            from_name, text = None, content
        entry = {"ts": time.time(),
                 "msg_id": msg.get("msg_id") or uuid.uuid4().hex,
                 "from": cc_peer._addr_from(msg.get("from")) or "",
                 "from_name": from_name,
                 "text": text}
        with self.mu:
            ent = self.identities.get(name) or {}
            kind, home = ent.get("kind", "local"), ent.get("home")
        if kind == "proxy":
            # A frame to a remote peer: attribute the sender (session name by
            # reverse socket lookup, else the wrapper's from-name) and queue
            # the envelope toward the identity's home device.
            frm_id = (self._name_for_socket(entry["from"])
                      or entry["from_name"] or "unknown")
            self._queue_out(home, {"v": 1, "kind": "m", "to": name,
                                   "from": frm_id, "msg_id": entry["msg_id"],
                                   "text": entry["text"], "ts": entry["ts"]})
            self.log("queued for", "%s@%s" % (name, home), "from", frm_id)
            return
        if self._store(name, entry):
            self.log("stored for", name, "msg_id", entry["msg_id"])
            # A plain inbound to an asking identity may be a natural reply.
            self._resolve_ask_natural(name, entry["text"], entry.get("from_name"))
            try:
                self._deliver_pending(name)
            except Exception as e:
                self.log("wake failed:", name, e)

    # -- mail (the durable address) ---------------------------------------------

    def _mailbox_name_error(self, name, root=None):
        """Why `name` may not name a mailbox (or anything else kept per
        identity under `root`, the mail folder by default), or None. The sink
        check: every path built from an identity name passes through it, so no
        caller, local or arriving over a link, can reach outside the folder.
        The legitimate forms are exactly _valid_mailbox_name's: a bare
        identity name ([a-z0-9][a-z0-9._-]{0,63}), and a fleet-qualified proxy
        name (name@fleet). So '/', '..', an absolute path and control
        characters are refused, and the result must sit directly in `root`."""
        if not isinstance(name, str) or not self._valid_mailbox_name(name):
            return "invalid mailbox name %s" % _quoted(name)
        root = os.path.abspath(root or self.path("mail"))
        if os.path.dirname(os.path.abspath(os.path.join(root, name))) != root:
            return "mailbox name %s leaves %s" % (_quoted(name), root)
        return None

    def _check_mailbox_name(self, name, root=None):
        bad = self._mailbox_name_error(name, root)
        if bad:
            raise ValueError(bad)

    def mail_dir(self, name):
        self._check_mailbox_name(name)
        return self.path("mail", name)

    def box_dir(self, name, *rest):
        """A boxed identity's own folder (its outbox socket, dead letters)."""
        self._check_mailbox_name(name, self.path("boxes"))
        return self.path("boxes", name, *rest)

    def inbox_path(self, name):
        return os.path.join(self.mail_dir(name), "inbox.jsonl")

    def cursor_path(self, name):
        return os.path.join(self.mail_dir(name), ".cursor")

    def earlier_path(self, name):
        return os.path.join(self.mail_dir(name), ".earlier")

    def _read_earlier(self, name):
        """How many messages were in `name`'s inbox before its first pull and
        have not been reported to a caller that acknowledged; None if none."""
        try:
            with open(self.earlier_path(name)) as f:
                return int(f.read().strip() or 0) or None
        except (OSError, ValueError):
            return None

    def _notice_ahead(self, name, cur):
        """The count of older mail that a delivery starting at `cur` hands
        over: `.earlier` when it is ahead of the cursor, as it is for the mail
        a name moved here without a record brought with it; else None. A cursor at or past the
        count means that mail was set aside by a first pull: delivering later
        mail does not hand it to anybody. Caller holds mail_mu."""
        earlier = self._read_earlier(name)
        return earlier if earlier and earlier > cur else None

    def _count_delivered(self, name, upto, notice=None):
        """Count the inbox up to line `upto` as delivered by a push or the
        seat relay; the cursor never moves back. `notice` is what
        `_notice_ahead` said as the delivery began. Such a delivery begins
        with the older mail the count stood for, so the count goes with its
        first message: what is left of that mail is unread from then on, and
        a pull hands it over. A count kept until the delivery reached it could
        outlive the delivery, and a later `arrive` that moves the cursor past
        it would make a pull announce mail that was handed over. The caller
        passes None after the first message. Caller holds the name's deliver
        lock."""
        with self.mail_mu:
            if upto > self._read_cursor(name):
                self._write_cursor(name, upto)
            if notice:
                try:
                    os.unlink(self.earlier_path(name))
                except OSError:
                    pass

    def _read_cursor(self, name, *, strict=False):
        try:
            with open(self.cursor_path(name)) as f:
                text = f.read().strip()
            if strict and not (text.isascii() and text.isdecimal()):
                raise ValueError("invalid mailbox cursor")
            return int(text or 0)
        except FileNotFoundError:
            return 0  # a mailbox may legitimately have no first cursor
        except (OSError, ValueError):
            if strict:
                raise
            return 0

    def _write_cursor(self, name, v):
        _atomic_write(self.cursor_path(name), str(int(v)))

    def _inbox_lines(self, name):
        try:
            with open(self.inbox_path(name), encoding="utf-8") as f:
                return f.readlines()
        except OSError:
            return []

    def _seed_seen(self, name):
        ids = set()
        for line in self._inbox_lines(name)[-200:]:
            try:
                mid = json.loads(line).get("msg_id")
                if mid:
                    ids.add(mid)
            except Exception:
                continue
        self.seen[name] = ids

    def _store(self, name, entry):
        """Durably append one inbox line. Returns False on a duplicate msg_id.
        The append happens BEFORE any delivery attempt — durability first.
        fsync'd (an acked message must survive power loss), and a torn final
        line from a past crash is newline-terminated so entries never merge.
        An invalid name raises before anything is touched (the sink check)."""
        self._check_mailbox_name(name)
        with self.mail_mu:
            ids = self.seen.setdefault(name, set())
            if entry["msg_id"] in ids:
                return False
            os.makedirs(self.mail_dir(name), exist_ok=True)
            p = self.inbox_path(name)
            prefix = b""
            try:
                if os.path.getsize(p) > 0:
                    with open(p, "rb") as rf:
                        rf.seek(-1, os.SEEK_END)
                        if rf.read(1) != b"\n":
                            prefix = b"\n"
            except OSError:
                pass
            with open(p, "ab") as f:
                f.write(prefix + (json.dumps(entry) + "\n").encode("utf-8"))
                f.flush()
                os.fsync(f.fileno())
            ids.add(entry["msg_id"])
        # Wake any wait_for_message long-pollers (MCP's inbound-wake for runtimes
        # with no socket push). _store is the mail-change event.
        with self.mail_cv:
            self.mail_cv.notify_all()
        return True

    # -- store→wake ---------------------------------------------------------------

    def _scan_sidecars(self):
        """One pass over the sessions dir -> {name: [real session sidecars]}.
        'Real' = not one of our own plants, pid alive, socket file present."""
        out = {}
        try:
            files = os.listdir(self.sessdir)
        except OSError:
            return out
        for fn in files:
            if not fn.endswith(".json"):
                continue
            d = _read_json(os.path.join(self.sessdir, fn), None)
            if not isinstance(d, dict) or d.get("version") == "communicate-com8":
                continue
            name, pid, sock = d.get("name"), d.get("pid"), d.get("messagingSocketPath")
            if not name or not pid or not sock:
                continue
            try:
                os.kill(int(pid), 0)
            except (OSError, ValueError):
                continue
            if not os.path.exists(sock):
                continue
            out.setdefault(name, []).append(d)
        return out

    @staticmethod
    def _choose_session(cands, measured=None):
        """Collision rule (names DO collide in the wild): prefer a probe-live
        socket, then interactive, then newest startedAt. Deterministic, so the
        choice doesn't flap; the probe only runs when there IS a collision.
        `measured` is {socket: state} for sockets that were probed already."""
        cands = sorted(cands, key=lambda d: (d.get("kind") == "interactive",
                                             d.get("startedAt") or 0), reverse=True)
        if len(cands) > 1:
            measured = measured or {}
            live = [d for d in cands
                    if (measured.get(d.get("messagingSocketPath") or "")
                        or probe(d.get("messagingSocketPath") or "")) == "live"]
            if live:
                return live[0]
        return cands[0] if cands else None

    # -- the claim binding ---------------------------------------------------------
    #
    # A session is pushed a name's mail when it carries the name natively (the
    # `name` in its session record, set by /rename or `com8 adopt`), or when it
    # claimed the name FOR ITSELF through its own COM8 MCP server (com8_claim).
    # The second is a binding: the identity records the one Claude Code session
    # that claimed it, as that session's record described it at the claim. Only
    # the MCP tool asks for one (`claim --mcp-session PID`, PID being the
    # server's parent); a claim from a shell, from spawn or from an ask never
    # binds. Nothing is typed into a pane and no session is renamed.
    #
    # Native beats bound: a live session that carries the name natively is
    # where native routing (route, SendMessage) resolves the name too, and it
    # is how 0.7.0 delivered; the binding is used only when no such session is
    # live. A binding lasts as long as the session's process. It is SET ASIDE,
    # not ended, while that process shows another conversation (/clear,
    # /resume change the record's sessionId; Claude Code sets a /rename name
    # aside in the same way) and is live again if the conversation comes back.
    # It ENDS when the name is released or leaves, when a seat is bound to the
    # name (spawn binds one), and on proof that the session is gone: its pid is
    # not running, or the record at that pid describes another process
    # (another startedAt or procStart: the pid was reused).

    def _claude_record(self, pid):
        """The Claude Code session record `<sessions>/<pid>.json` for `pid`, or
        None. Only a record Claude Code wrote counts: its `version` is Claude
        Code's own (a number such as 2.1.0). A sidecar that a daemon or bridge
        planted (`communicate-com8`, `communicate-peer`, an older daemon's
        `communicate-homi`) is never a session to bind."""
        d = _read_json(os.path.join(self.sessdir, "%d.json" % pid), None)
        if (not isinstance(d, dict) or d.get("pid") != pid
                or not re.match(r"[0-9]", str(d.get("version") or ""))
                or not d.get("messagingSocketPath")):
            return None
        return d

    def _binding_for_pid(self, pid):
        """(binding, None) for the live Claude Code session whose process is
        `pid`, or (None, why not)."""
        try:
            os.kill(pid, 0)
        except OSError:
            return None, "process %d is not running" % pid
        rec = self._claude_record(pid)
        if rec is None:
            return None, "process %d is not a Claude Code session with a messaging socket" % pid
        if not self._same_process(pid, rec):
            return None, ("the session record at pid %d was left by an earlier process, not by "
                          "the one running there now" % pid)
        if not os.path.exists(rec["messagingSocketPath"]):
            return None, "the Claude Code session in process %d has no messaging socket yet" % pid
        b = {"pid": pid, "bound_at": time.time()}
        for k in ("sessionId", "startedAt", "procStart"):
            if rec.get(k) is not None:
                b[k] = rec[k]
        return b, None

    def _binding_state(self, b):
        """("live" | "elsewhere" | "away" | "ended", record) for a binding.
        Only proof that the session is gone ends it; a record that cannot be
        read at the moment (it may be part way through a write) does not."""
        pid = b.get("pid")
        try:
            os.kill(int(pid), 0)
        except (OSError, TypeError, ValueError):
            return "ended", None
        rec = self._claude_record(int(pid))
        if rec is None:
            return "away", None
        for k in ("startedAt", "procStart"):
            if b.get(k) is not None and rec.get(k) != b[k]:
                return "ended", None       # another process has this pid now
        if not self._same_process(int(pid), rec):
            return "ended", None           # the record outlived its process; the pid is another's
        if b.get("sessionId") and rec.get("sessionId") != b["sessionId"]:
            return "elsewhere", rec        # the same process, another conversation
        if not os.path.exists(rec["messagingSocketPath"]):
            return "away", rec
        return "live", rec

    PROC_START_SLACK_S = 2.0   # how far apart two readings of one process's start may be
    PROC_START_CACHE_S = 10.0  # how long one reading of a pid's start is used

    def _same_process(self, pid, rec):
        """False on proof that the process now at `pid` did not write `rec`: it
        started after the record was written (startedAt), or not when the
        record's procStart says. A crashed session's record left at a pid that
        another process has since taken is not that process's. True when the
        start cannot be read."""
        cache = self.__dict__.setdefault("_proc_starts", {})
        now = time.monotonic()
        seen = cache.get(pid)
        if seen and now - seen[0] < self.PROC_START_CACHE_S:
            started = seen[1]
        else:
            started = _process_started(pid)
            cache[pid] = (now, started)
        if started is None:
            return True
        recorded = _lstart_epoch(rec.get("procStart"))
        if recorded is not None and abs(recorded - started) > self.PROC_START_SLACK_S:
            return False
        at = rec.get("startedAt")
        if (isinstance(at, (int, float)) and not isinstance(at, bool)
                and started > at / 1000.0 + self.PROC_START_SLACK_S):
            return False
        return True

    @staticmethod
    def _same_session(a, b):
        """Do two bindings name one session: the same process (pid and start)
        showing the same conversation?"""
        return all(a.get(k) == b.get(k) for k in ("pid", "startedAt", "procStart", "sessionId"))

    def _end_binding(self, name, b, why):
        """End `name`'s binding `b`, unless a later claim has replaced it."""
        with self.mu:
            ent = self.identities.get(name)
            if not ent or ent.get("session") != b:
                return
            ent.pop("session", None)
        self._persist_identities()
        self.log("session binding ended:", name, "pid", b.get("pid"), "-", why)

    def _bound_session(self, name):
        """The live session `name` is bound to, as its record (with "bound":
        True), or None. Ends the binding when the session is gone."""
        with self.mu:
            ent = self.identities.get(name)
            b = ent.get("session") if ent else None
            seat = ent.get("seat") if ent else None
        if not b:
            return None
        if seat:
            # A seat is the name's execution (seat bind ends a binding, and a
            # claim of a seated name never makes one): never the session.
            self._end_binding(name, b, "seat %s is bound to the name" % seat)
            return None
        state, rec = self._binding_state(b)
        if state == "ended":
            self._end_binding(name, b, "its session is gone")
            return None
        return dict(rec, bound=True) if state == "live" else None

    @staticmethod
    def _genuine_session(d):
        """Did Claude Code write this record (its version is Claude Code's own,
        a number), rather than a daemon or bridge that planted it?"""
        return bool(re.match(r"[0-9]", str((d or {}).get("version") or "")))

    @staticmethod
    def _claude_route_id(rec):
        """Compare the verified endpoint without exposing its socket path in spawn JSON."""
        import hashlib
        fields = [rec.get(k) for k in ("pid", "startedAt", "procStart", "sessionId", "messagingSocketPath")]
        return hashlib.sha256(json.dumps(fields).encode()).hexdigest()

    def _adoption_for(self, name):
        # A native --name can be visible before the seat has even been bound.
        with self.mu:
            if name in self.spawning:
                return {"status": "spawning"}
            ent = self.identities.get(name) or {}
            return (ent.get("supervision") or {}).get("adoption")

    def _adopted_session(self, adoption, candidates):
        if adoption.get("status") == "verified" and len(candidates) == 1:
            rec = candidates[0]
            if self._genuine_session(rec) and self._claude_route_id(rec) == adoption.get("route_id"):
                return rec
        return None

    def _route(self, name, smap=None, measured=None):
        """(session, "native" | "bound") for where `name`'s mail is pushed, or
        (None, None). A live Claude Code session that carries the name
        natively comes first (the collision rule picks one), then the live
        session its claim bound, then a sidecar another program planted under
        the name (as 0.7.0 pushed there): a plant never displaces a binding."""
        if smap is None:
            smap = self._scan_sidecars()
        adoption = self._adoption_for(name)
        if adoption is not None:
            sess = self._adopted_session(adoption, smap.get(name) or [])
            return (sess, "native") if sess else (None, None)
        genuine, planted = self._native_split(smap.get(name) or [])
        native = self._choose_session(genuine, measured)
        if native:
            return native, "native"
        bound = self._bound_session(name)
        if bound:
            return bound, "bound"
        plant = self._choose_session(planted, measured)
        return (plant, "native") if plant else (None, None)

    def _native_split(self, cands):
        """(sidecars Claude Code wrote, sidecars another program planted) of
        a name's candidates. A genuine session beats any plant, whatever their
        start times; the collision rule chooses within each kind only."""
        genuine = [d for d in cands if self._genuine_session(d)]
        return genuine, [d for d in cands if not self._genuine_session(d)]

    @staticmethod
    def _own_pull(callers, pid):
        """Is the pull described by `callers` the session `pid`'s own? An MCP
        pull (its command was given the server's parent as host) is the
        session's when that host is the session. A pull typed in a shell is the
        session's when only shells and command-line wrappers stand between it
        and the session: an agent the session started from its shell (a
        headless Codex, a script under python or node) that pulls its own name
        is another agent. Said, not proved, as anything on the control socket."""
        if not isinstance(callers, dict):
            return False
        if callers.get("host") is not None:
            return callers["host"] == pid
        chain = callers.get("chain") or []
        pids = [p for p, _ in chain]
        if pid not in pids:
            return False
        return all(_shell_command(comm) for _, comm in chain[:pids.index(pid)])

    def _session_for(self, name, smap=None, measured=None):
        """Where `name`'s mail is pushed (see `_route`), or None."""
        return self._route(name, smap, measured)[0]

    def _bind_conflict(self, name, b, native=True):
        """Why `b` may not take `name`, or None: another live session already
        receives the name's mail, natively or by its own binding. The first
        one keeps it until it releases the name or ends. `native=False` looks
        at the binding only (no scan of the sessions directory)."""
        with self._pull_mu:
            pulling = (self._pullers.get(name) is not None
                       and not self._own_pull(self._pull_callers.get(name), b["pid"]))
        if pulling:
            # An agent with no socket (Codex, Antigravity) that claimed the name
            # and is pulling its mail is its live receiver. Refused, not made a
            # plain claim: through MCP a plain claim lets the claimant pull as
            # well, and the two would split the name's mail. Only a running
            # pull is seen: between two pulls the name looks free. The claiming
            # session's own pull (see _own_pull) does not refuse it: the claim
            # binds, and that pull ends at its next look, as the mail is pushed
            # from then on.
            return ("%s is being pulled by another agent (a com8 wait --unread is running for it), "
                    "which receives its mail" % name)
        native = native and self._choose_session(
            self._native_split(self._scan_sidecars().get(name) or [])[0])
        if native and native.get("pid") != b["pid"]:
            return ("%s is carried natively by another live session (pid %s), "
                    "which receives its mail" % (name, native.get("pid")))
        with self.mu:
            ent = self.identities.get(name)
            cur = ent.get("session") if ent else None
        if cur and not self._same_session(cur, b):
            state, _rec = self._binding_state(cur)
            if state == "live":
                return ("%s is bound to another live Claude Code session (pid %s), "
                        "which receives its mail" % (name, cur.get("pid")))
        return None

    def _reply_addr(self, from_name):
        """Reply address for a delivered turn. NEVER the recipient's own
        socket: a protocol-faithful peer replying to `from` would loop the
        reply straight back into the same mailbox and session (with a codex
        peer behind the name — forever). The sender's identity/proxy socket
        routes replies correctly; otherwise a dead-drop path nothing listens
        on, so a reply fails visibly instead of looping silently."""
        if from_name:
            with self.mu:
                ent = self.identities.get(from_name)
            if ent:
                return ent["sock"]
        return self.path("drop.sock")

    @staticmethod
    def _delivery_entry(line):
        """Retain legacy text mail, but never treat a torn record as plain text.

        A partial JSON object can contain the question before its route pin.
        """
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError):
            if line.lstrip().startswith("{"):
                return None
            entry = None
        return entry if isinstance(entry, dict) else {"text": line.strip()}

    @staticmethod
    def _needs_quarantine(entry, route=None):
        return (entry is None or entry.get("mail_state") == "damaged"
                or entry.get("consult_state") == "quarantined"
                or bool(entry.get("consult_route") and entry["consult_route"] != route))

    def _quarantine_entry(self, name, index, original, entry, *, advance=True):
        """Retain an unroutable question or damaged record and leave a marker.

        Caller owns the per-name delivery lock. Re-read under mail_mu to keep
        concurrent appends. Publish the archive before the marker and the
        marker before moving the cursor. Pulls advance only on acknowledgement.
        """
        import hashlib
        import tempfile

        def replace(path, text):
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(text)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(tmp, path)
                parent = os.open(os.path.dirname(path), os.O_RDONLY)
                try:
                    os.fsync(parent)
                finally:
                    os.close(parent)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)

        with self.mail_mu:
            lines = self._inbox_lines(name)
            if index >= len(lines) or lines[index] != original:
                return False
            if entry is None or (entry.get("consult_state") != "quarantined" and entry.get("mail_state") != "damaged"):
                archive = os.path.join(self.mail_dir(name), "quarantine")
                os.makedirs(archive, mode=0o700, exist_ok=True)
                digest = hashlib.sha256(original.encode("utf-8")).hexdigest()
                filename = digest + (".txt" if entry is None else ".json")
                replace(os.path.join(archive, filename), original)
                if entry is None:
                    entry = dict(mail_state="damaged", archive=filename, msg_id="damaged-" + digest,
                                 text="[incomplete inbox record quarantined]")
                else:
                    entry = dict(entry, consult_state="quarantined", consult_archive=filename,
                                 text="[consultation quarantined: original route changed]")
                lines[index] = json.dumps(entry) + "\n"
                replace(self.inbox_path(name), "".join(lines))
            if advance and self._read_cursor(name) < index + 1:
                self._write_cursor(name, index + 1)
        self.log("quarantined inbox record for", name, "at line", index + 1)
        return entry

    def _deliver_pending(self, name, sess=None):
        """Drain undelivered inbox lines into the live session, in order, as
        protocol turns (an inbound message wakes an idle session). The cursor
        advances after a successful socket write or a durable quarantine. One
        drain per name at a time (tick, socket arrival, link receive, and
        control send may all race here), and the cursor only moves forward."""
        with self.mail_mu:
            lk = self.deliver_mu.setdefault(name, threading.Lock())
        if not lk.acquire(blocking=False):
            return  # a drain for this name is already in flight
        try:
            with self.mu:
                ent = self.identities.get(name) or {}
                if name in self.spawning:
                    return
                sup = dict(ent.get("supervision") or {}, seat=ent.get("seat"))
            adoption = sup.get("adoption")
            if ent.get("kind") != "local":
                # No longer claimed here: a push that a tick or a send began
                # before the name left (a move's depart, a release) delivers
                # nothing from here, so the record a move carried stays true.
                return
            with self.mail_mu:
                lines = self._inbox_lines(name)
                try:
                    # Never reinterpret a transient read error as permission
                    # to type the mailbox again from the beginning.
                    cur = self._read_cursor(name, strict=ent.get("seat_relay") is True)
                except (OSError, ValueError):
                    self.log("cannot read relay cursor for", name, "- holding mail")
                    return
                notice = self._notice_ahead(name, cur)
            if cur >= len(lines):
                return
            if ent.get("boxed"):
                # A boxed agent's published socket IS its session socket.
                if probe(ent["sock"]) == "live":
                    sess = {"messagingSocketPath": ent["sock"]}
                else:
                    return  # container down: hold mail durably
            if adoption is not None:
                # A reconcile snapshot can predate the launch or a replacement.
                # Never fall back to the keyboard for an unverified client.
                if adoption.get("status") != "verified":
                    return
            elif sess is None:
                sess = self._session_for(name)
            if not sess and adoption is None:
                # The seat relay: a surface that cannot be mailboxed (codex,
                # a REPL) still has a KEYBOARD. If this identity is bound to
                # a live local seat, deliver by typing.
                self._deliver_via_seat(name, ent, lines, cur, notice)
                return
            delivered = 0
            for i in range(cur, len(lines)):
                obj = self._delivery_entry(lines[i])
                if adoption is not None:
                    # Check each write, including later messages of a long drain.
                    pid = adoption["pid"]
                    if (not self._same_spawn_pane(sup)
                            or self._seat_drv().claude_composer(sup["seat"]) != "ready"
                            or not self._runs_in_seat(pid, sup["seat"])
                            or not self._same_spawn_pane(sup)):
                        return
                    sess = self._adopted_session(adoption, self._scan_sidecars().get(name, []))
                    if not sess or not self._same_process(pid, sess):
                        return
                with self.mu:
                    current = self.identities.get(name)
                    if (current is not ent or name in self.spawning or current.get("seat") != sup["seat"]
                            or (current.get("supervision") or {}).get("adoption") != adoption):
                        return
                if self._needs_quarantine(obj, (adoption or {}).get("route_id")):
                    try:
                        if not self._quarantine_entry(name, i, lines[i], obj):
                            return
                    except OSError as exc:
                        self.log("quarantine failed for", name, "(hold):", exc)
                        return
                    continue
                frm = obj.get("from") or self._reply_addr(obj.get("from_name") or "")
                to_sock = sess.get("messagingSocketPath")
                try:
                    cc_peer.deliver(to_sock, obj.get("text") or "", frm,
                                    from_name=obj.get("from_name") or None)
                except OSError as e:
                    # Listener gone mid-drain: hold the rest, stay addressable.
                    self.log("deliver to", name, "failed (hold):", e)
                    self._plant(name)
                    return
                self._count_delivered(name, i + 1, notice)
                delivered += 1
                notice = None
            self.log("drained", delivered, "message(s) to live", name)
        finally:
            lk.release()

    # -- ask / reply (reply-correlated request-response) -------------------------
    #
    # ask blocks until a correlated reply arrives or a timeout elapses. The
    # message carries a return token `<asker>@<device>~<corr>`; the recipient
    # replies with `communicate com8 reply <token> "<answer>"`, which routes the
    # reply home (local resolve, or a kind-"r" envelope over a link) and unblocks
    # the caller. Without a token, a plain message back to the asker resolves the
    # oldest ordinary ask for that asker (best-effort natural fallback).
    # Strict asks and pinned consultations never enter that FIFO.

    def _ask_token(self, asker, corr):
        return "%s@%s~%s" % (asker, self.device, corr)

    @staticmethod
    def _reply_hint(text, token, replier):
        """An ask as its recipient is handed it: the question, then how to
        answer, as a command and as the com8_reply MCP tool with that tool's
        exact argument names (a model with only the command form guessed them).
        The token is written once, after `com8 reply `: a fleet link rewrites
        the token's device there (`_recv_envelope`), and a seat delivery
        looks for `communicate com8 reply` to know that a reply path is given."""
        return ("%s\n\n[reply with: communicate com8 reply %s \"<answer>\" --from %s"
                " | or with the com8_reply tool: token = the token after \"com8 reply\","
                " from = \"%s\", message = your answer]" % (text, token, replier, replier))

    def _register_ask(self, corr, asker, target, deadline, explicit=False):
        slot = {"ev": threading.Event(), "reply": None, "from": None, "deadline": deadline,
                "asker": asker, "target": target, "explicit": explicit}
        with self.pending_mu:
            self.pending[corr] = slot
            if not explicit:
                self.pending_by_asker.setdefault(asker, []).append(corr)
        return slot

    def _drop_ask(self, corr):
        with self.pending_mu:
            slot = self.pending.pop(corr, None)
            if slot:
                lst = self.pending_by_asker.get(slot["asker"])
                if lst and corr in lst:
                    lst.remove(corr)
        return slot

    @staticmethod
    def _finish_ask(slot, text, frm, mode, via, *, correlated=False):
        # Caller holds pending_mu through the check and publication. Neither
        # a concurrent reply nor a timeout can replace the first answer.
        if not slot or slot["ev"].is_set() or time.monotonic() >= slot["deadline"]:
            return False
        slot.update(reply=text, reply_mode=mode, via=via, correlated=correlated)
        slot["from"] = frm
        slot["ev"].set()
        return True

    def _fill_ask(self, corr, text, frm, *, token=None, to=None, via=None, display_from=None):
        if not isinstance(corr, str):
            return False
        with self.pending_mu:
            slot = self.pending.get(corr)
            if not slot:
                return False
            # A fleet rewrites the token's device. Its return address is
            # the arrival link, destination and correlation ID. Compare the
            # declared name before rendering any suffix or placeholder.
            address_ok = (token == self._ask_token(slot["asker"], corr) if via is None
                          else to == slot["asker"] and frm != "unknown")
            matched = (address_ok and "expected_via" in slot and via == slot["expected_via"]
                       and frm == slot["target"] and isinstance(text, str) and bool(text.strip()))
            if slot["explicit"] and not matched:
                return False
            return self._finish_ask(slot, text, display_from or frm or "unknown", "explicit", via,
                                    correlated=matched)

    def _resolve_ask_natural(self, asker, text, frm, via=None):
        """Offer plain mail to the oldest live, unanswered ordinary ask."""
        with self.pending_mu:
            # A waiter may still be cleaning up after a reply or timeout.
            for corr in self.pending_by_asker.get(asker, ()):
                if self._finish_ask(self.pending.get(corr), text, frm, "natural", via):
                    return True
            return False

    def _do_ask(self, to, text, from_name, timeout, consult_route=None, strict=False):
        timeout = _ask_timeout(timeout)
        if timeout is None:
            return {"ok": False, "err": "invalid ask timeout"}
        if not text:
            return {"ok": False, "err": "empty message"}
        asker = from_name or "asker"
        if not self._NAME_RE.match(asker) or asker in self._RESERVED:
            return {"ok": False, "err": "invalid --from identity %r" % asker}
        # The asker must be a real local identity so replies have a home.
        with self.mu:
            have = (asker in self.identities
                    and self.identities[asker].get("kind") == "local")
        if not have:
            r = self._do_claim(asker)
            if not r.get("ok"):
                return {"ok": False, "err": "cannot claim asker %s: %s"
                        % (asker, r.get("err"))}
        corr = uuid.uuid4().hex
        token = self._ask_token(asker, corr)
        wrapped = self._reply_hint(text, token, to.split("@", 1)[0])
        strict = strict or bool(consult_route)
        # Count synchronous delivery against the same budget as waiting.
        t0 = time.monotonic()
        slot = self._register_ask(corr, asker, to.split("@", 1)[0], t0 + timeout, explicit=strict)
        try:
            r = self._do_send(to, wrapped, asker, consult_route=consult_route, ask_slot=slot)
            if not r.get("ok"):
                return {"ok": False, "err": "send failed: %s" % r.get("err"), "corr": corr}
            slot["ev"].wait(max(0, slot["deadline"] - time.monotonic()))
        finally:
            self._drop_ask(corr)
        # The deadline applies even if dropping the slot is delayed. A reply
        # that acquired the lock in time may still have finished during wait.
        if not slot["ev"].is_set():
            return {"ok": False, "err": "timeout", "corr": corr,
                    "waited": round(time.monotonic() - t0, 2)}
        return {"ok": True, "reply": slot["reply"], "from": slot["from"],
                "target": to, "correlated": slot["correlated"],
                "strict": strict, "reply_mode": slot["reply_mode"], "via": slot["via"],
                "corr": corr, "latency": round(time.monotonic() - t0, 2)}

    def _do_reply(self, token, text, from_name):
        # token: <asker>@<device>~<corr> (full) or a bare <corr> for a local ask.
        asker = dev = corr = None
        if not isinstance(token, str) or not token:
            return {"ok": False, "err": "empty reply token"}
        if "~" in token:
            left, corr = token.rsplit("~", 1)
            asker, dev = left.split("@", 1) if "@" in left else (left, None)
            # The asker names a mailbox here (or the "to" of an envelope to
            # its device): it must be an identity name, as _do_ask made it.
            if asker and (not self._NAME_RE.match(asker) or asker in self._RESERVED):
                return {"ok": False, "err": "invalid reply token %s: its asker must be an "
                        "identity name ([a-z0-9][a-z0-9._-]{0,63}, not reserved)"
                        % _quoted(token)}
            if dev is not None and dev != self.device and not self._DEV_RE.match(dev):
                return {"ok": False, "err": "invalid reply token %s: bad device name"
                        % _quoted(token)}
            if dev is not None and not asker:
                return {"ok": False, "err": "invalid reply token %s: no asker" % _quoted(token)}
        else:
            corr = token
        if dev and dev != self.device:
            with self.mu:
                have_link = dev in self.links
            if not have_link:
                return {"ok": False, "err": "reply device not linked: %s" % dev}
            self._queue_out(dev, {"v": 1, "kind": "r", "to": asker, "corr": corr,
                                  "from": from_name or "unknown", "text": text,
                                  "msg_id": uuid.uuid4().hex, "ts": time.time()})
            return {"ok": True, "routed": "link:%s" % dev}
        filled = self._fill_ask(corr, text, from_name, token=token)
        if asker:
            # Stored, and pushed to the asker's session, even when the waiting
            # ask has the reply too: filling the ask does not prove its caller
            # still waits (it may have been killed or cancelled, or the wait
            # may be timing out), and a reply is never dropped. A session that
            # asked may therefore see an answer twice.
            self._store(asker, {"ts": time.time(), "msg_id": uuid.uuid4().hex,
                                "from": "", "from_name": from_name, "text": text,
                                "corr": corr})
        return {"ok": True, "resolved": filled}

    def _do_group(self, names, text, from_name):
        results = {}
        for n in [x for x in names if x]:
            results[n] = self._do_send(n, text, from_name)
        ok = all(r.get("ok") for r in results.values()) if results else False
        return {"ok": ok,
                "results": {n: (r.get("routed") or r.get("err"))
                            for n, r in results.items()}}

    # -- seat plane (interactive surfaces) --------------------------------------

    def _seat_drv(self):
        if self._seat is None:
            self._seat = com8_seat.SeatDriver(log=self.log)
        return self._seat

    def _measure_surface(self, seat):
        """The roster's surface field: a live tmux measurement, or None -- never
        a stored handle echoed back as fact. Guarded so a missing tmux (or any
        other measurement failure) degrades status, never breaks it."""
        if not seat:
            return None
        try:
            return self._seat_drv().measure(seat)
        except Exception as e:
            self.log("surface measure failed:", seat, e)
            return {"driver": "tmux", "handle": seat, "state": "unknown",
                    "measured_at": time.time()}

    def _seat_target_device(self, sub, req):
        """A seat may be addressed <device>:<seat> (or spawned with args.device).
        Returns (device_or_None, rewritten_req) with the device stripped."""
        dev = None
        seat = req.get("seat") or ""
        if ":" in seat:
            d, s = seat.split(":", 1)
            if self._DEV_RE.match(d) and d != self.device:
                dev, req = d, dict(req, seat=s)
        if sub == "spawn" and req.get("device") and req["device"] != self.device:
            dev = req["device"]
            req = {k: v for k, v in req.items() if k != "device"}
        return dev, req

    def _do_seat(self, sub, req):
        # Remote seat ops ride the link synchronously: the ack carries the
        # result. Requires --allow-seats granted on the far side's link to us.
        dev, req = self._seat_target_device(sub, req)
        if dev:
            with self.mu:
                have = dev in self.links
            if not have:
                return {"ok": False, "err": "device not linked: %s" % dev}
            try:
                endpoint = self._link_endpoint(dev)
            except (OSError, ValueError) as e:
                return {"ok": False, "err": "link to %s down: %s" % (dev, e)}
            if not endpoint:
                return {"ok": False, "err": "no transport to %s" % dev}
            to = float(req.get("timeout") or 30) + 15 if sub == "wait" else 20
            env = {"v": 1, "kind": "seat", "sub": sub, "args": req,
                   "msg_id": uuid.uuid4().hex, "ts": time.time()}
            try:
                ack = self._send_envelope_result(endpoint, env, timeout=to)
            except (OSError, ValueError) as e:
                if sub == "send":
                    return com8_seat.submission_unknown()
                return {"ok": False, "err": "seat op to %s failed: %s" % (dev, e)}
            if sub == "send":
                if not isinstance(ack, dict):
                    return com8_seat.submission_unknown()
                if ack.get("ok") is False and "ack" not in ack and "result" not in ack:
                    return com8_seat.submission_result(ack)  # e.g. link refused seat control
                if (ack.get("ok") is not True or ack.get("ack") != env["msg_id"]
                        or any(key in ack for key in ("err", "sent", "confirmed", "submission",
                                                      "enter_acknowledged", "delivery_verified", "screen_changed"))):
                    return com8_seat.submission_unknown()
                return com8_seat.submission_result(ack.get("result"))
            if not ack.get("ok"):
                return {"ok": False, "err": ack.get("err") or "remote refused"}
            res = ack.get("result") or {}
            # Re-qualify a spawned seat id with its device for the caller.
            if sub == "spawn" and res.get("seat"):
                res = dict(res, seat="%s:%s" % (dev, res["seat"]))
            return res
        drv = self._seat_drv()
        try:
            if sub == "ls":
                return drv.ls()
            if sub == "spawn":
                cmd = req.get("cmd")
                if not cmd:
                    return {"ok": False, "err": "seat spawn needs a command"}
                return drv.spawn(cmd, cwd=req.get("cwd"),
                                 window_name=req.get("name"))
            if sub == "send":
                return drv.send(req.get("seat", ""), req.get("text", ""))
            if sub == "read":
                return drv.read(req.get("seat", ""),
                                lines=int(req.get("lines") or 40),
                                raw=bool(req.get("raw")))
            if sub == "state":
                return {"ok": True, "seat": req.get("seat"),
                        "state": drv.state(req.get("seat", ""))}
            if sub == "wait":
                return drv.wait(req.get("seat", ""),
                                timeout=float(req.get("timeout") or 120))
            if sub == "respond":
                return drv.respond(req.get("seat", ""),
                                   decision=req.get("decision") or "allow")
            if sub == "interrupt":
                return drv.interrupt(req.get("seat", ""))
            if sub == "kill":
                return drv.kill(req.get("seat", ""))
            if sub == "bind":
                return self._do_seat_bind(req.get("seat", ""), req.get("name", ""),
                                          relay=bool(req.get("relay")))
            return {"ok": False, "err": "unknown seat op: %s" % sub}
        except com8_seat.SeatError as e:
            return {"ok": False, "err": str(e)}

    @staticmethod
    def _binding_snapshot(ent):
        return copy.deepcopy({k: ent.get(k) for k in (
            "kind", "boxed", "seat", "seat_relay", "relay_pane", "session", "supervision", "workspace")})

    def _do_seat_bind(self, seat, name, relay=False, *, expected=None, supervision=None):
        if not seat or not name:
            return {"ok": False, "err": "seat bind needs <seat> <name>"}
        overlap = {"ok": False, "err": "relay opt-in overlapped a keyboard send. "
                   "Check the task result and unread mail before opting in again."}
        with self.mu:
            ent = self.identities.get(name)
            if not ent or ent.get("kind") != "local":
                return {"ok": False, "err": "claim %s first (local identity)" % name}
            # A slow pane measurement can span a whole attempt, even one
            # which leaves the binding looking exactly as it started.
            epochs = self.__dict__.setdefault("_relay_epochs", {})
            epoch = epochs.get(name, 0)
            if relay and epoch % 2:
                return overlap
            owner, before = expected if expected else (ent, self._binding_snapshot(ent))
        try:
            pane = self._seat_drv().pane_identity(seat)
        except com8_seat.SeatError:
            pane = None
        if (not pane or pane.get("seat") != seat
                or (supervision is not None and not self._matches_pane(supervision, pane))):
            return {"ok": False, "err": "cannot verify the live pane and server; binding unchanged"}
        with self.mu:
            if relay and epochs.get(name, 0) != epoch:
                return overlap
            if (ent is not owner or self.identities.get(name) is not owner
                    or self._binding_snapshot(ent) != before or seat in self.retiring
                    or (expected is None and name in self.spawning)):
                return {"ok": False, "err": "seat or identity changed during binding"}
            if any(n != name and e.get("seat") == seat for n, e in self.identities.items()):
                return {"ok": False, "err": "seat already bound to another identity"}
            ent["seat"] = seat
            if supervision is not None:
                # Publish replacement coordinates and the hold in the same write.
                ent["supervision"] = supervision
            elif ent.get("supervision"):
                # Keep the restart command. Manual binding never transfers
                # ownership of the old launch to the selected pane.
                sup = dict(ent["supervision"])
                sup.pop("pane_pid", None)
                sup.pop("tmux_server", None)
                if "adoption" in sup:
                    sup["adoption"] = {"status": "changed"}
                ent["supervision"] = sup
            # The mail->seat relay is OFF unless the OWNER opts this binding
            # in. Typing mail into a seat presses Enter; on any surface that
            # executes input (a shell), that is command execution — so the
            # gate must be an explicit human decision, never an auto-guess
            # about the surface (a process basename is trivially spoofable).
            # Opting in accepts that mail senders granted this name may drive
            # the seat, exactly like allow_seats.
            ent["seat_relay"] = bool(relay)
            ent["relay_pane"] = pane if relay else None
            # The name's execution is this seat now (spawn binds its new seat
            # here): a session that claimed the name, as a coordinator may
            # before it starts a worker under that name, stops being pushed
            # the worker's mail.
            unbound = ent.pop("session", None)
        self._persist_identities()
        if unbound:
            self.log("session binding ended:", name, "pid", unbound.get("pid"),
                     "- seat", seat, "bound to the name")
        self.log("bound seat", seat, "->", name)
        return {"ok": True, "seat": seat, "name": name}

    # -- spawn / fan / consult (the fabric creates agents) ----------------------
    #
    @staticmethod
    def _matches_pane(sp, current):
        server = sp.get("tmux_server") or {}
        observed = (current or {}).get("tmux_server") or {}
        return bool(current and sp.get("pane_pid") and server.get("pid") and server.get("socket_path")
                    and current.get("pane_pid") == sp["pane_pid"]
                    and observed.get("pid") == server["pid"]
                    and observed.get("socket_path") == server["socket_path"])

    def _same_spawn_pane(self, sp):
        observed = self._seat_drv().pane_identity(sp["seat"])
        return bool(observed and observed.get("seat") == sp["seat"] and self._matches_pane(sp, observed))

    def _verify_claude_seat(self, name, sp, timeout):
        """Observe only. A trust dialog can treat even a single Enter as a decision."""
        drv = self._seat_drv()
        seat, pane = sp["seat"], sp.get("pane_pid")
        server = sp.get("tmux_server") or {}
        if not pane or not server.get("pid") or not server.get("socket_path"):
            return {"status": "unmeasured"}

        deadline = time.monotonic() + timeout
        while True:
            try:
                if not self._same_spawn_pane(sp):
                    return {"status": "pane_changed"}
                composer = drv.claude_composer(seat)
                if composer == "blocked":
                    return {"status": "blocked"}
                if composer == "ready":
                    matches = self._scan_sidecars().get(name, [])
                    if len(matches) > 1:
                        return {"status": "ambiguous"}
                    if matches:
                        rec = matches[0]
                        pid = rec.get("pid")
                        if (type(pid) is not int or pid <= 1 or not rec.get("sessionId")
                                or not self._genuine_session(rec)
                                or not self._runs_in_seat(pid, seat)
                                or not self._same_process(pid, rec)):
                            return {"status": "wrong_session"}
                        if probe(rec["messagingSocketPath"]) == "live":
                            # Probe takes time. Require the same process, conversation,
                            # endpoint, server, pane and composer on the other side of it.
                            if drv.claude_composer(seat) != "ready":
                                return {"status": "changed"}
                            current = self._claude_record(pid)
                            if (not current or not self._same_session(current, rec)
                                    or current.get("name") != name
                                    or current["messagingSocketPath"] != rec["messagingSocketPath"]
                                    or self._scan_sidecars().get(name) != [current]
                                    or not self._runs_in_seat(pid, seat) or not self._same_spawn_pane(sp)):
                                return {"status": "changed"}
                            if time.monotonic() < deadline:
                                return {"status": "verified", "pid": pid, "session_id": rec["sessionId"],
                                        "route_id": self._claude_route_id(rec)}
            except com8_seat.SeatError:
                return {"status": "unmeasured"}
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {"status": "timeout"}
            time.sleep(min(.25, remaining))

    @staticmethod
    def _named_command(cmd, name, name_arg):
        if name_arg in ("--name", "-- --name"):
            return cmd + " " + name_arg + " " + shlex.quote(name)
        return cmd

    def _do_spawn(self, name, cmd, cwd=None, adopt=False, boot_wait=25,
                  cli=None, worktree=False, name_arg=None):
        if not self._NAME_RE.match(name or "") or name in self._RESERVED:
            return {"ok": False, "err": "invalid name %r" % name}
        if not cmd:
            return {"ok": False, "err": "spawn needs a command (--cli or a command)"}
        with self.mu:
            existing = self.identities.get(name) or {}
            if name in self.spawning:
                return {"ok": False, "err": "a launch is already in progress for this name"}
            if (adopt or cli == "codex" or "adoption" in (existing.get("supervision") or {})) and (
                    existing.get("seat") or existing.get("session") or existing.get("boxed")):
                return {"ok": False, "err": "name already bound to an execution; choose another"}
            self.spawning.add(name)
        try:
            if (adopt or cli == "codex") and self._scan_sidecars().get(name):
                return {"ok": False, "err": "a session already advertises this name; choose another"}
            if adopt:
                cmd = self._named_command(cmd, name, name_arg)
            return self._launch_worker(name, cmd, cwd, adopt, boot_wait, cli, worktree)
        finally:
            with self.mu:
                self.spawning.discard(name)

    def _launch_worker(self, name, cmd, cwd, adopt, boot_wait, cli, worktree):
        r = self._do_claim(name, cwd=cwd, worktree=worktree, short_ok=False)
        if not r.get("ok"):
            return {"ok": False, "err": "claim %s: %s" % (name, r.get("err"))}
        # The agent goes where its RECORDED workspace is. With --worktree the
        # claim just made <repo>-worktrees/<name> and recorded it; spawning the
        # seat at the original `cwd` instead would put every fanned agent in the
        # one shared checkout while each held a private branch it never touched.
        work_cwd = (r.get("workspace") or {}).get("path") or cwd
        if adopt:
            # Protect mail across daemon interruption, even if the native
            # client publishes its name before tmux returns the pane ID.
            with self.mu:
                ent = self.identities.get(name)
                if not ent or ent.get("seat") or ent.get("session") or ent.get("boxed"):
                    return {"ok": False, "err": "claim changed during launch"}
                ent["supervision"] = {"adoption": {"status": "spawning"}}
            self._persist_identities()
        with self.mu:
            owner = self.identities.get(name)
            if not owner or (adopt and owner is not ent):
                return {"ok": False, "err": "claim changed before launch"}
            expected = (owner, self._binding_snapshot(owner))
        sp = self._do_seat("spawn", {"cmd": cmd, "cwd": work_cwd, "name": name})
        if not sp.get("ok"):
            return {"ok": False, "err": "seat spawn: %s" % sp.get("err")}
        seat = sp["seat"]
        supervision = {"cmd": cmd, "cli": cli, "cwd": work_cwd,
                       "spawned_at": time.time(), "pane_pid": sp.get("pane_pid"),
                       "tmux_server": sp.get("tmux_server")}
        if adopt:
            supervision["adoption"] = {"status": "spawning"}
        bound = self._do_seat_bind(seat, name, expected=expected, supervision=supervision)
        if not bound.get("ok"):
            return dict(sp, ok=False, err="seat started but could not bind the name", adopted=False)
        adoption = self._verify_claude_seat(name, sp, boot_wait) if adopt else None
        adopted = bool(adoption and adoption["status"] == "verified")
        with self.mu:
            ent = self.identities.get(name)
            if ent is not owner or ent.get("seat") != seat or ent.get("supervision") is not supervision:
                return dict(sp, ok=False, err="seat binding changed during launch", adopted=False)
            if adopt:
                supervision["adoption"] = adoption
        self._persist_identities()
        self.log("spawned", name, "in seat", seat, "adopted" if adopted else "")
        result = {"ok": True, "name": name, "seat": seat, "adopted": adopted,
                  "tmux_server": sp.get("tmux_server")}
        if adoption:
            result["adoption"] = adoption
        return result

    def _recheck_claude(self, name, expected=None):
        """Reobserve a recorded launch. Never allocate a new seat or change a verified route."""
        with self.mu:
            ent = self.identities.get(name) or {}
            sp = dict(ent.get("supervision") or {}, seat=ent.get("seat"))
            original = sp.get("adoption") or {}
            if (ent.get("kind") != "local" or not sp["seat"] or name in self.spawning
                    or (expected is not None and sp != expected)
                    or original.get("status") not in ("verified", "blocked", "timeout", "restarted")):
                return {"ok": False, "err": "no matching Claude launch to recheck"}
        verified = self._verify_claude_seat(name, sp, 3)
        result = {"name": name, "seat": sp["seat"], "tmux_server": sp.get("tmux_server"),
                  "adopted": False, "adoption": verified}
        if verified["status"] != "verified":
            return dict(result, ok=False, err="Claude adoption " + verified["status"])
        with self.mu:
            current = self.identities.get(name) or {}
            sup = current.get("supervision") or {}
            if (current is not ent or dict(sup, seat=current.get("seat")) != sp or name in self.spawning
                    or (original.get("status") == "verified" and original != verified)):
                return dict(result, ok=False, adoption={"status": "changed"}, err="Claude launch changed")
            sup["adoption"] = verified
        if verified != original:
            self._persist_identities()
        return dict(result, ok=True, adopted=True)

    def _do_restart(self, name):
        """Start the replacement first. Never infer ownership from a pane number."""
        with self.mu:
            ent = self.identities.get(name) or {}
            if ent.get("boxed"):
                return {"ok": False, "err": "%s is a boxed identity (no tmux seat) "
                        "-- restart the container that publishes it instead" % name}
            if ent.get("kind") != "local" or not (ent.get("supervision") or {}).get("cmd"):
                return {"ok": False, "err": "%s has no supervision record "
                        "(was it created with com8 spawn?)" % name}
            if name in self.spawning:
                return {"ok": False, "err": "a launch is already in progress for this name"}
            before = self._binding_snapshot(ent)
            self.spawning.add(name)
        try:
            return self._replace_seat(name, ent, before)
        finally:
            with self.mu:
                self.spawning.discard(name)

    def _replace_seat(self, name, owner, before):
        old, sup = before["seat"], before["supervision"]
        previous = dict(sup, seat=old)
        cwd = sup.get("cwd") or (before.get("workspace") or {}).get("path")
        sp = self._do_seat("spawn", {"cmd": sup["cmd"], "cwd": cwd, "name": name})
        if not sp.get("ok"):
            return {"ok": False, "err": "seat spawn: %s" % sp.get("err"),
                    "name": name, "seat": old, "kept_seat": bool(old)}

        fresh = dict(sup, spawned_at=time.time(), pane_pid=sp.get("pane_pid"),
                     tmux_server=sp.get("tmux_server"))
        if "adoption" in sup:
            fresh["adoption"] = {"status": "restarted"}
        bound = self._do_seat_bind(sp["seat"], name, expected=(owner, before), supervision=fresh)
        if not bound.get("ok"):
            return dict(sp, ok=False, previous=old, previous_killed=False,
                        err="replacement %s started but binding failed: %s" %
                            (sp["seat"], bound.get("err", "unknown")))

        killed = False
        if old and old != sp["seat"] and sup.get("pane_pid") and sup.get("tmux_server"):
            try:
                killed = self._retire_previous(name, owner, previous, sp, fresh)
            except (com8_seat.SeatError, OSError) as e:
                self.log("restart: left previous pane alone", old, e)
        self.log("restarted", name, "on seat", sp["seat"])
        return dict(sp, name=name, previous=old, previous_killed=killed, cmd=sup["cmd"])

    def _retire_previous(self, name, owner, previous, sp, fresh):
        old = previous["seat"]
        if not self._same_spawn_pane(previous):
            return False
        surface = self._measure_surface(old) or {}
        if surface.get("handle") != old or surface.get("state") != "idle":
            return False
        # A launch, release or bind may have raced the slow observations.
        # Fence the previous ID only for the guarded tmux command. No tmux
        # calls under mu, and no check-then-kill across server connections.
        with self.mu:
            if (self.identities.get(name) is not owner or owner.get("seat") != sp["seat"]
                    or owner.get("supervision") is not fresh or old in self.retiring
                    or any(e.get("seat") == old for e in self.identities.values())):
                return False
            self.retiring.add(old)
        try:
            return self._seat_drv().retire(previous, sp)
        finally:
            with self.mu:
                self.retiring.discard(old)

    def _do_fan(self, n, cmd, prefix, cwd=None, adopt=False, name_arg=None, cli=None):
        if n < 1 or n > 32:
            return {"ok": False, "err": "fan count must be 1..32"}
        out = []
        for i in range(1, n + 1):
            nm = "%s-%d" % (prefix, i)
            out.append(self._do_spawn(nm, cmd, cwd=cwd, adopt=adopt, name_arg=name_arg, cli=cli))
        names = [r["name"] for r in out if r.get("ok") and (not adopt or r.get("adopted"))]
        return {"ok": bool(names), "spawned": out, "group": names}

    def _do_consult(self, name, cmd, text, timeout, adopt=False, name_arg=None, cli=None, builtin=False):
        # spawn-or-reuse a private consultant, then ask it one question.
        with self.mu:
            exists = (name in self.identities
                      and self.identities[name].get("kind") == "local")
            sup = (self.identities.get(name) or {}).get("supervision") or {}
            if not adopt and (cli == "claude" or "adoption" in sup or sup.get("cli") == "claude"):
                return {"ok": False, "err": "Claude consultant requires verified launch; question not sent"}
            if sup.get("cli") == "codex" and cli != "codex":
                return {"ok": False, "err": "Codex consultant requires matching launch; question not sent"}
        reused = exists
        consult_route = None
        if not exists:
            r = self._do_spawn(name, cmd, adopt=adopt, name_arg=name_arg, cli=cli)
            if not r.get("ok"):
                return r
            if builtin:
                with self.mu:
                    ent = self.identities.get(name) or {}
                    if ent.get("seat") == r.get("seat") and ent.get("supervision"):
                        ent["supervision"]["builtin"] = True
                self._persist_identities()
            if adopt and not r.get("adopted"):
                return dict(r, ok=False, err="Claude adoption unconfirmed; question not sent")
            if adopt:
                with self.mu:
                    ent = self.identities.get(name) or {}
                    if (ent.get("seat") != r["seat"]
                            or (ent.get("supervision") or {}).get("adoption") != r["adoption"]):
                        return {"ok": False, "err": "consultant changed; question not sent"}
                consult_route = r["adoption"]["route_id"]
        elif adopt or cli == "codex":
            with self.mu:
                ent = self.identities.get(name) or {}
                sp = dict(ent.get("supervision") or {}, seat=ent.get("seat"))
            if (not sp.get("seat") or not sp.get("cmd") or sp.get("cli") != cli
                    or (not cmd and not (builtin and sp.get("builtin")))
                    or (cmd and sp.get("cmd") != self._named_command(cmd, name, name_arg))):
                return {"ok": False, "err": "consultant launch does not match; question not sent"}
            if adopt:
                checked = self._recheck_claude(name, expected=sp)
                if not checked["ok"]:
                    return dict(checked, err=checked["err"] + "; question not sent")
                consult_route = checked["adoption"]["route_id"]
            else:
                if not self._same_spawn_pane(sp) or self._scan_sidecars().get(name):
                    return {"ok": False, "err": "cannot verify the original Codex seat; question not sent"}
        if not text:
            return {"ok": True, "name": name, "reused": reused, "spawned": not reused}
        ans = self._do_ask(name, text, "consultant", float(timeout), consult_route=consult_route,
                           strict=cli == "codex")
        ans["name"] = name
        ans["reused"] = reused
        return ans

    # -- inbox / wait / roster (read surface for the MCP faces) -----------------

    def _inbox_entries(self, name, tail=50, after_msg_id=None):
        with self.mail_mu:
            lines = self._inbox_lines(name)
        out = []
        started = after_msg_id is None
        for ln in lines:
            try:
                e = json.loads(ln)
            except Exception:
                continue
            if not started:
                if e.get("msg_id") == after_msg_id:
                    started = True
                continue
            out.append(e)
        return out[-tail:] if (after_msg_id is None) else out

    def _valid_mailbox_name(self, name):
        """Bare names, plus fleet-qualified proxies (sender@fleet) — the daemon
        creates those itself, so it must be askable about them (P19)."""
        base, _, qual = (name or "").partition("@")
        if not self._NAME_RE.match(base):
            return False
        return not qual or bool(self._DEV_RE.match(qual))

    def _do_inbox(self, name, tail=50, after_msg_id=None):
        if not self._valid_mailbox_name(name):
            return {"ok": False, "err": "invalid name"}
        return {"ok": True, "name": name,
                "messages": self._inbox_entries(name, tail, after_msg_id)}

    # One caller at a time pulls for a name; a second is refused. Class-level:
    # a process holds one daemon.
    _pull_mu = threading.Lock()
    _pullers = {}            # name -> the caller that holds it
    _pull_callers = {}       # name -> the pids its holder's command said it runs under
    _pull_lost = {}          # name -> when its holder was last found to be gone (monotonic)
    _pull_cursor = {}        # name -> where a pull last moved the read cursor to
    PULL_BEAT_S = 5.0        # how often a waiting pull checks that its caller is still there
    PULL_TAKEOVER_S = 12.0   # how long a second caller waits for a dead holder to be noticed
    PULL_WRITE_S = 2.0       # how long a caller may take nothing of a write before it counts as gone
    PULL_ANSWER_S = 30.0     # how long the whole of one answer may take to write
    PULL_ACK_S = 10.0        # how long a caller has to acknowledge what it was handed
    PULL_BATCH_LINES = 100   # one answer hands over at most this many messages
    PULL_BATCH_CHARS = 1 << 20   # and about this much of the inbox, but at least one unread message

    def _pull_route_refusal(self, name, owner=None):
        """Check the current binding without a session scan or socket I/O."""
        with self.mu:
            ent = self.identities.get(name)
            if not ent or ent.get("kind", "local") != "local":
                return "%s is not claimed here as a local identity" % name
            if owner is not None and ent is not owner:
                return "%s changed ownership during the pull" % name
            if ent.get("boxed"):
                return "%s is boxed; its mail is pushed to its container" % name
            if ent.get("seat") and ent.get("seat_relay"):
                return "%s has a seat relay; its mail is typed into its seat" % name
            if name in self.spawning or (ent.get("supervision") or {}).get("adoption") is not None:
                return "%s has a managed native route; its mail waits for verification" % name
        return None

    def _pull_refusal(self, name):
        """Only a local identity with no other receiver may pull mail.

        The control socket has no proof of who holds a name. Any process of
        this user may request a pull, read the inbox or release the name.
        """
        refusal = self._pull_route_refusal(name)
        if refusal:
            return refusal
        if self._choose_session(self._scan_sidecars().get(name) or []):
            return "%s has a live session; its mail is pushed there" % name
        bound = self._bound_session(name)
        if bound:
            return ("%s has a live session that claimed it (pid %s); its mail is pushed there"
                    % (name, bound.get("pid")))
        return None

    def _pull_batch(self, name, lines, cur):
        """One answer's worth of `lines` from `cur` on: the messages, and the
        number of the line after the last of them. Never empty when a line is
        unread, however long that line is."""
        messages, size, upto = [], 0, cur
        for line in lines[cur:]:
            if messages and (len(messages) >= self.PULL_BATCH_LINES
                             or size + len(line) > self.PULL_BATCH_CHARS):
                break
            entry = self._delivery_entry(line)
            if self._needs_quarantine(entry):
                # A pull after release/reclaim or a move cannot stand in for
                # the original native recipient. Only its marker can be pulled.
                entry = self._quarantine_entry(name, upto, line, entry, advance=False)
                if not entry:
                    raise OSError("inbox changed during quarantine")
            messages.append(entry)
            size += len(line)
            upto += 1
        return messages, upto

    def _serve_pull(self, conn, req, early=b""):
        """Answer `wait` with `unread` on its own connection.

        A pull is at-least-once. The mail `name` has not been given yet is
        written to the caller as one line, and it counts as delivered only
        once the caller has answered `{"ack": true}` on the same connection.
        Until then the read cursor does not move: mail that was written to a
        caller which then went away, stopped, or could not pass it on is
        handed over again by the next pull. So a message can be handed over
        twice, and is never counted as delivered before its caller has it. An
        acknowledgement says that the caller has the mail, not that anybody
        has read it: what the caller does with it afterwards is its own.

        One answer carries at most PULL_BATCH_LINES messages and about
        PULL_BATCH_CHARS of the inbox, but at least one message while any is
        unread; its `more` counts the unread messages left for the next pull.
        A name claimed with an empty inbox has a record of what it has read
        from its claim. A name with no record of what it has read, and mail
        already in its inbox, is not handed that older mail: its unread mail
        starts at its first pull, and every answer says in `earlier` how many
        older messages there are until a caller has acknowledged one, or that
        mail is handed over instead; `com8 inbox` shows them. Such an answer
        may carry no message.

        While a pull waits, a space is written every few seconds and the
        connection is looked at. A caller has gone, which ends its wait, when
        it has closed the connection or its sending side (it could never
        acknowledge), when it takes nothing of a write for PULL_WRITE_S, or
        when it does not acknowledge within PULL_ACK_S. The per-name lock is
        the one a drain to a live session holds, so a line is never handed
        over by both.

        One caller holds a name at a time. A second caller waits a short while
        in case the holder is gone and takes its place only then; if the
        holder is there, or ends its wait in the ordinary way, the second
        caller was a duplicate and is refused."""
        name = req.get("name", "")
        gone = []   # set once this caller could not be written to, or did not acknowledge

        def write(data):
            view, end = memoryview(data), time.monotonic() + self.PULL_ANSWER_S
            try:
                conn.settimeout(self.PULL_WRITE_S)
                while view:
                    if time.monotonic() > end:
                        raise socket.timeout("the answer took too long to write")
                    view = view[conn.send(view):]
                return True
            except OSError:
                gone.append(True)
                return False

        def answer(obj):
            return write((json.dumps(obj) + "\n").encode("utf-8"))

        def caller():
            """'there'; 'closed' when it can no longer acknowledge; 'spoke'
            when it has said something before it was handed anything."""
            try:
                conn.settimeout(0)
                return "spoke" if conn.recv(1, socket.MSG_PEEK) else "closed"
            except (BlockingIOError, InterruptedError):
                return "there"
            except OSError:
                return "closed"

        def acknowledged():
            if _acknowledged(conn, self.PULL_ACK_S):
                return True
            gone.append(True)
            return False

        if not self._valid_mailbox_name(name):
            return answer({"ok": False, "err": "invalid name"})
        if req.get("unread") is not True:
            return answer({"ok": False, "name": name,
                           "err": "invalid unread: it is true for a pull, and false or absent for a plain wait"})
        try:
            timeout = float(req.get("timeout", 60))
        except (TypeError, ValueError):
            timeout = float("nan")
        if not 0 < timeout <= 86400:
            return answer({"ok": False, "name": name,
                           "err": "invalid timeout: a wait lasts more than 0 and at most 86400 seconds"})
        taken = {"ok": False, "name": name,
                 "err": "%s is already being waited on by another caller" % name}
        spoke = {"ok": False, "name": name,
                 "err": "nothing to acknowledge: a pull is acknowledged after it has handed mail over"}
        closed = {"ok": False, "name": name,
                  "err": "the caller closed its side of the connection: a pull is acknowledged on it, "
                         "so it stays open until then"}
        me = object()
        began = time.monotonic()
        deadline = began + timeout
        behind = False   # another caller held the name when this one looked
        with self.mu:
            owner = self.identities.get(name)

        def leave():
            """Give the name up, and say whether this caller was there to the end."""
            with self._pull_mu:
                if self._pullers.get(name) is me:
                    del self._pullers[name]
                    self._pull_callers.pop(name, None)
                    if gone:
                        # However its wait ended, the holder was not there to
                        # the end: a caller waiting behind it may take over.
                        self._pull_lost[name] = time.monotonic()

        with self.mail_mu:
            lk = self.deliver_mu.setdefault(name, threading.Lock())
        try:
            while True:
                state = "spoke" if early.strip() else caller()
                if state == "spoke":
                    return answer(spoke)
                if state == "closed":
                    # It could never acknowledge. Said in case it still reads;
                    # either way it is gone.
                    answer(closed)
                    gone.append(True)
                    return False
                # A caller that arrives while the holder is being handed mail
                # waits on the name's lock. It has to know before that wait
                # that it came second, or it would take the name as soon as
                # the holder had acknowledged and gone.
                with self._pull_mu:
                    first = self._pullers.get(name)
                    behind = behind or (first is not None and first is not me)
                with lk:
                    refusal = self._pull_refusal(name)
                    if refusal:
                        return answer({"ok": False, "err": refusal, "name": name})
                    # The wait for the lock can be long, behind a holder that
                    # is being handed mail: look at the caller again before it
                    # may take the name. One that has spoken has acknowledged
                    # mail it was never handed, and one that has closed its
                    # side could never acknowledge.
                    state = caller()
                    if state == "spoke":
                        return answer(spoke)
                    if state == "closed":
                        answer(closed)
                        gone.append(True)
                        return False
                    with self._pull_mu:
                        holder = self._pullers.get(name)
                        if holder is None:
                            if behind and self._pull_lost.get(name, -1.0) < began:
                                # The holder ended its wait in the ordinary way.
                                return answer(taken)
                            self._pullers[name] = holder = me
                            # What the pull's command says it runs under (its
                            # parent pids): a session's claim of a name its own
                            # pull holds is not another agent's (see
                            # _bind_conflict). Said, not proved, as anything
                            # on this socket.
                            callers = req.get("callers")
                            host = req.get("host")
                            self._pull_callers[name] = {
                                "chain": [(c[0], str(c[1])) for c in callers
                                          if isinstance(c, list) and len(c) == 2
                                          and isinstance(c[0], int) and not isinstance(c[0], bool)][:64]
                                if isinstance(callers, list) else [],
                                "host": host if isinstance(host, int) and not isinstance(host, bool) else None}
                            # Whoever was lost has now been replaced: a later
                            # caller must not take the name on that account.
                            self._pull_lost.pop(name, None)
                    mine = holder is me
                    if mine:
                        with self.mail_mu:
                            lines = self._inbox_lines(name)
                        # A launch can publish a route and append a pinned
                        # question while the sidecar scan is in flight. Check
                        # after freezing the batch and before changing any
                        # cursor or quarantining any question. Later appends
                        # are outside this snapshot and stay unread.
                        refusal = self._pull_route_refusal(name, owner)
                        if refusal:
                            return answer({"ok": False, "err": refusal, "name": name})
                        with self.mail_mu:
                            if not os.path.isfile(self.cursor_path(name)):
                                # No record of what this name has read: its
                                # unread mail starts here, whatever becomes of
                                # this caller. Mail already in the inbox is not
                                # handed over; how much there is is kept until
                                # a caller has acknowledged being told.
                                os.makedirs(self.mail_dir(name), exist_ok=True)
                                start = self._read_earlier(name)
                                if start is None:
                                    start = len(lines)
                                    if lines:
                                        _atomic_write(self.earlier_path(name), str(start))
                                # A count without a cursor is a first look
                                # that was cut short between the two: unread
                                # mail starts where that look saw the inbox
                                # end, not where it ends now.
                                self._write_cursor(name, min(start, len(lines)))
                            cur = self._read_cursor(name)
                            earlier = self._read_earlier(name)
                            if earlier and earlier > cur:
                                # Mail the count stood for is still unread: a
                                # push was part way through it. It is handed
                                # over, not announced as set aside.
                                earlier = None
                                try:
                                    os.unlink(self.earlier_path(name))
                                except OSError:
                                    pass
                        batch = None
                        if cur < len(lines) or earlier:
                            try:
                                messages, upto = self._pull_batch(name, lines, cur)
                            except OSError as exc:
                                self.log("quarantine failed for", name, "(hold):", exc)
                                return answer({"ok": False, "name": name, "err": "cannot quarantine inbox record"})
                            batch = {"ok": True, "name": name, "messages": messages,
                                     "more": len(lines) - upto}
                            if earlier:
                                batch["earlier"] = earlier
                                batch["note"] = ("%d earlier message(s) for %s were not handed over, because "
                                                 "they were there before its first pull; `com8 inbox %s` shows "
                                                 "them. Mail that arrived after that is handed over."
                                                 % (earlier, name, name))
                        if batch is not None:
                            # The name's lock is kept until the acknowledgement:
                            # neither a push nor a move may change what these
                            # line numbers mean in between. That is at most
                            # PULL_ANSWER_S, PULL_WRITE_S for the write under
                            # way as that time ends, and PULL_ACK_S: about 42
                            # seconds, and a moment as a rule.
                            handed = answer(batch) and acknowledged()
                            if handed:
                                with self.mail_mu:
                                    if upto > self._read_cursor(name):
                                        self._write_cursor(name, upto)
                                        self._pull_cursor[name] = upto
                                    if earlier:
                                        try:
                                            os.unlink(self.earlier_path(name))
                                        except OSError:
                                            pass
                            # Not acknowledged: nothing is counted as delivered.
                            # The name is given up before its lock is: a caller
                            # that waited on the lock must find the name free,
                            # not held by a caller that has just failed.
                            leave()
                            return handed
                    else:
                        behind = True
                now = time.monotonic()
                if not mine and now - began > self.PULL_TAKEOVER_S:
                    return answer(taken)
                remaining = deadline - now
                if remaining <= 0:
                    # `more` as in every answer that hands mail over: it tells
                    # the command that a pull was served. A daemon from before
                    # the pull answers a plain wait, which carries none.
                    return answer({"ok": False, "err": "timeout", "name": name, "more": 0} if mine else taken)
                if not write(b" "):
                    return False
                with self.mail_cv:
                    self.mail_cv.wait(min(remaining, self.PULL_BEAT_S))
        finally:
            leave()
            # A caller waiting behind this one learns at once whether it may take over.
            with self.mail_cv:
                self.mail_cv.notify_all()

    def _do_wait(self, name, timeout, after_msg_id=None):
        """Block until a message beyond after_msg_id (or beyond the current tail)
        lands for `name`. This is the inbound wake for MCP runtimes with no
        socket push; Claude sessions get native socket delivery instead.
        A wait with `unread` is served by `_serve_pull`."""
        if not self._valid_mailbox_name(name):
            return {"ok": False, "err": "invalid name"}
        # Anchor at the current tail when no cursor was given.
        if after_msg_id is None:
            cur = self._inbox_entries(name, tail=1)
            after_msg_id = cur[-1]["msg_id"] if cur else None
        deadline = time.time() + timeout
        while True:
            new = [m for m in self._inbox_entries(name, tail=1000, after_msg_id=after_msg_id)
                   if not m.get("consult_route")]
            if new:
                return {"ok": True, "name": name, "messages": new}
            remaining = deadline - time.time()
            if remaining <= 0:
                return {"ok": False, "err": "timeout", "name": name}
            with self.mail_cv:
                self.mail_cv.wait(min(remaining, 5.0))

    def _do_agents(self):
        st = self.build_status()
        # build_status()'s derived roster view doesn't carry "card" (it wasn't
        # a routing/liveness fact); pull it straight from self.identities in
        # one short-held snapshot rather than growing that view. "surface" is
        # DIFFERENT: build_status() (called just above, into `st`) already
        # measures it once per identity, so read it straight off `e` -- do not
        # re-measure. That also keeps "seat" and its "surface" reporting the
        # same moment (both come from `e`), with no second tmux round-trip.
        with self.mu:
            cards = {n: e.get("card") for n, e in self.identities.items()}
        agents = []
        for n, e in sorted((st.get("identities") or {}).items()):
            route = e.get("route") or {}
            agents.append({
                "name": n, "kind": e.get("kind", "local"),
                "home": e.get("home"),
                "state": route.get("state"), "provenance": route.get("provenance"),
                "undelivered": (e.get("inbox") or {}).get("undelivered", 0),
                "seat": e.get("seat"),
                **({"seat_relay": e["seat_relay"]} if "seat_relay" in e else {}),
                "surface": e.get("surface"),
                "card": cards.get(n),
            })
        return {"ok": True, "device": st["self"]["device"],
                "user": (st["self"].get("user") or {}).get("handle"),
                "agents": agents}

    # -- move: relocate an agent-being to another device -------------------------
    #
    # The agent = three JSON artifacts: the transcript (its mind, moved by the
    # CLI via rsync), the mailbox (inbox.jsonl + cursor), and the identity claim.
    # The move order keeps the ADDRESS alive across the transfer: depart flips
    # the name to a proxy pointing at the target in the same breath it releases
    # the claim, so mail never lands in a dead inbox. (Old beam moved only the
    # transcript and let the address die at the origin.)

    def _do_premove(self, name):
        with self.mu:
            ent = self.identities.get(name)
        if not ent or ent.get("kind") != "local":
            return {"ok": False, "err": "%s is not a local identity here" % name}
        sess = self._session_for(name)
        live = bool(sess and probe(sess["messagingSocketPath"]) == "live")
        with self.mail_mu:
            lines = len(self._inbox_lines(name))
            # None: nothing here records what this name has read (it was sent
            # mail before such a record was kept, or moved here without one,
            # and was never pushed to or pulled for since). 0 is a record of
            # nothing read.
            cur = self._read_cursor(name) if os.path.isfile(self.cursor_path(name)) else None
        return {"ok": True, "name": name, "live": live,
                "session": ({"pid": sess.get("pid"), "kind": sess.get("kind")}
                            if sess else None),
                "mailbox": self.inbox_path(name),
                "cursor_path": self.cursor_path(name),
                "lines": lines, "cursor": cur, "seat": ent.get("seat"),
                "workspace": ent.get("workspace")}

    # How long a depart waits for the name's deliver lock: longer than a pull
    # holds it (about 42 seconds), and short enough to answer within the 60
    # seconds a move waits for depart.
    DEPART_WAIT_S = 45.0

    def _do_depart(self, name, device):
        """Atomically release the local claim and rebind the name as a proxy
        homed at `device` — the address survives the move. Requires the link.

        The name's deliver lock is had before anything changes and kept until
        the name has left: a push or a pull that is handing the name mail has
        finished by then, and none starts here after it, so the record
        reported is the one the name leaves with. A depart that cannot have
        the lock within DEPART_WAIT_S, as when a long push holds it, changes
        nothing and says so."""
        with self.mu:
            linked = device in self.links
        if not linked:
            return {"ok": False, "err": "device not linked: %s" % device}
        with self.mail_mu:
            lk = self.deliver_mu.setdefault(name, threading.Lock())
        if not lk.acquire(timeout=self.DEPART_WAIT_S):
            return {"ok": False, "err": ("%s was still being handed mail here after %gs, so it has not left "
                                         "this device; try again" % (name, self.DEPART_WAIT_S))}
        try:
            with self.claim_mu:
                with self.mu:
                    ent = self.identities.get(name)
                if not ent or ent.get("kind") != "local":
                    return {"ok": False, "err": "%s is not a local identity" % name}
                r = self._do_release(name)
                if not r.get("ok"):
                    return {"ok": False, "err": "release: %s" % r.get("err")}
                p = self._ensure_proxy(name, device)
                if p is None:
                    return {"ok": False, "err": "proxy rebind failed for %s" % name}
            # What the name has read as it stops being local here, for the
            # move to carry.
            with self.mail_mu:
                cursor = self._read_cursor(name) if os.path.isfile(self.cursor_path(name)) else None
        finally:
            lk.release()
        self.log("departed:", name, "-> proxy home", device)
        return {"ok": True, "name": name, "proxied_to": device, "cursor": cursor}

    def _do_arrive(self, name, staged, cursor):
        """Claim `name` here (idempotent vs the auto-claim race) and merge a
        staged origin inbox. The cursor is a delivered-PREFIX count, and mail
        may already be waiting here (a straggler auto-claimed mid-move), so the
        merge RECOMPOSES the file: target-delivered, then origin-delivered
        (cursor covers both — a resumed session never re-receives acted-on
        mail), then every undelivered line after the cursor so store->wake
        delivers it. Dedup by msg_id; atomic rewrite.

        A cursor of None says that the origin kept no record of what the name
        had read. If it brings mail and nothing was delivered to it here, it
        arrives as a name without a record: the mail it brings goes first and
        no cursor is kept. A session is then pushed all of it, as before. A
        pull takes it as the older mail of a first pull and announces it; the
        count written here is what `_serve_pull` finishes a first look from.
        Otherwise the record here stands: mail waiting here is not older mail,
        and what the name brings arrives unread.

        A name that had left this device, and so is a proxy here, and comes
        back with a record no longer has the count of older mail it left here:
        with a record that mail counts as delivered, as it did where the name
        went. A move that failed after the name left keeps the count, so the
        name claimed here again is still told of that mail."""
        with self.mu:
            ent = self.identities.get(name) or {}
        have = ent.get("kind") == "local"
        left = ent.get("kind") == "proxy"
        if not have:
            r = self._do_claim(name)
            if not r.get("ok"):
                return {"ok": False, "err": "claim: %s" % r.get("err")}
        entries = []
        try:
            with open(staged, encoding="utf-8") as f:
                for ln in f:
                    ln = ln.strip()
                    if not ln:
                        continue
                    try:
                        entries.append(json.loads(ln))
                    except Exception:
                        continue
        except OSError as e:
            return {"ok": False, "err": "staged inbox unreadable: %s" % e}
        unrecorded = cursor is None
        cursor = max(0, min(int(cursor or 0), len(entries)))
        # Hold the per-name deliver lock across the recompose: _deliver_pending
        # releases mail_mu mid-delivery (holding only this lock), then advances
        # the cursor by index — a concurrent recompose that reorders the file
        # under it would scramble those indices (redelivery). lk -> mail_mu is
        # the same order _deliver_pending uses, so no deadlock.
        with self.mail_mu:
            lk = self.deliver_mu.setdefault(name, threading.Lock())
        lk.acquire()
        try:
            with self.mail_mu:
                seen = self.seen.setdefault(name, set())
                # Seed from the full file (the in-memory ring only holds a tail).
                existing = []
                existing_ids = set()
                for ln in self._inbox_lines(name):
                    ln = ln.strip()
                    if not ln:
                        continue
                    try:
                        e = json.loads(ln)
                    except Exception:
                        continue
                    existing.append(e)
                    if e.get("msg_id"):
                        existing_ids.add(e["msg_id"])
                fresh_del = [e for e in entries[:cursor]
                             if e.get("msg_id") and e["msg_id"] not in existing_ids]
                fresh_und = [e for e in entries[cursor:]
                             if e.get("msg_id") and e["msg_id"] not in existing_ids]
                if os.path.isfile(self.cursor_path(name)):
                    tcur = self._read_cursor(name)
                else:
                    # No cursor yet; a count of older mail here is the record a
                    # first look would make from it. Merged after that mail, what
                    # arrives keeps the count true.
                    tcur = self._read_earlier(name) or 0
                tcur = max(0, min(tcur, len(existing)))
                # No record there, nothing delivered here, and mail brought: no
                # record. (Without a record the brought mail is all in
                # fresh_und at this point.)
                first = unrecorded and tcur == 0 and bool(fresh_und)
                if first:
                    fresh_del, fresh_und = fresh_del + fresh_und, []
                merged = (existing[:tcur] + fresh_del
                          + existing[tcur:] + fresh_und)
                os.makedirs(self.mail_dir(name), exist_ok=True)
                _atomic_write(self.inbox_path(name),
                              "".join(json.dumps(e) + "\n" for e in merged))
                if first:
                    if fresh_del:
                        _atomic_write(self.earlier_path(name), str(len(fresh_del)))
                    try:
                        os.unlink(self.cursor_path(name))
                    except OSError:
                        pass
                else:
                    self._write_cursor(name, tcur + len(fresh_del))
                if left and not unrecorded:
                    try:
                        os.unlink(self.earlier_path(name))
                    except OSError:
                        pass
                for e in fresh_del + fresh_und:
                    seen.add(e["msg_id"])
        finally:
            lk.release()
        if fresh_und or len(existing) > tcur or (first and fresh_del):
            threading.Thread(target=self._safe_deliver, args=(name,),
                             daemon=True).start()
        self.log("arrived:", name, "merged", len(fresh_del), "delivered +",
                 len(fresh_und), "undelivered")
        return {"ok": True, "name": name, "merged_delivered": len(fresh_del),
                "merged_undelivered": len(fresh_und)}

    def _do_notify(self, reason, from_name):
        if not reason:
            return {"ok": False, "err": "empty reason"}
        rec = {"ts": time.time(), "from": from_name or "", "reason": reason,
               "device": self.device}
        d = self.path("notify")
        os.makedirs(d, exist_ok=True)
        fn = "%016d-%s.json" % (int(rec["ts"] * 1000), uuid.uuid4().hex[:6])
        _atomic_write(os.path.join(d, fn), json.dumps(rec))
        cmd = os.environ.get("COM8_NOTIFY_CMD")
        if cmd:
            try:
                subprocess.run(cmd, shell=True, input=(reason + "\n").encode(),
                               timeout=10)
            except Exception as e:
                self.log("notify hook failed:", e)
        self.log("notify:", reason)
        return {"ok": True}

    def _do_send(self, to, text, from_name, msg_id=None, consult_route=None, ask_slot=None):
        # A `from` is a RETURN ADDRESS: the recipient is shown a name and
        # will reply to that NAME. send used to validate `to` and ignore
        # `from` entirely, so it would happily accept an address send itself
        # would refuse as a destination — the message arrived with an
        # attribution nobody could answer, and every layer reported success
        # (reported live by fable-phone: tongs was told to reply to
        # 'fable-phone' and got "unknown identity"). _reply_addr's drop.sock
        # fallback does not cover this: it protects a peer replying to the
        # SOCKET, while an agent replies to the name it was shown.
        #
        # A malformed or reserved name can NEVER be replied to, so it is
        # refused. A well-formed but unclaimed one still sends — anonymous
        # fire-and-forget is legitimate — but the result says so, because
        # the alternative is a promise the fabric cannot keep. It is
        # deliberately NOT auto-claimed the way _do_ask does it: ask blocks
        # for a reply, so its asker is definitionally present, while send
        # would mint a permanent identity for every typo and one-shot
        # script (the registry already carries `asker`, a ghost with a live
        # socket that nothing drains).
        unclaimed = False
        if from_name:
            if (not self._NAME_RE.match(from_name)
                    or from_name in self._RESERVED):
                return {"ok": False,
                        "err": "invalid --from identity %r (want "
                               "[a-z0-9][a-z0-9._-]{0,63}, not reserved)"
                               % from_name}
            with self.mu:
                ent = self.identities.get(from_name)
            unclaimed = not (ent and ent.get("kind") == "local")
        if not text:
            return {"ok": False, "err": "empty message"}
        # A caller-supplied msg_id makes the send idempotent end-to-end (the
        # boxed outbox re-offers frames after a lost ack): store/envelope dedup
        # by this id instead of minting a fresh one that dedup can never catch.
        mid = msg_id or uuid.uuid4().hex
        name, dev = (to.split("@", 1) if "@" in to else (to, None))
        # Validate LOCALLY: a bad name queued toward a device would come back
        # as a deterministic negative ack from the far side.
        if not self._NAME_RE.match(name or ""):
            return {"ok": False,
                    "err": "invalid name %r (want [a-z0-9][a-z0-9._-]{0,63})" % name}
        strict = ask_slot is not None and ask_slot["explicit"]
        if dev is not None and not self._DEV_RE.match(dev) and not (strict and dev == self.device):
            return {"ok": False, "err": "invalid device %r" % dev}
        explicit_local = dev is not None and dev == self.device
        if explicit_local:
            dev = None
        with self.mu:
            ent = self.identities.get(name)
            kind = ent.get("kind") if ent else None
            home = ent.get("home") if ent else None
        if consult_route:
            adoption = self._adoption_for(name) or {}
            if (kind != "local" or dev or adoption.get("route_id") != consult_route
                    or not self._adopted_session(adoption, self._scan_sidecars().get(name, []))):
                return {"ok": False, "err": "consultant changed; question not sent"}
        if dev is None and kind == "proxy":
            if explicit_local and strict:
                return {"ok": False, "err": "explicit local target is a remote proxy"}
            dev = home  # a known remote peer is addressable by bare name
        if dev:
            with self.mu:
                link_ent = self.links.get(dev)
            if link_ent is None:
                return {"ok": False, "err": "device not linked: %s" % dev}
        if strict:
            # Older peers use "unknown" for an omitted --from. No remote
            # reply can distinguish that placeholder from a declared name.
            if dev and name == "unknown":
                return {"ok": False, "err": "strict remote asks cannot target unknown"}
            # Local replies compare the exact device token. A fleet rewrites
            # it to a petname. Only a direct link needs a lowercase address.
            direct_link = dev and link_ent.get("kind") != "fleet"
            address = self.device if direct_link else self.device.lower()
            if not self.device.isascii() or not self._DEV_RE.match(address):
                return {"ok": False, "err": "local device name cannot form a strict reply address"}
        # Bind the actual dispatch path before either queue can expose the
        # token. Ordinary asks retain the historical proxy fallback, but a
        # remote answer cannot verify a request addressed to this device.
        if ask_slot is not None and not (explicit_local and dev):
            with self.pending_mu:
                ask_slot["expected_via"] = dev
        if dev:
            if (link_ent.get("kind") == "fleet"
                    and self._NAME_RE.match(from_name or "")
                    and not self._human_granted(dev, from_name)):
                # Sending to a fleet opens YOUR return path: a TTL'd auto-grant
                # for the sender identity to THAT fleet only, refreshed on each
                # send, so their reply can land. Mail has a return address;
                # deny-by-default stays for everything else — and the path
                # closes by itself when the conversation stops.
                self._auto_grant(dev, from_name)
            env = {"v": 1, "kind": "m", "to": name, "from": from_name,
                   "msg_id": mid, "text": text, "ts": time.time()}
            if ask_slot is not None:
                env["is_question"] = True
            self._queue_out(dev, env)
            return {"ok": True, "routed": "link:%s" % dev,
                    "from_unclaimed": unclaimed}
        if kind == "local":
            entry = {"ts": time.time(), "msg_id": mid, "from": "",
                     "from_name": from_name, "text": text}
            if consult_route:
                entry["consult_route"] = consult_route
        # (see the return-address note at the top of _do_send)
            dup = not self._store(name, entry)   # False => msg_id already seen
            if dup:
                return {"ok": True, "routed": "dup",
                        "from_unclaimed": unclaimed}
            # A local question is never an answer to the recipient's own ask.
            if ask_slot is None and not consult_route:
                self._resolve_ask_natural(name, text, from_name)
            try:
                self._deliver_pending(name)
            except Exception as e:
                self.log("wake failed:", name, e)
            with self.mail_mu:
                cur = self._read_cursor(name)
                # "live" is mail pushed to a session. Mail a waiting pull has
                # taken by now is reported as mail nobody has pulled yet is:
                # "inbox", whichever of the two came first.
                lines = self._inbox_lines(name)
                if consult_route:
                    for line in reversed(lines):
                        try:
                            stored = json.loads(line)
                        except (TypeError, ValueError):
                            continue
                        if isinstance(stored, dict) and stored.get("msg_id") == mid:
                            if stored.get("consult_state") == "quarantined":
                                return {"ok": False, "err": "consultation quarantined after route change"}
                            break
                routed = ("live" if cur >= len(lines)
                          and self._pull_cursor.get(name) != cur else "inbox")
            return {"ok": True, "routed": routed,
                    "from_unclaimed": unclaimed}
        return {"ok": False,
                "err": "unknown identity: %s (claim it here, or address <name>@<device>)" % name}

    def _blank_axes(self, boxed=False):
        """The four axes, empty. Every identity carries them from birth so a
        later writer never has to remember to create them (the registry law:
        a field that needs a separate remembered write dies)."""
        return {
            "workspace": None,                       # {path, ref, branch, worktree}
            "place": {"kind": "boxed" if boxed else "local", "device": None},
            "surface": None,                         # {driver, handle, state, measured_at}
            "card": None,                            # {what, ask_me_for, derived, updated}
            "aliases": [],                           # durable role names for this identity
        }

    _CARD_DOC_NAMES = ("AGENTS.md", "CLAUDE.md", "README.md")

    def _derive_card(self, name, cwd):
        """A first-guess card, from what the fabric already knows. Derivation is
        the point: a field that needs a separate remembered write dies (every
        hand-curated registry in both repos did). A human or the agent itself
        can overwrite it later via `describe`."""
        what = None
        if cwd:
            for fn in self._CARD_DOC_NAMES:
                p = os.path.join(cwd, fn)
                if not os.path.isfile(p):
                    continue
                try:
                    with open(p, encoding="utf-8", errors="replace") as f:
                        head, body = None, []
                        for line in f:
                            line = line.strip()
                            if not line:
                                continue
                            if line.startswith("#") and head is None:
                                head = line.lstrip("#").strip()
                                continue
                            if head is not None and not line.startswith("#"):
                                body.append(line)
                                break
                    if head:
                        what = ("%s — %s" % (head, body[0])) if body else head
                        break
                except OSError:
                    continue
            if not what:
                what = "works in %s" % os.path.basename(cwd.rstrip("/"))
        return {"what": what or "no description yet — set one with `com8 describe`",
                "ask_me_for": "", "derived": True, "updated": time.time()}

    def _do_describe(self, name, what=None, ask_me_for=None):
        """Author a card. This is the write an AGENT makes about itself."""
        # Check and write under ONE hold of the lock, and write through the
        # entry we validated rather than looking the name up again: taking the
        # lock twice let a release land in between, and the second lookup then
        # raised KeyError — surfacing to the agent as {"ok": false, "err":
        # "'name'"}, which says nothing about what went wrong.
        with self.mu:
            ent = self.identities.get(name)
            if not ent or ent.get("kind") != "local":
                return {"ok": False, "err": "not a local identity: %s" % name}
            card = dict(ent.get("card") or {})
            if what is not None:
                card["what"] = what
            if ask_me_for is not None:
                card["ask_me_for"] = ask_me_for
            card["derived"] = False
            card["updated"] = time.time()
            ent["card"] = card
        self._persist_identities()
        self.log("card authored for", name)
        return {"ok": True, "name": name, "card": card}

    def _do_claim(self, name, boxed=False, cwd=None, worktree=False, short_ok=True):
        """short_ok: a name that does not fit this socket folder gets a short
        socket (identity_sock). Only a person's own claim (the claim op, spawn)
        passes False: they can choose a shorter name, and are told so."""
        if not self._NAME_RE.match(name or ""):
            return {"ok": False, "err": "invalid name (want [a-z0-9][a-z0-9._-]{0,63})"}
        if name in self._RESERVED:
            return {"ok": False, "err": "'%s' is reserved" % name}
        if not short_ok and len(name.encode()) > self.name_room():
            with self.mu:
                held = name in self.identities
            if not held:
                return {"ok": False, "err": (
                    "name %r is %d bytes, too long for this socket folder: names up to %d bytes "
                    "fit in %s (this platform caps a socket path at %d bytes). Choose a shorter "
                    "name, or set COM8_SOCK_DIR to a shorter folder of your own (for example "
                    "~/.c8) and restart the daemon."
                    % (name, len(name.encode()), max(self.name_room(), 0), self.sockdir,
                       self._SUN_PATH_MAX))}
        # Compute the workspace record BEFORE the claim lock: describe() and
        # especially make_worktree() shell out to git, and make_worktree's own
        # timeout is 60s — holding claim_mu (instance-wide) across that would
        # stall every OTHER claim on this daemon, including the auto-claims on
        # inbound mail (:1929) and _do_ask (:701). Best-effort in the fullest
        # sense: ANY failure here (bad path, permission error, malformed cwd)
        # must never fail the claim itself, only leave the axis unset.
        #
        # A cheap pre-check skips that work entirely when `name` is already a
        # LOCAL identity WITH a workspace: without it, an ordinary client retry
        # of a claim (or any repeat --worktree claim against a different --cwd)
        # would run `git worktree add` before ever reaching the no-op below,
        # littering the target repo with an orphaned branch + checkout nothing
        # references. A PROXY does not count as "already claimed" here —
        # _do_claim releases and re-claims it below, a genuine new local
        # claim that must still get its workspace recorded. This check is
        # intentionally racy (outside claim_mu): a benign concurrent double
        # claim can still do the work twice, which is acceptable; the
        # authoritative decision stays the check inside claim_mu below,
        # unchanged.
        #
        # An already-claimed name with NO workspace yet is the exception, and
        # the reason this is not just `not already`: _do_claim is auto-invoked
        # WITHOUT a cwd from _do_ask and from inbound mail, so any identity that
        # received mail before its agent claimed itself was frozen at
        # workspace:null forever — which also silently disarmed the move gate
        # (it skips whenever ws_path is falsy). The first --cwd to arrive is
        # allowed to fill that hole; a second one never re-points a live agent's
        # world.
        with self.mu:
            ent0 = self.identities.get(name)
            already = bool(ent0 and ent0.get("kind") == "local")
            has_ws = bool(already and ent0.get("workspace"))
        ws = None
        if cwd and (not already or not has_ws):
            try:
                ws = (com8_workspace.make_worktree(cwd, name) if worktree
                      else com8_workspace.describe(cwd))
            except Exception as e:
                self.log("workspace not recorded for", name, ":", e)
        # Same discipline as the workspace computation above: _derive_card
        # reads up to three files off disk, so that I/O happens out here,
        # never inside claim_mu — holding the global claim lock across file
        # reads would serialize every other identity's claim. Gated by
        # `already` only (not by `cwd`): a claim with no workspace still gets
        # a card, via _derive_card's own no-cwd fallback. Any failure here
        # (including one _derive_card itself doesn't already swallow) must
        # never fail the claim, only leave the card unset.
        card = None
        if not already:
            try:
                card = self._derive_card(name, cwd)
            except Exception as e:
                self.log("card not derived for", name, ":", e)
        with self.claim_mu:  # check+bind+insert must be one atomic step
            with self.mu:
                ent = self.identities.get(name)
            if ent is not None and ent.get("kind") == "proxy":
                # A local claim outranks a remote proxy for the same name.
                self._do_release(name)
            elif ent is not None:
                # Already claimed: still a no-op for the claim itself, but a
                # cwd that finally arrives for a workspace-less identity is
                # recorded rather than dropped on the floor — and the result
                # says which of the two happened, so the CLI can stop printing
                # a bare "claimed" over a call that changed nothing.
                recorded = False
                if ws is not None and not ent.get("workspace"):
                    with self.mu:
                        cur = self.identities.get(name)
                        if cur is not None and not cur.get("workspace"):
                            cur["workspace"] = ws
                            recorded = True
                    if recorded:
                        self._persist_identities()
                        self.log("workspace recorded for already-claimed",
                                 name, "->", ws.get("path"))
                return {"ok": True, "already": True,
                        "workspace_recorded": recorded,
                        "workspace": self._workspace_of(name)}
            sock = self.identity_sock(name, short_ok=short_ok)
            if boxed:
                # A BOXED identity: the socket is published INTO the sockdir by
                # the container (vsock forwarder, guest-listener/host-connector
                # — the only direction that works; measured). Com8 never binds
                # it; it records the path as authoritative, probes it for
                # liveness, and drains the box's outbox socket. To every local
                # session the boxed agent looks like any other peer.
                ent = {"sock": sock, "claimed_at": time.time(), "_srv": None,
                       "kind": "local", "boxed": True}
                ent.update(self._blank_axes(boxed=True))
                with self.mu:
                    self.identities[name] = ent
                os.makedirs(self.mail_dir(name), exist_ok=True)
                os.makedirs(self.box_dir(name), exist_ok=True)
                self._seed_seen(name)
                self._plant(name)
                threading.Thread(target=self._box_drain_loop, args=(name,),
                                 daemon=True).start()
                if ws is not None:
                    with self.mu:
                        self.identities[name]["workspace"] = ws
                if card is not None:
                    with self.mu:
                        if not self.identities[name].get("card"):
                            self.identities[name]["card"] = card
                self._persist_identities()
                self.log("claimed BOXED identity:", name, "-> published", sock)
                return {"ok": True, "boxed": True,
                        "workspace": self._workspace_of(name),
                        "publish_in": sock,
                        "publish_out": self.box_dir(name, "outbox.sock")}
            try:
                srv = self.bind_unix(sock)
            except OSError as e:
                return {"ok": False, "err": str(e)}
            os.makedirs(self.mail_dir(name), exist_ok=True)
            with self.mail_mu:
                # A name with no mail yet has read all of it: recorded, so that
                # its first pull hands over whatever arrives from here on. The
                # record comes before the name is listed as claimed, from when
                # a send may store mail for it: mail stored between an empty
                # look and a later record would leave the name without one, and
                # its first pull would set that mail aside as older mail.
                if not os.path.isfile(self.cursor_path(name)) and not self._inbox_lines(name):
                    self._write_cursor(name, 0)
            ent = {"sock": sock, "claimed_at": time.time(), "_srv": srv,
                   "kind": "local"}
            ent.update(self._blank_axes())
            with self.mu:
                self.identities[name] = ent
            self._seed_seen(name)
            self._plant(name)
            threading.Thread(target=self._identity_server, args=(name, srv),
                             daemon=True).start()
            if ws is not None:
                with self.mu:
                    self.identities[name]["workspace"] = ws
            if card is not None:
                with self.mu:
                    if not self.identities[name].get("card"):
                        self.identities[name]["card"] = card
            self._persist_identities()
        self.log("claimed identity:", name, "->", sock)
        # Return the workspace we actually RECORDED (not the one we computed):
        # callers that place the agent in the world — _do_spawn above all — must
        # put it where the record says it lives, or the record is a lie.
        return {"ok": True, "workspace": self._workspace_of(name)}

    def _do_claim_for_session(self, name, pid, boxed=False, cwd=None, worktree=False):
        """com8_claim from a Claude Code session's own MCP server: claim `name`
        and bind it to that session (see "the claim binding"). `pid` is the MCP
        server's parent, which the CLI found among its own ancestors. Where it
        is not a live Claude Code session (the server runs under Codex or
        Antigravity), this is a plain claim and the answer says why nothing is
        bound. Where another live session already receives the name's mail,
        nothing changes and the claim is refused: the first session keeps the
        name until it releases it or ends. It is a person's own claim, like the
        claim op: a name too long for the socket folder is refused, not given
        a short socket (a name already on file is kept)."""
        if boxed:
            return {"ok": False, "err": "a boxed identity's mail goes to its container; "
                                        "it is not bound to a session"}
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1:
            return {"ok": False, "err": "invalid mcp_session (want the pid of the Claude Code "
                                        "process that runs this MCP server)"}
        with self.mu:
            ent = self.identities.get(name)
            seat = ent.get("seat") if ent and ent.get("kind") == "local" else None
        if seat:
            # The name is a worker's: spawn or `seat bind` made that seat its
            # execution. The agent in the seat may claim its own name (a Codex
            # worker does, to pull its mail), as a plain claim. Anybody else is
            # refused: a plain claim would open the worker's mail to its pull.
            if not self._runs_in_seat(pid, seat):
                return self._seat_refusal(name, seat)
            r = self._do_claim(name, cwd=cwd, worktree=worktree, short_ok=False)
            return dict(r, bound=None, arrives=self._arrival(name), unbound=(
                "%s runs in its seat %s, where this agent runs, so the claim binds no session"
                % (name, seat))) if r.get("ok") else r
        b, why = self._binding_for_pid(pid)
        if b is None:
            r = self._do_claim(name, cwd=cwd, worktree=worktree, short_ok=False)
            return dict(r, bound=None, unbound=why, arrives=self._arrival(name)) if r.get("ok") else r
        refusal = self._bind_conflict(name, b)
        if refusal:
            return {"ok": False, "err": refusal + "; it keeps the name until it releases it or ends",
                    "bound": None, "held": True}
        genuine, planted = self._native_split(self._scan_sidecars().get(name) or [])
        plant = None if genuine else self._choose_session(planted)
        if plant:
            # Another program planted a sidecar under the name (an older daemon,
            # HOMI, writes `communicate-homi`; a bridge `communicate-peer`).
            # Claimed as 0.7.0 claimed it, plainly, and bound to no session. A
            # follow-up will refuse names that a running HOMI holds, before any
            # move between computers; that supersedes this.
            r = self._do_claim(name, cwd=cwd, worktree=worktree, short_ok=False)
            # A bridge's plant is the far session's own sidecar, so its version is another
            # machine's text: shown escaped, on this one line. The pid is digits (the bridge
            # checks it before it plants).
            return dict(r, bound=None, arrives=self._arrival(name), unbound=(
                "%s is held by a sidecar that another program planted (%s, pid %s), not by a Claude "
                "Code session, so this claim binds no session" % (
                    name, _shown(plant.get("version") or "no version"), plant.get("pid")))) if r.get("ok") else r
        r = self._do_claim(name, cwd=cwd, worktree=worktree, short_ok=False)
        if not r.get("ok"):
            return r
        with self.claim_mu:
            # Two sessions binding one name at once: the first to get here wins.
            refusal = self._bind_conflict(name, b, native=False)
            if refusal:
                return {"ok": False, "err": refusal + "; it keeps the name until it releases it or ends",
                        "bound": None, "already": True, "held": True}
            with self.mu:
                ent = self.identities.get(name)
                if not ent or ent.get("kind") != "local" or ent.get("boxed"):
                    return {"ok": False, "err": "%s is not a local identity here" % name}
                seat = ent.get("seat")
                prev = ent.get("session")
                same = bool(prev) and self._same_session(prev, b)
                if not seat and not same:
                    # One hold of the lock with the seat check: `seat bind`
                    # sets a seat and ends a binding under this lock too.
                    ent["session"] = b
            if seat:
                # A seat was bound to the name while this claim was made.
                return self._seat_refusal(name, seat)
            if not same:
                self._persist_identities()
        if same:
            b = prev
        else:
            self.log("bound", name, "to the Claude Code session in pid", b["pid"],
                     "(moved from pid %s)" % prev.get("pid") if prev else "")
        # Mail that waited for the name goes to the session at once.
        threading.Thread(target=self._safe_deliver, args=(name,), daemon=True).start()
        return dict(r, bound={"pid": b["pid"], "sessionId": b.get("sessionId")},
                    moved_from=(prev.get("pid") if prev and not same else None))

    def _arrival(self, name):
        """How `name`'s mail reaches its agent now, in words, for a claim that
        binds no session; None when it waits to be pulled. In delivery's own
        order: a session first, then the seat relay."""
        sess, how = self._route(name)
        if sess and how == "native" and self._genuine_session(sess):
            return ("its mail is pushed natively to the session that carries the name (pid %s), so "
                    "there is nothing to pull" % sess.get("pid"))
        if sess and how == "native":
            return ("its mail goes to that sidecar (pid %s), as in 0.7.0, and a pull of it is refused"
                    % sess.get("pid"))
        if sess:
            return "its mail is pushed to the session that claimed it (pid %s)" % sess.get("pid")
        with self.mu:
            ent = dict(self.identities.get(name) or {})
        if ent.get("seat") and ent.get("seat_relay"):
            return ("its mail is typed into seat %s (its relay is on), so there is nothing to pull"
                    % ent["seat"])
        return None

    @staticmethod
    def _seat_refusal(name, seat):
        return {"ok": False, "held": True, "bound": None,
                "err": ("%s is bound to a worker's seat (%s): its mail goes to the agent there, so this "
                        "session may not claim it, pull it or read it. Choose another name; if that worker "
                        "is gone, release the name (com8 release %s) and claim it again"
                        % (name, seat, name))}

    def _runs_in_seat(self, pid, seat):
        """Is process `pid` the process in `seat` (a pane of this daemon's own
        tmux server), or one of its descendants? False whenever that cannot be
        measured: a remote seat, no tmux, or an unreadable process table."""
        if not re.match(r"%[0-9]+\Z", str(seat)):
            return False
        try:
            pane = self._seat_drv()._field(seat, "#{pane_pid}")
        except Exception:
            return False
        chain = _ancestor_pids(pid) if pane.isdigit() else None
        return bool(chain) and int(pane) in chain

    def _workspace_of(self, name):
        with self.mu:
            ent = self.identities.get(name) or {}
            ws = ent.get("workspace")
        return dict(ws) if isinstance(ws, dict) else None

    def _box_drain_loop(self, name):
        """Hold a persistent connection to a boxed agent's OUTBOX socket (the
        second published socket) and route every frame it emits. At-least-once:
        each frame carries msg_id; we ack on the same connection after routing,
        and the in-box shim clears its spool on ack. The from-rewrite happens
        here — a guest path means nothing on the host; attribution is the boxed
        identity itself."""
        out_sock = self.box_dir(name, "outbox.sock")
        backoff = 1.0

        def still_boxed():
            with self.mu:
                ent = self.identities.get(name)
            return bool(ent and ent.get("boxed"))

        while not self.stop_ev.is_set():
            if not still_boxed():
                return  # released or re-claimed unboxed: stop draining
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(2.0)
            try:
                s.connect(out_sock)
                backoff = 1.0
                buf = b""
                while not self.stop_ev.is_set():
                    try:
                        chunk = s.recv(65536)
                    except socket.timeout:
                        # Re-check ownership on every idle tick: a release or
                        # re-claim-unboxed must stop this drain within ~2s, not
                        # keep routing a detached container's frames as `name`.
                        if not still_boxed():
                            return
                        continue
                    if not chunk:
                        break  # box side closed; reconnect
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        if not line.strip():
                            continue
                        try:
                            fr = json.loads(line.decode("utf-8", "replace"))
                        except Exception:
                            continue
                        if not still_boxed():
                            return
                        to = fr.get("to") or ""
                        text = fr.get("text") or ""
                        mid = fr.get("msg_id") or ""
                        if to and text and mid:
                            # Route with the frame's OWN msg_id so a re-offer
                            # after a lost ack is deduped end-to-end (a fresh id
                            # would slip past every seen-set).
                            r = self._do_send(to, text, name, msg_id=mid)
                            ok = bool(r.get("ok"))
                            fatal = (not ok) and bool(r.get("err"))
                        else:
                            ok, fatal = False, True  # malformed: never routable
                        # A permanently-unroutable frame must not spin forever
                        # (the box re-offers on every nack). Ack it as accepted
                        # after dead-lettering, mirroring the link poison path.
                        if fatal:
                            self._box_deadletter(name, fr)
                            ok = True
                        try:
                            s.sendall((json.dumps(
                                {"ack": mid, "ok": ok}) + "\n").encode())
                        except OSError:
                            break
            except OSError:
                pass
            finally:
                try:
                    s.close()
                except OSError:
                    pass
            self.stop_ev.wait(backoff)
            backoff = min(backoff * 2, 15.0)

    def _box_deadletter(self, name, frame):
        d = self.box_dir(name, "dead")
        os.makedirs(d, exist_ok=True)
        try:
            _atomic_write(os.path.join(d, "%d-%s.json" % (
                int(time.time() * 1000), (frame.get("msg_id") or "x")[:16])),
                json.dumps(frame))
        except Exception as e:
            self.log("box dead-letter failed:", name, e)
        self.log("box frame dead-lettered:", name, frame.get("to"))

    def _do_release(self, name):
        with self.claim_mu:
            with self.mu:
                ent = self.identities.pop(name, None)
                parked = self._parked_idents.pop(name, None)
            # A PARKED record (failed to re-bind at load) is releasable too —
            # otherwise it is immortal: re-parked and re-persisted every boot
            # with no verb that can ever delete it.
            if not ent and parked is not None:
                self._persist_identities()
                self.log("released parked identity:", name)
                return {"ok": True, "parked": True}
            if not ent:
                return {"ok": False, "err": "not claimed: %s" % name}
            try:
                if ent.get("_srv") is not None:
                    ent["_srv"].close()
            except OSError:
                pass
            try:
                # A boxed identity's socket belongs to the container's
                # forwarder — never unlink it out from under a running box.
                if not ent.get("boxed"):
                    os.unlink(ent["sock"])
            except OSError:
                pass
            self._unplant(name)
            self._persist_identities()
        self.log("released identity:", name)
        return {"ok": True}

    def _rebind(self, name):
        with self.claim_mu:
            with self.mu:
                ent = self.identities.get(name)
            if not ent:
                return
            try:
                ent["_srv"].close()
            except (OSError, KeyError):
                pass
            srv = self.bind_unix(ent["sock"])
            ent["_srv"] = srv
            threading.Thread(target=self._identity_server, args=(name, srv),
                             daemon=True).start()

    def _note_short_sock(self, name):
        with self.mu:
            sock = (self.identities.get(name) or {}).get("sock") or ""
        if os.path.basename(sock).startswith("c8h-"):
            self.log("name", name, "does not fit", self.sockdir, "— answering at the short socket", sock)

    def _load_identities(self):
        data = _read_json(self.path("identities.json"), {})
        for name in sorted(data):
            e = data.get(name) or {}
            if e.get("kind") == "proxy" and e.get("home"):
                if not self._ensure_proxy(name, e["home"]):
                    # Kept on file and reported (status, doctor), never dropped.
                    why = self._bind_errs.pop(name, None) or "could not be restored"
                    self.log("re-proxy failed (kept, not answering):", name, why)
                    self._parked_idents[name] = e
                    self._parked_why[name] = why
                else:
                    self._note_short_sock(name)
                continue
            r = self._do_claim(name, boxed=bool(e.get("boxed")))
            if not r.get("ok"):
                self.log("re-claim failed (kept, not answering):", name, r.get("err"))
                self._parked_idents[name] = e   # keep it — never erase on persist
                self._parked_why[name] = r.get("err") or "could not be restored"
                continue
            self._note_short_sock(name)
            with self.mu:
                if name in self.identities:
                    # claimed_at first: _do_claim above stamped a fresh
                    # time.time(), so without restoring it every daemon restart
                    # reset the age of every address to zero.
                    # A session binding comes back as it was saved; the
                    # first look at it ends it if its session has gone.
                    for k in ("claimed_at", "seat", "seat_relay", "relay_pane", "aliases",
                              "workspace", "place", "surface", "card",
                              "supervision", "session"):
                        if e.get(k) is not None:
                            self.identities[name][k] = e[k]
        self._persist_identities()

    def _name_for_socket(self, sock_path):
        """Reverse-resolve a sender socket to a session name (for envelope
        attribution when a local session messages a proxy identity)."""
        if not sock_path:
            return None
        try:
            files = os.listdir(self.sessdir)
        except OSError:
            return None
        for fn in files:
            if not fn.endswith(".json"):
                continue
            d = _read_json(os.path.join(self.sessdir, fn), None)
            if isinstance(d, dict) and d.get("messagingSocketPath") == sock_path:
                return d.get("name")
        return None

    def _ensure_proxy(self, name, device):
        """A remote sender becomes a local proxy peer: a stable socket + a
        planted sidecar, so local sessions list it and reply to it by name.
        Frames arriving on a proxy socket are queued out to its home device.
        Never shadows a locally-claimed identity."""
        # A fleet-qualified proxy (sender@fleet) is legal — and self-routing:
        # _do_send splits it back into (name, fleet-link). Bare names keep the
        # strict local rule.
        base, _, qual = (name or "").partition("@")
        if (not self._NAME_RE.match(base) or name in self._RESERVED
                or (qual and not self._DEV_RE.match(qual))):
            return None
        with self.claim_mu:  # atomic vs concurrent claims/proxies/releases
            with self.mu:
                ent = self.identities.get(name)
            if ent is not None:
                if ent.get("kind") != "proxy":
                    return None
                if ent.get("home") != device:
                    # Two devices sending as one name: first home wins;
                    # surface it instead of silently misrouting replies.
                    self.log("proxy home collision:", name, "stays",
                             ent.get("home"), "— also seen via", device)
                return ent
            if qual:
                # M-3: a granted peer varying `from` mints a socket + sidecar +
                # thread per name — cap it per fleet. Mail still lands with its
                # attribution string; only the proxy ARTIFACTS stop being minted.
                try:
                    cap = int(os.environ.get("COM8_PROXY_CAP") or 32)
                except ValueError:
                    cap = 32
                with self.mu:
                    n = sum(1 for k, e in self.identities.items()
                            if e.get("kind") == "proxy"
                            and k.endswith("@" + qual))
                if n >= cap:
                    self.log("proxy cap: not minting", name,
                             "(%d @%s proxies, cap %d)" % (n, qual, cap))
                    return None
            sock = self.identity_sock(name, short_ok=True)
            try:
                srv = self.bind_unix(sock)
            except OSError as e:
                self.log("proxy bind failed:", name, e)
                self._bind_errs[name] = str(e)
                return None
            ent = {"sock": sock, "claimed_at": time.time(), "_srv": srv,
                   "kind": "proxy", "home": device}
            # Shaped like every other identity -- blank axes, then the one axis
            # a proxy actually knows at birth: it is BY DEFINITION remote, home
            # at `device`. Without this, _persist_identities's fallback (no
            # "place" key here) derives place:{"kind":"local"} for an identity
            # that is never local -- the same class of lie as an unmeasured seat.
            ent.update(self._blank_axes())
            ent["place"] = {"kind": "remote", "device": device}
            with self.mu:
                self.identities[name] = ent
            self._plant(name)
            threading.Thread(target=self._identity_server, args=(name, srv),
                             daemon=True).start()
            self._persist_identities()
        self.log("proxy identity:", name, "home", device)
        return ent

    # -- links (com8 ↔ com8) ------------------------------------------
    #
    # One link per device pair; each side manages only its OUTBOUND half, so
    # inbound and outbound fail independently. Envelopes arrive on a
    # per-device inbound socket (in/<device>.sock) — attribution derives from
    # the ARRIVAL LINE, not a sender-claimed string. Delivery is
    # at-least-once: files queue under out/<device>/ until the far com8
    # acks the msg_id; receivers dedup on a per-device ring.

    _DEV_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")

    def link_in_sock(self, device):
        return self.path("in", device + ".sock")

    def _persist_links(self):
        with self.mu:
            data = {d: {"addr": e.get("addr"), "sock": e.get("sock"),
                        "remote_home": e.get("remote_home"),
                        "allow_seats": e.get("allow_seats", False),
                        "kind": e.get("kind", "device"),
                        "remote_in": e.get("remote_in"),
                        "identity_file": e.get("identity_file"),
                        "key_fp": e.get("key_fp"),
                        "handle": e.get("handle"),
                        "card_v": e.get("card_v"),
                        "created_at": e.get("created_at")}
                    for d, e in self.links.items()}
        # A re-established link supersedes its parked copy; round-trip the rest
        # so a bad link never loses its durable record.
        for d in [d for d in self._parked_links if d in data]:
            self._parked_links.pop(d, None)
        for d, e in self._parked_links.items():
            data.setdefault(d, e)
        _atomic_write(self.path("links.json"), json.dumps(data, indent=1))

    # -- cross-fleet: control token, grants, cards --------------------------------

    def _ensure_control_token(self):
        p = self.path("control.token")

        def read_existing():
            # NOFOLLOW rejects aliases; NONBLOCK lets us reject FIFOs/devices
            # without waiting for a writer. Validate the opened inode before
            # changing permissions or reading any token bytes.
            fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                    raise PermissionError("control.token must be a regular file owned by this user")
                if stat.S_IMODE(st.st_mode) != 0o600:
                    os.fchmod(fd, 0o600)
                with os.fdopen(fd, "r", encoding="utf-8", closefd=False) as f:
                    tok = f.read().strip()
                if not tok:
                    raise ValueError("control.token is empty; refusing to replace an existing token")
                return tok
            finally:
                os.close(fd)

        try:
            return read_existing()
        except FileNotFoundError:
            pass

        # Publish complete bytes without replacing a concurrent creator's
        # token. An exclusive empty destination would expose a partial token
        # to readers; linking a private completed file has no such interval.
        tok = os.urandom(24).hex()
        tmp = self.path(".control.token-" + uuid.uuid4().hex)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                os.fchmod(f.fileno(), 0o600)
                f.write(tok)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.link(tmp, p, follow_symlinks=False)
            except FileExistsError:
                pass
        finally:
            os.unlink(tmp)
        return read_existing()

    def _needs_token(self):
        with self.mu:
            return any(e.get("kind") == "fleet" for e in self.links.values())

    # -- the user (the person; fleet == user) -------------------------------------

    def fleet_name(self):
        """The operator's name on the wire, one precedence everywhere:
        COM8_FLEET env (the test hook) > user.json handle > OS username.
        Every card/status call re-derives this — the handle is asserted by the
        work itself, never copied around (the registry law)."""
        env = os.environ.get("COM8_FLEET")
        if env:
            return env
        with self.mu:
            u = self.user
        if u and u.get("handle"):
            return u["handle"]
        return getpass_user()

    def _do_user(self):
        env = os.environ.get("COM8_FLEET")
        with self.mu:
            u = dict(self.user) if self.user else None
        source = "env" if env else ("user.json" if u else "default")
        return {"ok": True, "user": u, "source": source,
                "effective": self.fleet_name(),
                "device": self.device, "version": COM8_VERSION}

    def _do_user_set(self, handle, display=None, force=False, via="cli"):
        """The claim ceremony's write. The ONLY writer of user.json — a missing
        record is degraded mode, never a trigger to regenerate one."""
        if not _HANDLE_RE.match(handle or "") or handle in self._RESERVED:
            return {"ok": False, "err": "invalid handle (lowercase letters, "
                    "digits, hyphen; max 32; not a reserved name)"}
        # claim_mu makes check-decide-write atomic: two concurrent user-set
        # calls must not both pass the force gate and silently last-write-win
        # (same shape as identity claims, same lock).
        with self.claim_mu:
            with self.mu:
                prev = dict(self.user) if self.user else None
            if prev and prev.get("handle") != handle and not force:
                return {"ok": False, "err": "already claimed as @%s "
                        "(re-run with --force to change it)" % prev.get("handle")}
            u = {"v": 1, "handle": handle,
                 # Same handle again = a touch-up (keep the claim time); a new
                 # handle is a new claim.
                 "created_at": (prev.get("created_at") if prev
                                and prev.get("handle") == handle else time.time()),
                 "claimed_via": via}
            if display:
                u["display"] = display
            elif prev and prev.get("handle") == handle and prev.get("display"):
                u["display"] = prev["display"]
            _atomic_write(os.path.join(self.root, "user.json"),
                          json.dumps(u, indent=1))
            with self.mu:
                self.user = u
        self.log("user: claimed @%s (via %s)" % (handle, via))
        return {"ok": True, "user": u, "changed": prev != u}

    def _load_grants(self):
        gdir = self.path("grants")
        try:
            files = os.listdir(gdir)
        except OSError:
            return
        now = time.time()
        with self.grants_mu:
            for f in files:
                if f.endswith(".json"):
                    fleet = f[:-5]
                    data = _read_json(os.path.join(gdir, f), {})
                    self.grants[fleet] = set(data.get("granted") or [])
                    self.grant_auto[fleet] = {
                        n: t for n, t in (data.get("auto") or {}).items()
                        if isinstance(t, (int, float)) and t > now}
                    self.grant_auto_saved[fleet] = dict(self.grant_auto[fleet])
                    if data.get("fp"):
                        self.grant_fp[fleet] = data["fp"]

    def _persist_grant(self, fleet):
        """Caller MUST hold grants_mu (plain Lock, not reentrant)."""
        os.makedirs(self.path("grants"), exist_ok=True)
        now = time.time()
        auto = {n: t for n, t in self.grant_auto.get(fleet, {}).items() if t > now}
        self.grant_auto[fleet] = auto
        data = {"granted": sorted(self.grants.get(fleet, set()))}
        if auto:
            data["auto"] = dict(auto)
        if self.grant_fp.get(fleet):
            data["fp"] = self.grant_fp[fleet]
        _atomic_write(self.path("grants", fleet + ".json"),
                      json.dumps(data, indent=1))
        self.grant_auto_saved[fleet] = dict(auto)   # what is now on disk

    def _pin_grant_fp(self, fleet):
        """First grant to a fleet pins the key it was made to. A petname later
        re-bound to a DIFFERENT key must not inherit the grants — the grant was
        to a person (a key), not to a string. Caller holds grants_mu."""
        if fleet in self.grant_fp:
            return
        with self.mu:
            lfp = (self.links.get(fleet) or {}).get("key_fp")
        if lfp:
            self.grant_fp[fleet] = lfp

    def _do_grant(self, fleet, name):
        if not self._DEV_RE.match(fleet or ""):
            return {"ok": False, "err": "invalid fleet name"}
        if name and not self._NAME_RE.match(name):
            return {"ok": False, "err": "invalid identity name"}
        with self.grants_mu:
            self.grants.setdefault(fleet, set())
            if name:
                self.grants[fleet].add(name)
            self._pin_grant_fp(fleet)
            self._persist_grant(fleet)
            granted = sorted(self.grants[fleet])
        return {"ok": True, "fleet": fleet, "granted": granted}

    def _auto_grant(self, fleet, name):
        """The return path for an outbound send: TTL'd, refreshed per send,
        never a permanent human grant — one prompt-injected message must not
        durably open an agent's mailbox to a foreign operator. Persist only
        when the expiry moved materially (>TTL/10), not one fsync per send."""
        try:
            ttl = float(os.environ.get("COM8_AUTOGRANT_TTL") or 604800)
        except ValueError:
            ttl = 604800.0
        with self.grants_mu:
            new_exp = time.time() + ttl
            fresh = name not in self.grant_auto.get(fleet, {})
            self.grant_auto.setdefault(fleet, {})[name] = new_exp
            # Persist only when the DURABLE record has drifted > TTL/10 behind
            # the true expiry — comparing to the last PERSISTED value, not the
            # in-memory one (which is refreshed every send, so comparing to it
            # persisted exactly once and let the on-disk expiry freeze and lapse
            # a still-active conversation across a restart).
            saved = self.grant_auto_saved.get(fleet, {}).get(name, 0)
            if new_exp - saved > ttl / 10.0:
                self._pin_grant_fp(fleet)
                self._persist_grant(fleet)
        if fresh:
            self.log("auto-granted return path:", name, "to fleet", fleet,
                     "(ttl %ds)" % int(ttl))

    def _do_revoke_grant(self, fleet, name):
        if not self._DEV_RE.match(fleet or ""):
            return {"ok": False, "err": "invalid fleet name"}
        with self.grants_mu:
            self.grants.setdefault(fleet, set()).discard(name)
            self.grant_auto.get(fleet, {}).pop(name, None)
            self._persist_grant(fleet)
            granted = sorted(self.grants[fleet])
        return {"ok": True, "fleet": fleet, "granted": granted}

    def _is_granted(self, fleet, name):
        with self.grants_mu:
            if name in self.grants.get(fleet, set()):
                return True
            return self.grant_auto.get(fleet, {}).get(name, 0) > time.time()

    def _human_granted(self, fleet, name):
        with self.grants_mu:
            return name in self.grants.get(fleet, set())

    def _link_fleet(self, device):
        """If the arrival link `device` is a fleet (cross-operator) link, return
        its fleet petname (== the link name); else None. Attribution is by the
        arrival line: whatever lands on in/<name>.sock IS that fleet."""
        with self.mu:
            ent = self.links.get(device) or {}
        return device if ent.get("kind") == "fleet" else None

    def _fleet_key(self):
        """This device's fleet keypair — outbound dials only, generated once,
        never leaves the machine. Returns (private_path, pubkey_line, fp)."""
        priv = self.path("keys", "fleet_ed25519")
        os.makedirs(self.path("keys"), exist_ok=True)
        if not os.path.exists(priv):
            subprocess.run(["ssh-keygen", "-t", "ed25519", "-N", "", "-q",
                            "-f", priv, "-C", "com8/%s@%s" %
                            (self.fleet_name(), self.device)],
                           check=True, capture_output=True)
        pub = ""
        try:
            with open(priv + ".pub") as f:
                pub = f.read().strip()
        except OSError:
            pass
        fp = ""
        try:
            out = subprocess.run(["ssh-keygen", "-lf", priv + ".pub"],
                                 capture_output=True, text=True, timeout=5)
            fp = (out.stdout or "").split()[1] if out.returncode == 0 else ""
        except Exception:
            pass
        return priv, pub, fp

    def _do_card(self, signed=False):
        """This device's com8-card: what a peer needs to link back to us. The
        inbound path is included because a forward-only key cannot probe $HOME.
        signed=True mints the v2 INVITE form: the card signed by this device's
        key (ssh-keygen -Y over the canonical sig-less bytes), so an acceptor
        can prove the handle inside belongs to the key inside — and pin a
        fingerprint recomputed from that key, never a claimed string."""
        # How a peer dials us is the dial host, not the device name: the name
        # may be the neutral default, which is no hostname.
        addr = "%s@%s" % (getpass_user(), self_dial_host(self.device))
        try:
            priv, pub, fp = self._fleet_key()
        except Exception as e:
            return {"ok": False, "err": "fleet key: %s" % e}
        card = {
            "v": 1, "kind": "com8-card",
            "fleet": self.fleet_name(),
            "user": (self.user or {}).get("handle"),
            "device": self.device,
            "addr": addr,
            "tailscale_ip": _tailscale_ip(),
            "pubkey": pub,
            "fingerprint": fp,
            # (identity_file deliberately NOT here: the private key's absolute
            # path — username included — is local business; no peer reads it.)
            # A peer's mail to us arrives on in/<their-fleet>.sock; we tell them
            # the directory so their invite carries the exact bind path.
            "inbound_dir": self.path("in"),
        }
        if signed:
            card["v"] = 2
            payload = json.dumps(card, sort_keys=True,
                                 separators=(",", ":")).encode()
            import tempfile
            try:
                with tempfile.TemporaryDirectory(dir=self.path("keys")) as td:
                    pf = os.path.join(td, "card")
                    with open(pf, "wb") as f:
                        f.write(payload)
                    r = subprocess.run(["ssh-keygen", "-Y", "sign", "-f", priv,
                                        "-n", "com8-card", pf],
                                       capture_output=True, text=True, timeout=10)
                    if r.returncode != 0:
                        return {"ok": False, "err": "ssh-keygen -Y sign failed "
                                "(OpenSSH >= 8.0 required): %s" % r.stderr.strip()}
                    with open(pf + ".sig") as f:
                        card["sig"] = f.read()
            except (OSError, subprocess.TimeoutExpired) as e:
                return {"ok": False, "err": "card signing: %s" % e}
        return {"ok": True, "card": card}

    def _seed_seen_dev(self, device):
        ids = set()
        tail = []
        try:
            with open(self.path("seen", device), encoding="utf-8") as f:
                tail = [l.strip() for l in f.readlines() if l.strip()][-500:]
        except OSError:
            pass
        for line in tail:
            ids.add(line)
        # Keep the on-disk file a ring too (it is append-only between loads).
        try:
            _atomic_write(self.path("seen", device), "\n".join(tail) + ("\n" if tail else ""))
        except OSError:
            pass
        self.seen_dev[device] = ids

    def _remember_dev_msg(self, device, msg_id):
        self.seen_dev.setdefault(device, set()).add(msg_id)
        try:
            with open(self.path("seen", device), "a", encoding="utf-8") as f:
                f.write(msg_id + "\n")
        except OSError:
            pass

    def _ssh_cmd(self, device, addr, remote_home):
        """The exact outbound dial: BatchMode (auth failures fail cleanly,
        never prompt), forward-only -L toward the peer's inbound socket FOR
        THIS device, StreamLocalBindUnlink so a dead tunnel's socket litter
        never blocks the redial. A fleet link adds -i <fleet key> +
        IdentitiesOnly (never the default agent keys) and takes the remote
        inbound path VERBATIM from the invite card — a forward-only key cannot
        run `echo $HOME`, so the path can never be composed."""
        with self.mu:
            ent = dict(self.links.get(device) or {})
        rin = ent.get("remote_in")
        if not rin:
            rin = "%s/.local/state/communicate/com8/in/%s.sock" % (
                remote_home or "<REMOTE_HOME>", self.device)
        lsock = self.path("links", device + ".sock")
        cmd = ["ssh", "-N",
               "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
               "-o", "ExitOnForwardFailure=yes",
               "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
               "-o", "StreamLocalBindMask=0177",
               "-o", "StreamLocalBindUnlink=yes"]
        idf = ent.get("identity_file")
        if idf:
            cmd += ["-i", idf, "-o", "IdentitiesOnly=yes"]
        # `--` ends ssh's options: the address is the destination, never an
        # option, whatever it holds (_ssh_addr_error refuses one sooner).
        cmd += ["-L", "%s:%s" % (lsock, rin), "--", addr]
        return cmd

    def _remote_home(self, addr, identity_file=None):
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8"]
        if identity_file and os.path.exists(identity_file):
            # Same identity the forward will use — otherwise this probe rests
            # on an ssh agent the daemon does not have under launchd/systemd.
            cmd += ["-i", identity_file, "-o", "IdentitiesOnly=yes"]
        try:
            out = subprocess.run(cmd + ["--", addr, "echo $HOME"],
                                 capture_output=True, text=True, timeout=15)
            home = (out.stdout or "").strip().splitlines()
            return home[-1] if home and out.returncode == 0 else None
        except Exception:
            return None

    def _ensure_ssh(self, device):
        """Keep one ssh -N -L child alive per addr-linked device; returns the
        local end of the forward. Raises OSError when the dial fails (the
        outbound loop turns that into per-device backoff)."""
        with self.mu:
            ent = dict(self.links.get(device) or {})
        addr = ent.get("addr")
        if not addr:
            return None
        bad = _ssh_addr_error(addr)
        if bad:
            raise OSError("refusing to dial %s: %s" % (device, bad))
        lsock = self.path("links", device + ".sock")
        proc = self.ssh_procs.get(device)
        if proc is not None and proc.poll() is None and os.path.exists(lsock):
            return lsock
        if proc is not None and proc.poll() is not None:
            self.ssh_procs.pop(device, None)
        rhome = ent.get("remote_home")
        # A fleet link carries the remote inbound path in its invite card, so we
        # never probe $HOME (the forward-only key forbids exec). Only device
        # links (full trust, same operator) resolve the home.
        if not rhome and not ent.get("remote_in"):
            rhome = self._remote_home(addr, ent.get("identity_file"))
            if not rhome:
                raise OSError("cannot resolve remote $HOME on %s" % addr)
            with self.mu:
                if device in self.links:
                    self.links[device]["remote_home"] = rhome
            self._persist_links()
        try:
            os.unlink(lsock)
        except OSError:
            pass
        cmd = self._ssh_cmd(device, addr, rhome)
        self.log("link", device, "dialing:", " ".join(cmd))
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True)
        self.ssh_procs[device] = proc
        deadline = time.time() + 10
        while time.time() < deadline:
            if os.path.exists(lsock):
                return lsock
            if proc.poll() is not None:
                break
            time.sleep(0.2)
        raise OSError("ssh link to %s did not come up" % device)

    def _do_link(self, device, addr=None, sock=None, print_cmd=False,
                 allow_seats=None, fleet=False, remote_in=None,
                 identity_file=None, key_fp=None, handle=None, card_v=None,
                 repoint=False):
        if not self._DEV_RE.match(device or ""):
            return {"ok": False, "err": "invalid device name"}
        if device == self.device:
            return {"ok": False, "err": "refusing to link to self"}
        # The address becomes ssh's destination. A link request reaches this
        # daemon from any same-user process (and a peer's card supplies one),
        # and a stored record is replayed through here at start, so this is
        # where every address enters the daemon: check it before anything is
        # bound, stored or dialed. A refused stored record stays parked.
        if addr not in (None, ""):
            bad = _ssh_addr_error(addr)
            if bad:
                return {"ok": False, "err": "refusing link %s: %s" % (device, bad)}
        # Seat-control grant: opt-in per link, upgradable in place. None = keep
        # the current grant; True/False = set it. A link carries mail by default;
        # driving this device's seats from the far side requires an explicit grant.
        prior = self.links.get(device) or {}
        prior_grant = prior.get("allow_seats", False)
        # Fleet (cross-operator) vs device (same-operator, full trust) link kind.
        kind = "fleet" if (fleet or prior.get("kind") == "fleet") else prior.get("kind", "device")
        remote_in = remote_in or prior.get("remote_in")
        identity_file = identity_file or prior.get("identity_file")
        key_fp = key_fp or prior.get("key_fp")
        handle = handle or prior.get("handle")
        card_v = card_v or prior.get("card_v")
        if print_cmd:
            with self.mu:
                stored = dict(self.links.get(device) or {})
            return {"ok": True,
                    "cmd": self._ssh_cmd(device, addr or stored.get("addr") or "<ADDR>",
                                         stored.get("remote_home"))}
        # A link names ONE device, by name only (a device link has no key; a
        # fleet link pins its peer's key). Pointing an existing link at another
        # address or socket may be ANOTHER device that calls itself by the same
        # name (a cloned machine, two devices left with one name), and mail and
        # any seat-control grant would follow it silently. A matching key does
        # not prove the new address: public keys are public, and an unsigned
        # card can pair a peer's real key with any address. So every move needs
        # the caller's confirmation (repoint), whatever the key, and a confirmed
        # move drops the seat grant unless this request grants it again. A link
        # with no transport yet is filled in.
        #
        # A different key is refused even with repoint: the grants made to this
        # fleet are pinned to the old key (_pin_grant_fp), so a re-keyed link
        # would refuse all its inbound mail. The one re-key path is the
        # documented ceremony: `com8 federate revoke NAME` (which clears the pin)
        # and connecting again.
        old = (prior.get("addr") or None, prior.get("sock") or None)
        if not addr and not sock:
            # A request without a transport changes the link in place (a seat
            # grant, a key file): it keeps the transport it has. Erasing it
            # would leave a link that any later address "fills in" unconfirmed.
            addr, sock = old
        moved = bool((addr or sock) and any(old) and (addr or None, sock or None) != old)
        rekeyed = bool(key_fp and prior.get("key_fp") and key_fp != prior.get("key_fp"))
        # Card and peer values (an address, a card's inbound folder, a key
        # fingerprint) reach these messages, and the commands in them are meant
        # to be pasted: every value is shell-quoted, so a hostile card cannot
        # hide shell syntax in a command a person runs.
        q = shlex.quote
        if rekeyed:
            return {"ok": False, "refused": "rekey",
                    "err": ("link %s is pinned to key %s; refusing key %s, even with --repoint. "
                            "If %s really changed its key, run `com8 federate revoke %s` (it "
                            "removes the link and the old key's pin; grants stay) and connect "
                            "again with its new card, confirming it out of band."
                            % (q(device), q(prior.get("key_fp")), q(key_fp), q(device), q(device)))}
        repointed = moved
        if repointed and not repoint:
            new_t = ("--addr %s" % q(addr)) if addr else ("--sock %s" % q(sock))
            again = (" A card asked for this move: after that command, accept the card again "
                     "(`com8 connect` or `com8 federate accept`), so the link also takes the "
                     "card's inbound folder." if kind == "fleet" else "")
            return {"ok": False, "refused": "repoint",
                    "err": ("link %s already points at %s; refusing to re-point it to %s. If it "
                            "is the same device at a new address, confirm with `com8 link %s %s "
                            "--repoint` (its seat-control grant is reset unless you add "
                            "--allow-seats).%s If it is another device, give one of them another "
                            "name (COM8_SELF on that device) first."
                            % (q(device), q(old[0] or old[1]), q(addr or sock), q(device), new_t,
                               again))}
        if repointed and allow_seats is None:
            prior_grant = False
        if device not in self.link_in:
            srv = self.bind_unix(self.link_in_sock(device))
            self.link_in[device] = srv
            threading.Thread(target=self._link_server, args=(device, srv),
                             daemon=True).start()
        self._seed_seen_dev(device)
        os.makedirs(self.path("out", device), exist_ok=True)
        with self.mu:
            prev = self.links.get(device) or {}
        if prev.get("addr") and addr and prev["addr"] != addr:
            # Address changed: the old tunnel would silently keep carrying
            # traffic to the old host. Kill it and re-resolve the remote home.
            proc = self.ssh_procs.pop(device, None)
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
            prev = {}
        grant = prior_grant if allow_seats is None else bool(allow_seats)
        with self.mu:
            self.links[device] = {"addr": addr, "sock": sock,
                                  "remote_home": (prev.get("remote_home")
                                                  if prev.get("addr") == addr else None),
                                  "allow_seats": grant,
                                  "kind": kind, "remote_in": remote_in,
                                  "identity_file": identity_file, "key_fp": key_fp,
                                  "handle": handle, "card_v": card_v,
                                  "created_at": time.time()}
        self._persist_links()
        self.out_ev.set()
        self.log("%s %s:" % ("re-pointed" if repointed else "linked", kind), device, "->",
                 sock or addr or "?", "(seats %s)" % ("granted" if grant else "denied"))
        return {"ok": True, "allow_seats": grant, "kind": kind, "repointed": repointed}

    def _do_unlink(self, device):
        with self.mu:
            ent = self.links.pop(device, None)
        proc = self.ssh_procs.pop(device, None)
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
        try:
            os.unlink(self.path("links", device + ".sock"))
        except OSError:
            pass
        srv = self.link_in.pop(device, None)
        if srv:
            try:
                srv.close()
            except OSError:
                pass
            try:
                os.unlink(self.link_in_sock(device))
            except OSError:
                pass
        # A PARKED link (failed to re-bind at load) must be unlink-able too —
        # otherwise it is immortal and `federate revoke` reports a success
        # that removed nothing, with the stale pin left fail-closing forever.
        parked = self._parked_links.pop(device, None)
        if not ent and parked is None:
            return {"ok": False, "err": "not linked: %s" % device}
        # Clear the key-fingerprint pin so the documented re-key ceremony
        # (`federate revoke` → re-connect) actually works: the pin is
        # write-once, so a stale pin would fail-closed every inbound envelope
        # from the re-keyed peer forever. Human grants stay (same person,
        # new key); the next grant/auto-grant re-pins to the new key.
        with self.grants_mu:
            if self.grant_fp.pop(device, None) is not None:
                # The on-disk grants file carries the pin even when no human
                # grant does (auto-grants persist it) — rewrite it pin-less.
                self._persist_grant(device)
        self._persist_links()
        self.log("unlinked device:", device)
        return {"ok": True}

    def _load_links(self):
        data = _read_json(self.path("links.json"), {})
        for device, e in sorted(data.items()):
            e = e or {}
            try:
                r = self._do_link(device, addr=e.get("addr"), sock=e.get("sock"),
                                  allow_seats=e.get("allow_seats", False),
                                  fleet=(e.get("kind") == "fleet"),
                                  remote_in=e.get("remote_in"),
                                  identity_file=e.get("identity_file"),
                                  key_fp=e.get("key_fp"),
                                  handle=e.get("handle"),
                                  card_v=e.get("card_v"))
            except OSError as e2:
                # One bad link (e.g. an over-long socket path) must not take
                # the whole restore — and the daemon — down with it, NOR erase
                # the link's durable record (addr/remote_in/key_fp/handle) on
                # the next persist.
                self.log("re-link failed:", device, e2)
                self._parked_links[device] = e
                continue
            if not r.get("ok"):
                self.log("re-link failed:", device, r.get("err"))
                self._parked_links[device] = e

    def _link_server(self, device, srv):
        while not self.stop_ev.is_set():
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            threading.Thread(target=self._link_conn, args=(device, conn),
                             daemon=True).start()

    def _link_conn(self, device, conn):
        raw = cc_peer._read_line(conn, timeout=2.0)
        line = raw.split(b"\n", 1)[0].strip()
        resp = None
        if line:
            try:
                env = json.loads(line.decode("utf-8", "replace"))
            except Exception:
                env = None
            if isinstance(env, dict):
                try:
                    resp = self._recv_envelope(device, env)
                except Exception as e:
                    self.log("recv envelope failed:", device, _shown(str(e), 500))
                    resp = {"ok": False, "err": str(e)}
        if resp is not None:
            try:
                conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
            except OSError:
                pass
        try:
            conn.close()
        except OSError:
            pass

    def _recv_envelope(self, device, env):
        kind = env.get("kind")
        if env.get("v") != 1 or kind not in ("m", "r", "seat", "ping"):
            return {"ok": False, "err": "bad envelope"}
        mid = env.get("msg_id") or ""
        if not mid:
            return {"ok": False, "err": "bad envelope"}
        if kind == "ping":
            # The measured handshake (link-check / pair). Stateless by design:
            # no dedup entry, no claim, no mailbox — the ack IS the measurement.
            # Same-operator DEVICE links get the full pong (device names are
            # read from daemons, never typed). A FLEET peer gets a bare pong:
            # an ungranted foreign operator must not be able to poll device,
            # version, and current handle forever — the same non-enumeration
            # posture that token-gates `status`.
            if self._link_fleet(device):
                return {"ok": True, "ack": mid, "pong": True}
            with self.mu:
                u = self.user
            return {"ok": True, "ack": mid, "pong": True,
                    "device": self.device, "version": COM8_VERSION,
                    "user": (u or {}).get("handle")}
        if kind == "seat":
            # A seat op driven from a linked device. Opt-in per link: the far
            # device may drive our seats only if this link was granted
            # --allow-seats. Execute locally and return the RESULT in the ack
            # (seat ops are synchronous request/response, NOT queued mail, so no
            # dedup — one shot, executed live).
            with self.mu:
                granted = (self.links.get(device) or {}).get("allow_seats", False)
            if not granted:
                return {"ok": False, "err": "seat control not granted for %s "
                        "(run: com8 link %s --allow-seats)" % (device, device)}
            result = self._do_seat(env.get("sub", ""), env.get("args") or {})
            return {"ok": True, "ack": mid, "result": result}
        to = env.get("to") or ""
        frm = self._safe_sender(env.get("from"))
        text = env.get("text") or ""
        if not to:
            return {"ok": False, "err": "bad envelope"}
        if kind == "m" and not text:
            return {"ok": False, "err": "bad envelope"}
        if mid in self.seen_dev.setdefault(device, set()):
            return {"ok": True, "ack": mid, "dup": True}
        # A fleet (cross-operator) link is deny-by-default: the sender may only
        # address explicitly-granted names, no name is auto-created for them, and
        # the sender is proxied FLEET-QUALIFIED so a foreign fleet can never
        # shadow or squat a local name. Same-operator device links keep the
        # trusting behaviour (auto-claim, bare proxies).
        fleet = self._link_fleet(device)
        if fleet:
            # The grant fp pin: grants were made to a KEY, not to a petname
            # string. A link re-bound to a different key — or stripped of its
            # key while a pin exists — answers the same ambiguous error as no
            # grant at all (fail closed).
            with self.grants_mu:
                pin = self.grant_fp.get(fleet)
            with self.mu:
                lfp = (self.links.get(fleet) or {}).get("key_fp")
            if pin and lfp != pin:
                return {"ok": False, "err": "unknown or ungranted"}
        if fleet and not self._is_granted(fleet, to):
            # One deliberately-ambiguous error: never reveal which names exist.
            return {"ok": False, "err": "unknown or ungranted"}
        with self.mu:
            local_to = (to in self.identities
                        and self.identities[to].get("kind") == "local")
        # Both planes carry provenance: every link arrival is attributed
        # through the link's lens (fleet-qualified name, via=device), so a
        # peer's REPLY can no more render as a bare local correspondent than
        # its mail can.
        proxy_name = ("%s@%s" % (frm, fleet)) if fleet else frm
        if kind == "r":
            # A reply routed home from a remote target: resolve the pending ask
            # (by corr) and store durably in the asker's inbox.
            corr = env.get("corr") or ""
            if not local_to:
                if fleet:
                    return {"ok": False, "err": "unknown or ungranted"}
                # Device link: auto-claim as before, and honour a refusal as
                # the message path does: nothing is stored for a name that
                # cannot be claimed (one that would leave the mail folder).
                r = self._do_claim(to)
                if not r.get("ok"):
                    self.log("reply refused via", device, "for", _quoted(to), ":", r.get("err"))
                    return {"ok": False, "err": "cannot claim %s: %s" % (_quoted(to), r.get("err"))}
            self._fill_ask(corr, text, env.get("from"), to=to, via=device, display_from=proxy_name)
            # Pushed as well, as in _do_reply: a reply is never dropped.
            self._store(to, {"ts": time.time(), "msg_id": mid, "from": "",
                             "from_name": proxy_name, "via": device,
                             "text": text, "corr": corr})
            self._remember_dev_msg(device, mid)
            threading.Thread(target=self._safe_deliver, args=(to,), daemon=True).start()
            return {"ok": True, "ack": mid}
        if fleet:
            # Boundary rewrite (the token is a return address): an ask token
            # embeds the asker's DEVICE name, which means nothing here — the
            # valid route back is the arrival link's fleet petname.
            text = re.sub(
                r"(reply\s+[a-z0-9][a-z0-9._-]*)@[A-Za-z0-9._-]+~([0-9a-f]+)",
                r"\1@%s~\2" % fleet, text)
        self._ensure_proxy(proxy_name, device)
        with self.mu:
            ent = self.identities.get(to)
            tkind = ent.get("kind") if ent else None
        if tkind == "proxy":
            return {"ok": False,
                    "err": "%s is not local here (multi-hop not supported)" % to}
        if ent is None:
            if fleet:
                # No mailbox-creation oracle for foreigners: a granted name that
                # is not actually claimed here is treated as absent.
                return {"ok": False, "err": "unknown or ungranted"}
            r = self._do_claim(to)  # device link: local mail never bounces
            if not r.get("ok"):
                self.log("message refused via", device, "for", _quoted(to), ":", r.get("err"))
                return {"ok": False, "err": "cannot claim %s: %s" % (_quoted(to), r.get("err"))}
            self.log("auto-claimed", to, "for inbound mail via", device)
        entry = {"ts": time.time(), "msg_id": mid, "from": "",
                 "from_name": proxy_name, "via": device, "text": text}
        self._store(to, entry)
        if env.get("is_question") is not True:
            self._resolve_ask_natural(to, text, proxy_name, via=device)
        self._remember_dev_msg(device, mid)
        # Ack now (the message is durable); wake asynchronously — a slow local
        # session must not push the sender into ack-timeout retry churn.
        threading.Thread(target=self._safe_deliver, args=(to,), daemon=True).start()
        return {"ok": True, "ack": mid}

    @staticmethod
    def _seat_wrap(obj, name):
        """Mail rendered for a KEYBOARD surface: attribution up front, and —
        unless the ask machinery already embedded a reply token — the generic
        reply path, so any agent with a shell answers through the fabric
        natively (no screen-scraping, ever)."""
        frm = obj.get("from_name") or "unknown"
        text = obj.get("text") or ""
        out = "[com8 mail from @%s] %s" % (frm, text)
        if "communicate com8 reply" not in text:
            out += (' [reply by running: communicate com8 send %s '
                    '"<your reply>" --from %s]' % (frm, name))
        return out

    def _deliver_via_seat(self, name, ent, lines, cur, notice=None):
        """The mail↔seat last mile: type held mail into the identity's bound
        seat. Only an IDLE pane is typed into — a busy agent is never poked
        mid-stream; mail holds for the next tick. The cursor advances only
        after apparent composer clearance or a quarantine;
        `notice` is the push's, see `_count_delivered`. Caller holds the
        per-name deliver lock."""
        with self.mu:
            seat, guard = ent.get("seat"), ent.get("relay_pane")
            epochs = self.__dict__.setdefault("_relay_epochs", {})
        if (not re.fullmatch(r"%[0-9]+", str(seat)) or not isinstance(guard, dict)
                or guard.get("seat") != seat):
            return  # A legacy opt-in without a measured pane cannot authorize typing.

        def still_bound(*, reserve=False, during_send=False):
            with self.mu:
                epoch = epochs.get(name, 0)
                if (bool(epoch % 2) != during_send or self.identities.get(name) is not ent
                        or ent.get("kind") != "local"
                        or name in self.spawning or seat in self.retiring or ent.get("seat") != seat
                        or ent.get("seat_relay") is not True or ent.get("relay_pane") is not guard
                        or "adoption" in (ent.get("supervision") or {})):
                    return False
                # Odd while the keyboard result or cursor write is pending.
                # The counter belongs to the name across pane changes.
                if reserve:
                    epochs[name] = epoch + 1
                return True

        def relay_guard():
            return self._same_spawn_pane(guard) and still_bound(during_send=True)

        if not still_bound():
            return
        typed = 0
        for i in range(cur, len(lines)):
            obj = self._delivery_entry(lines[i])
            try:
                # A previous submit can change the foreground process or open
                # an approval prompt. Recheck the pane and binding after the
                # slow observations, without holding mu across tmux calls.
                drv = self._seat_drv()
                if (drv.state(seat) != "idle" or not drv.is_agent_seat(seat)
                        or not self._same_spawn_pane(guard) or not still_bound()):
                    return
                if self._needs_quarantine(obj):
                    if not self._quarantine_entry(name, i, lines[i], obj):
                        return
                    continue  # A native question is never a keyboard prompt.
                if not (obj.get("text") or "").strip():
                    self._count_delivered(name, i + 1, notice)
                    notice = None
                    continue
                message = self._seat_wrap(obj, name)
            except Exception as e:
                self.log("seat deliver to", name, "failed (hold):", e)
                break
            if not still_bound(reserve=True):
                return
            outcome = None
            try:
                # A daemon can exit between the literal, Enter and the
                # cursor write. Make restart safe before sending any input.
                try:
                    self._persist_identities()
                except OSError:
                    self.log("cannot save relay pause for", name, "- no input sent")
                    return
                if not still_bound(during_send=True):
                    return
                outcome = "unknown"
                try:
                    res = drv.send(seat, message, relay_guard=relay_guard)
                    # A legacy "sent" receipt is not evidence of a transition.
                    if (isinstance(res, dict) and res.get("screen_changed") is True
                            and com8_seat.submission_result(res).get("ok") is True):
                        # A failed cursor update after typing is also unsafe
                        # to repeat, even if the screen appeared clear.
                        self._count_delivered(name, i + 1, notice)
                        notice = None
                        typed += 1
                        outcome = "counted"
                    elif (isinstance(res, dict) and res.get("ok") is False
                          and not res.get("sent") and res.get("submission") != "unknown"):
                        self.log("seat refused input for", name, "- holding")
                        outcome = "refused"
                except com8_seat.SeatError as e:
                    # The driver reports post-staging uncertainty in-band.
                    self.log("seat refused input for", name, "- holding:", e)
                    outcome = "refused"
                except Exception as e:
                    self.log("keyboard send or cursor update failed for", name, type(e).__name__)
            finally:
                # A non-relay bind may have replaced this binding. Never
                # change the replacement, including on interruption.
                with self.mu:
                    current = (self.identities.get(name) is ent and ent.get("seat") == seat
                               and ent.get("relay_pane") is guard and ent.get("seat_relay") is True)
                    if current and outcome == "unknown":
                        ent.update(seat_relay=False, relay_pane=None)
                    epochs[name] += 1
            if not current:
                return
            if outcome == "unknown":
                self.log("seat submission unknown for", name, "- relay off, check unread mail before rebinding")
                return
            # Only a saved cursor or a refusal before typing permits
            # restoring the opt-in. A failed restore can leave restart paused.
            try:
                self._persist_identities()
            except OSError:
                self.log("cannot save restored relay for", name, "- check binding after restart")
                return
            if outcome == "refused":
                break
        if typed:
            self.log("typed", typed, "message(s) into seat", seat, "for", name)

    @staticmethod
    def _safe_sender(frm):
        """Sender names cross the link trust boundary attacker-controlled
        and historically unvalidated (the recipient is checked; the sender
        was not). A name that conforms to the identity grammar passes
        verbatim; anything else — attacker-length strings, quote-breaking
        junk, absence — normalizes to "unknown" so it can never distort
        rendered attribution downstream."""
        if isinstance(frm, str) and Com8._NAME_RE.match(frm):
            return frm
        return "unknown"

    def _safe_deliver(self, name):
        try:
            self._deliver_pending(name)
        except Exception as e:
            self.log("wake failed:", name, e)

    def _queue_out(self, device, env):
        d = self.path("out", device)
        os.makedirs(d, exist_ok=True)
        fn = "%016d-%s.json" % (int(env.get("ts", time.time()) * 1000), env["msg_id"])
        _atomic_write(os.path.join(d, fn), json.dumps(env))
        self.out_ev.set()

    def _link_endpoint(self, device):
        with self.mu:
            ent = self.links.get(device) or {}
        if ent.get("sock"):
            return ent["sock"]
        return self._ensure_ssh(device)

    def _do_link_check(self, device):
        """Prove a link works, with a number: one synchronous ping envelope,
        wall-clock measured. An old far daemon rejects the ping kind — that is
        still a MEASURED transport (the refusal travelled the wire), reported
        honestly as legacy_peer instead of failure."""
        with self.mu:
            known = device in self.links
        if not known:
            return {"ok": False, "err": "device not linked: %s" % device}
        env = {"v": 1, "kind": "ping", "msg_id": os.urandom(8).hex(),
               "ts": time.time()}
        try:
            endpoint = self._link_endpoint(device)
        except Exception as e:
            return {"ok": False, "err": "transport: %s" % e}
        # Clock starts AFTER the endpoint exists: _ensure_ssh can poll a cold
        # tunnel up for seconds, and that is setup cost, not round-trip time.
        t0 = time.time()
        try:
            resp = self._send_envelope_result(endpoint, env, timeout=10.0)
        except Exception as e:
            return {"ok": False, "err": "transport: %s" % e}
        rtt = int((time.time() - t0) * 1000)
        if resp.get("ok") and resp.get("pong"):
            return {"ok": True, "device": device, "rtt_ms": rtt,
                    "transport": "up",
                    "far_device": resp.get("device"),
                    "far_version": resp.get("version"),
                    "far_user": resp.get("user")}
        # ONLY the exact pre-ping refusal means an old kernel — a pre-ping
        # daemon rejects an unknown envelope kind with "bad envelope". Any
        # other ok:false is a real far-side error the transport carried back;
        # report it, don't tell the user to run a pointless upgrade.
        if not resp.get("ok") and resp.get("err") == "bad envelope":
            return {"ok": True, "device": device, "rtt_ms": rtt,
                    "transport": "up", "legacy_peer": True}
        if not resp.get("ok"):
            return {"ok": False, "device": device, "rtt_ms": rtt,
                    "transport": "up", "err": resp.get("err") or "far error"}
        return {"ok": False, "err": "unexpected ack: %r" % resp}

    def _send_envelope_result(self, endpoint, env, timeout=10.0):
        """Send an envelope and return the FULL ack dict (for synchronous
        request/response like seat ops, where the ack carries the result)."""
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect(endpoint)
            s.sendall((json.dumps(env) + "\n").encode("utf-8"))
            raw = cc_peer._read_line(s, timeout=timeout)
        finally:
            try:
                s.close()
            except OSError:
                pass
        line = raw.split(b"\n", 1)[0].strip()
        if not line:
            raise OSError("no ack")
        if env.get("kind") == "seat" and env.get("sub") == "send":
            return _decode_seat_reply(line)
        return json.loads(line.decode("utf-8", "replace"))

    def _send_envelope(self, endpoint, env):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(5)
        try:
            s.connect(endpoint)
            s.sendall((json.dumps(env) + "\n").encode("utf-8"))
            raw = cc_peer._read_line(s, timeout=5.0)
        finally:
            try:
                s.close()
            except OSError:
                pass
        line = raw.split(b"\n", 1)[0].strip()
        if not line:
            raise OSError("no ack")
        resp = json.loads(line.decode("utf-8", "replace"))
        if resp.get("ok") and resp.get("ack") == env["msg_id"]:
            return
        if resp.get("ok") is False and resp.get("err"):
            raise NegativeAck(resp["err"])   # deterministic refusal: dead-letter
        raise OSError("bad ack: %r" % (resp,))

    def outbound_loop(self):
        """Drain out/<device>/ queues in order; ack-then-delete; exponential
        backoff per device on failure. Independent of everything inbound."""
        while not self.stop_ev.is_set():
            self.out_ev.wait(1.0)
            self.out_ev.clear()
            if self.stop_ev.is_set():
                return
            with self.mu:
                devices = list(self.links)
            now = time.time()
            for dev in devices:
                st = self.link_state.setdefault(dev, {})
                if now < st.get("backoff_until", 0):
                    continue
                qdir = self.path("out", dev)
                try:
                    files = sorted(f for f in os.listdir(qdir)
                                   if f.endswith(".json")
                                   and os.path.isfile(os.path.join(qdir, f)))
                except OSError:
                    continue
                if not files:
                    continue
                try:
                    endpoint = self._link_endpoint(dev)
                except (OSError, ValueError) as e:
                    st["backoff_s"] = (1 if not st.get("backoff_s")
                                       else min(st["backoff_s"] * 2, 30))
                    st["backoff_until"] = time.time() + st["backoff_s"]
                    st["last_err"] = str(e)
                    self.log("link", dev, "dial failed (backoff %ss):"
                             % st["backoff_s"], e)
                    continue
                if not endpoint:
                    st["last_err"] = "no transport"
                    continue
                sent = 0
                for fn in files:
                    fp = os.path.join(qdir, fn)
                    env = _read_json(fp, None)
                    if not isinstance(env, dict) or not env.get("msg_id"):
                        try:
                            os.unlink(fp)
                        except OSError:
                            pass
                        continue
                    try:
                        self._send_envelope(endpoint, env)
                    except NegativeAck as e:
                        # A refusal is final: dead-letter and KEEP DRAINING —
                        # one poison envelope must never wedge the queue.
                        dead = os.path.join(qdir, "dead")
                        os.makedirs(dead, exist_ok=True)
                        try:
                            os.replace(fp, os.path.join(dead, fn))
                        except OSError:
                            pass
                        self.log("link", dev, "dead-lettered", fn, "—", _shown(str(e), 500))
                        continue
                    except (OSError, ValueError) as e:
                        st["backoff_s"] = (1 if not st.get("backoff_s")
                                           else min(st["backoff_s"] * 2, 30))
                        st["backoff_until"] = time.time() + st["backoff_s"]
                        st["last_err"] = str(e)
                        self.log("link", dev, "send failed (backoff %ss):"
                                 % st["backoff_s"], e)
                        break
                    try:
                        os.unlink(fp)
                    except OSError:
                        pass
                    sent += 1
                if sent:
                    st["backoff_s"] = 0
                    st["backoff_until"] = 0
                    st["last_ok"] = time.time()
                    st["last_err"] = None
                    self.log("link", dev, "delivered", sent, "envelope(s)")

    # -- status --
    def build_status(self, fresh_probe=True):
        socks = {}
        own = {"com8.sock": self.path("com8.sock")}
        with self.mu:
            for name, ent in self.identities.items():
                own["com8-%s.sock" % name] = ent["sock"]
        smap = self._scan_sidecars()
        with self.mu:
            items = [(n, e["sock"], e["claimed_at"], e.get("kind", "local"),
                      e.get("home"), e.get("seat"), e.get("boxed", False))
                     for n, e in self.identities.items()]
            relays = {n: e.get("seat_relay") is True for n, e in self.identities.items() if e.get("seat")}
        # Every socket this status has to measure, asked about side by side: a
        # live one costs a probe its whole wait, and one after another that
        # was a third of a second for each identity. What is measured is what
        # was measured before: this daemon's own sockets, a boxed agent's
        # published socket, the session a name resolves to, and every session
        # of a name that has more than one.
        # A name no live session carries natively is routed to the session its
        # claim bound, when that one is live: it is measured as well.
        binds = {}
        for n, sockp, claimed, kind, home, seat, boxed in items:
            with self.mu:
                b = (self.identities.get(n) or {}).get("session")
            if kind == "proxy" or boxed or not b:
                continue
            bstate, brec = self._binding_state(b)
            if bstate == "ended":
                self._end_binding(n, b, "its session is gone")
            else:
                binds[n] = (b, bstate, brec)
        wanted = list(own.values()) if fresh_probe else []
        for n, sockp, claimed, kind, home, seat, boxed in items:
            if kind == "proxy":
                continue
            cands = smap.get(n) or []
            if boxed:
                wanted.append(sockp)
            elif len(cands) > 1 or (cands and fresh_probe):
                wanted.extend(d.get("messagingSocketPath") or "" for d in cands)
            if fresh_probe and n in binds and binds[n][1] == "live":
                wanted.append(binds[n][2]["messagingSocketPath"])
        measured = probe_many(wanted)
        for label, p in own.items():
            st = measured[p] if fresh_probe else "unknown"
            socks[label] = {"path": p, "state": st, "provenance": "probed",
                            "ts": time.time()}
        idents = {}
        for n, sockp, claimed, kind, home, seat, boxed in items:
            if kind == "proxy":
                idents[n] = {"kind": "proxy", "home": home, "sock": sockp,
                             "claimed_at": claimed}
                continue
            if boxed:
                # A boxed agent's liveness is the published socket, measured.
                alive = measured[sockp] == "live"
                with self.mail_mu:
                    count = len(self._inbox_lines(n))
                    cur = self._read_cursor(n)
                idents[n] = {
                    "kind": "local", "sock": sockp, "claimed_at": claimed,
                    "boxed": True,
                    "route": {"state": "live" if alive else "stored",
                              "provenance": "boxed-probed", "session": None},
                    "inbox": {"count": count, "undelivered": max(0, count - cur)},
                    "seat": seat,
                    "surface": self._measure_surface(seat),
                }
                continue
            cands = smap.get(n) or []
            # As `_route`: a genuine native session, then the bound one, then a plant.
            genuine, planted = self._native_split(cands)
            sess = self._choose_session(genuine, measured)
            bind = binds.get(n)
            if not sess and bind and bind[1] == "live":
                sess = dict(bind[2], bound=True)
            if not sess:
                sess = self._choose_session(planted, measured)
            adoption = self._adoption_for(n)
            if adoption is not None:
                sess = self._adopted_session(adoption, cands)
            if sess and fresh_probe:
                alive = measured[sess["messagingSocketPath"]] == "live"
                state, prov = ("live", "probed") if alive else ("stored", "probed")
            elif sess:
                state, prov = "live", "reported"
            else:
                # Absence measured from sidecars + pid liveness, not a socket probe.
                state, prov = "stored", "reported"
            with self.mail_mu:
                count = len(self._inbox_lines(n))
                cur = self._read_cursor(n)
            idents[n] = {
                "kind": "local", "sock": sockp, "claimed_at": claimed,
                "route": {"state": state, "provenance": prov,
                          "ambiguous": len(cands) > 1,
                          "session": ({"pid": sess.get("pid"),
                                       "socket": sess.get("messagingSocketPath"),
                                       "kind": sess.get("kind"),
                                       "startedAt": sess.get("startedAt"),
                                       "bound": bool(sess.get("bound"))}
                                      if sess else None)},
                "inbox": {"count": count, "undelivered": max(0, count - cur)},
                "seat": seat,
                **({"seat_relay": relays[n]} if seat else {}),
                "surface": self._measure_surface(seat),
                # The session that claimed this name for itself, if any: live,
                # elsewhere (it shows another conversation) or away (its record
                # or socket cannot be read now). A natively named live session
                # still comes first.
                "bound_session": ({"pid": bind[0].get("pid"),
                                   "sessionId": bind[0].get("sessionId"),
                                   "state": bind[1]} if bind else None),
            }
        with self.mu:
            linkents = {d: dict(e) for d, e in self.links.items()}
        links = {}
        for d, e in linkents.items():
            lst = self.link_state.get(d, {})
            qdir = self.path("out", d)
            try:
                q = len([f for f in os.listdir(qdir)
                         if f.endswith(".json")
                         and os.path.isfile(os.path.join(qdir, f))])
            except OSError:
                q = 0
            try:
                dead = len(os.listdir(os.path.join(qdir, "dead")))
            except OSError:
                dead = 0
            links[d] = {"endpoint": e.get("sock") or e.get("addr"),
                        "addr": e.get("addr"), "kind": e.get("kind", "device"),
                        "allow_seats": e.get("allow_seats", False),
                        "queue": q, "dead": dead, "last_ok": lst.get("last_ok"),
                        "last_err": lst.get("last_err"),
                        "in_sock": self.link_in_sock(d)}
        with self.mu:
            u = self.user
        return {"ok": True,
                "self": {"device": self.device, "device_source": self.device_source,
                         "pid": self.pid,
                         "user": ({"handle": u.get("handle"),
                                   "display": u.get("display")} if u else None),
                         "version": COM8_VERSION,
                         "source_file": COM8_SOURCE_FILE,
                         "release": COM8_RELEASE.get("version"),
                         "source_commit": (COM8_RELEASE.get("source") or {}).get("commit"),
                         "state_root": self.root, "sock_dir": self.sockdir,
                         "sock_dir_source": self.sockdir_source,
                         "name_room": self.name_room(),
                         "socks": socks},
                "identities": idents,
                # Names kept on file that this daemon could not restore: they
                # are not answering, and say why (release or rename them).
                "parked": {n: {"kind": (e or {}).get("kind", "local"),
                               "err": self._parked_why.get(n) or "could not be restored"}
                           for n, e in dict(self._parked_idents).items()},
                "links": links,
                "ts": time.time()}

    def write_routes(self):
        try:
            _atomic_write(self.path("routes.json"),
                          json.dumps(self.build_status(fresh_probe=True), indent=1))
        except Exception as e:
            self.log("routes.json write failed:", e)

    # -- control ops --
    def op(self, req):
        op = req.get("op")
        if op == "status":
            return self.build_status()
        if op == "agents":
            return self._do_agents()
        if op == "inbox":
            return self._do_inbox(req.get("name", ""),
                                  tail=int(req.get("tail") or 50),
                                  after_msg_id=req.get("after_msg_id"))
        if op == "wait":
            return self._do_wait(req.get("name", ""),
                                 float(req.get("timeout") or 60),
                                 after_msg_id=req.get("after_msg_id"))
        if op == "claim" and req.get("mcp_session") is not None:
            return self._do_claim_for_session(req.get("name", ""), req.get("mcp_session"),
                                              boxed=bool(req.get("boxed")),
                                              cwd=req.get("cwd"),
                                              worktree=bool(req.get("worktree")))
        if op == "claim":
            return self._do_claim(req.get("name", ""),
                                  boxed=bool(req.get("boxed")),
                                  cwd=req.get("cwd"),
                                  worktree=bool(req.get("worktree")),
                                  short_ok=False)
        if op == "release":
            return self._do_release(req.get("name", ""))
        if op == "describe":
            return self._do_describe(req.get("name", ""), what=req.get("what"),
                                     ask_me_for=req.get("ask_me_for"))
        if op == "send":
            return self._do_send(req.get("to", ""), req.get("text", ""),
                                 req.get("from") or "cli")
        if op in ("ask", "ask-strict"):
            return self._do_ask(req.get("to", ""), req.get("text", ""),
                                req.get("from") or "asker",
                                req.get("timeout", 240), strict=op == "ask-strict")
        if op == "reply":
            return self._do_reply(req.get("token", ""), req.get("text", ""),
                                  req.get("from") or "")
        if op == "group":
            return self._do_group(req.get("names") or [], req.get("text", ""),
                                  req.get("from") or "cli")
        if op == "notify":
            return self._do_notify(req.get("reason", ""), req.get("from") or "")
        if op == "seat":
            return self._do_seat(req.get("sub", ""), req)
        # Older daemons reject the verified operations instead of typing into
        # a prompt. Older clients can still request observation via adopt.
        if op == "spawn-recheck":
            return self._recheck_claude(req.get("name", ""))
        if op in ("spawn-verified", "fan-verified", "consult-verified"):
            op = op.split("-", 1)[0]
            req = dict(req, adopt=True)
        if op == "spawn":
            return self._do_spawn(req.get("name", ""), req.get("cmd", ""),
                                  name_arg=req.get("name_arg"),
                                  cwd=req.get("cwd"),
                                  adopt=bool(req.get("adopt")),
                                  cli=req.get("cli"),
                                  worktree=bool(req.get("worktree")))
        if op in ("restart", "restart-guarded"):
            return self._do_restart(req.get("name", ""))
        if op == "fan":
            return self._do_fan(int(req.get("n") or 1), req.get("cmd", ""),
                                req.get("prefix") or "worker", cwd=req.get("cwd"),
                                cli=req.get("cli"), name_arg=req.get("name_arg"), adopt=bool(req.get("adopt")))
        if op in ("consult-claude", "consult-codex"):
            provider = op.split("-", 1)[1]
            if req.get("cli") != provider:
                return {"ok": False, "err": "consultant provider mismatch"}
            req = dict(req, adopt=provider == "claude")
            op = "consult"
        if op == "consult":
            return self._do_consult(req.get("name", ""), req.get("cmd", ""),
                                    req.get("text", ""),
                                    float(req.get("timeout") or 120), builtin=bool(req.get("builtin")),
                                    cli=req.get("cli"), name_arg=req.get("name_arg"), adopt=bool(req.get("adopt")))
        if op == "link-check":
            return self._do_link_check(req.get("device", ""))
        if op == "link":
            return self._do_link(req.get("device", ""), addr=req.get("addr"),
                                 sock=req.get("sock"),
                                 print_cmd=bool(req.get("print_cmd")),
                                 allow_seats=req.get("allow_seats"),
                                 fleet=bool(req.get("fleet")),
                                 remote_in=req.get("remote_in"),
                                 identity_file=req.get("identity_file"),
                                 key_fp=req.get("key_fp"),
                                 handle=req.get("handle"),
                                 card_v=req.get("card_v"),
                                 repoint=bool(req.get("repoint")))
        if op == "move":
            # The MCP face can't shell out, so the daemon runs the SAME shared
            # orchestration, dispatching its own ops instead of socket calls.
            return _move_run(self.op, req.get("name", ""), req.get("device", ""),
                             addr=req.get("addr"), as_name=req.get("as"),
                             spawn=bool(req.get("spawn")),
                             fork=bool(req.get("fork")),
                             dry=bool(req.get("dry_run")),
                             allow_missing_workspace=bool(
                                 req.get("allow_missing_workspace")))
        if op == "premove":
            return self._do_premove(req.get("name", ""))
        if op == "depart":
            return self._do_depart(req.get("name", ""), req.get("device", ""))
        if op == "arrive":
            return self._do_arrive(req.get("name", ""), req.get("staged", ""),
                                   req.get("cursor", 0))
        if op == "grant":
            return self._do_grant(req.get("fleet", ""), req.get("name", ""))
        if op == "revoke-grant":
            return self._do_revoke_grant(req.get("fleet", ""), req.get("name", ""))
        if op == "grants":
            now = time.time()
            with self.grants_mu:
                snap = {f: sorted(s) for f, s in self.grants.items()}
                auto = {f: {n: t for n, t in m.items() if t > now}
                        for f, m in self.grant_auto.items()}
            auto = {f: m for f, m in auto.items() if m}
            return {"ok": True, "grants": snap, "auto": auto}
        if op == "card":
            return self._do_card(signed=bool(req.get("signed")))
        if op == "user":
            return self._do_user()
        if op == "user-set":
            return self._do_user_set(req.get("handle", ""),
                                     display=req.get("display"),
                                     force=bool(req.get("force")),
                                     via=req.get("via") or "cli")
        if op == "unlink":
            return self._do_unlink(req.get("device", ""))
        if op == "stop":
            threading.Thread(target=self._delayed_stop, daemon=True).start()
            # The pid lets the caller wait for this process to exit: the reply
            # comes before the shutdown, which still holds the lock.
            return {"ok": True, "stopping": True, "pid": self.pid}
        return {"ok": False, "err": "unknown op: %r" % op}

    def _delayed_stop(self):
        time.sleep(0.2)  # let the stop reply flush to the client first
        self.stop_ev.set()  # the MAIN thread runs shutdown (no lock reentrancy)

    def control_server(self):
        srv = self.bind_unix(self.path("com8.sock"))
        while not self.stop_ev.is_set():
            try:
                conn, _ = srv.accept()
            except OSError:
                if self.stop_ev.is_set():
                    return
                continue
            threading.Thread(target=self._control_conn, args=(conn,), daemon=True).start()

    def _control_conn(self, conn):
        raw = cc_peer._read_line(conn, timeout=2.0)
        line = raw.split(b"\n", 1)[0].strip()
        if not line:
            try:
                conn.close()
            except OSError:
                pass
            return  # liveness probe
        try:
            req = json.loads(line.decode("utf-8", "replace"))
        except Exception:
            req = {}
        # Control-plane gate. Once any fleet (cross-operator) link exists, a
        # forward-only peer could reach com8.sock by forwarding to it — so
        # control ops must present the control token, a file they cannot read
        # (the forward-only key forbids exec/read). Local/device-only use keeps
        # the 0700 dir as the only guard (no token needed).
        if self._needs_token() and req.get("op") is not None:
            # Once a fleet link exists, EVERY control op needs the token —
            # including status, which returns the full roster + link topology
            # (a name-enumeration oracle that would defeat the fleet path's
            # deliberate "unknown or ungranted" masking). Local + MCP callers
            # attach `auth` from control.token automatically. A bare liveness
            # probe (empty line, op=None) is the only exemption.
            if req.get("auth") != self.control_token:
                resp = {"ok": False, "err": "control token required (fleet link active)"}
                try:
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                    conn.close()
                except OSError:
                    pass
                return
        if req.get("op") == "wait" and req.get("unread", False) is not False:
            # A pull writes its own answer and reads its caller's
            # acknowledgement: what it hands over counts as delivered only
            # then. Anything but true or false is refused there, not guessed at.
            try:
                self._serve_pull(conn, req, raw.partition(b"\n")[2])
            except Exception as e:
                self.log("pull failed:", repr(req)[:200], e)
            try:
                conn.close()
            except OSError:
                pass
            return
        try:
            resp = self.op(req)
        except Exception as e:
            self.log("op failed:", repr(req)[:200], e)
            resp = {"ok": False, "err": str(e)}
        try:
            conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
        except OSError:
            pass
        try:
            conn.close()
        except OSError:
            pass

    # -- tick loop --
    def tick_loop(self):
        last_probe = 0.0
        while not self.stop_ev.wait(self.tick_s):
            try:
                self.reconcile()
            except Exception as e:
                self.log("reconcile failed:", e)
            now = time.time()
            if now - last_probe >= self.probe_s:
                last_probe = now
                self.write_routes()

    def reconcile(self):
        """The store→wake heart, every tick: for each claimed identity, if a
        REAL session owns the name, step aside (unplant, so local discovery
        resolves to the session) and drain held mail into it; if none does,
        keep our sweep-proof sidecar planted and hold mail durably."""
        smap = self._scan_sidecars()
        with self.mu:
            names = list(self.identities)
            socks = {n: self.identities[n]["sock"] for n in names}
            kinds = {n: self.identities[n].get("kind", "local") for n in names}
        with self.mu:
            boxed = {n: self.identities[n].get("boxed", False) for n in names}
        for name in names:
            if boxed.get(name):
                # A boxed identity's socket belongs to the CONTAINER's vsock
                # forwarder — never rebind it. Deliver held mail whenever the
                # published socket answers (the box's store→wake).
                with self.mail_mu:
                    undeliv = len(self._inbox_lines(name)) > self._read_cursor(name)
                if undeliv and probe(socks[name]) == "live":
                    threading.Thread(target=self._safe_deliver, args=(name,),
                                     daemon=True).start()
                continue
            # Self-heal: a lost socket file means our published address is a
            # lie; re-bind before anything else (self-probe discipline).
            if not os.path.exists(socks[name]):
                self.log("identity socket lost, re-binding:", name)
                try:
                    self._rebind(name)
                except Exception as e:
                    self.log("rebind failed:", name, e)
            if kinds[name] == "proxy":
                # Proxies have no local mailbox to drain and no session to
                # defer to — they just stay listed and route outward.
                try:
                    self._plant(name)
                except Exception as e:
                    self.log("plant failed:", name, e)
                continue
            sess, how = self._route(name, smap)
            if how == "native":
                self._unplant(name)
                try:
                    self._deliver_pending(name, sess)
                except Exception as e:
                    self.log("drain failed:", name, e)
            elif how == "bound":
                # The session that claimed the name carries another name
                # natively, so our sidecar stays: native discovery keeps
                # resolving the name to our socket, which stores and pushes.
                try:
                    self._plant(name)
                except Exception as e:
                    self.log("plant failed:", name, e)
                try:
                    self._deliver_pending(name, sess)
                except Exception as e:
                    self.log("drain failed:", name, e)
            else:
                if (self.identities.get(name) or {}).get("seat"):
                    # No live session — but a bound seat can still take the
                    # keyboard. Backgrounded: the relay makes multi-second tmux
                    # calls, and reconcile()'s per-name loop must not block on
                    # one wedged pane (the per-name deliver lock still
                    # serializes drains for this name).
                    threading.Thread(target=self._safe_deliver,
                                     args=(name,), daemon=True).start()
                try:
                    self._plant(name)
                except Exception as e:
                    self.log("plant failed:", name, e)

    # -- lifecycle --
    def _on_signal(self, *_a):
        self.stop_ev.set()

    def shutdown(self, *_a):
        self.stop_ev.set()
        paths = [self.path("com8.sock")]
        with self.mu:
            names = list(self.identities)
            for ent in self.identities.values():
                paths.append(ent["sock"])
        for d, srv in list(self.link_in.items()):
            try:
                srv.close()
            except OSError:
                pass
            paths.append(self.link_in_sock(d))
        for d, proc in list(self.ssh_procs.items()):
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
            paths.append(self.path("links", d + ".sock"))
        for n in names:
            self._unplant(n)
        for p in paths:
            try:
                os.unlink(p)
            except OSError:
                pass
        for p in (self.path("daemon.pid"),):
            try:
                os.unlink(p)
            except OSError:
                pass
        try:
            os.rmdir(self.path("daemon.lock"))
        except OSError:
            pass
        self.log("com8 stopped")
        os._exit(0)

    def run(self):
        self.setup_dirs()
        self.acquire_singleton()
        # Handlers only set the event: shutdown() takes locks the interrupted
        # main thread may already hold (a handler calling it would deadlock).
        signal.signal(signal.SIGTERM, self._on_signal)
        signal.signal(signal.SIGINT, self._on_signal)
        self.log("com8 starting: device=%s (%s) pid=%d root=%s sockdir=%s (%s)"
                 % (self.device, self.device_source, self.pid, self.root, self.sockdir,
                    self.sockdir_source))
        if not _CLAUDE_ADDRESS_RE.match(self.sockdir):
            self.log("warning: Claude Code refuses a reply address with characters other than "
                     "letters, digits and %:_/.- — sessions may not answer names planted in",
                     self.sockdir, "; set COM8_SOCK_DIR to a plain path")
        # Saved once the singleton is ours: a daemon that loses the race must
        # not write, and the next start without COM8_SELF keeps this name.
        try:
            save_device(self.root, self.device, self.device_source)
        except OSError as e:
            self.log("device name not saved:", e)
        self.user = load_user(self.root)
        if self.user:
            self.log("user: @%s" % self.user.get("handle"))
        else:
            self.log("user: unclaimed (run `communicate com8 init` to claim a handle)")
        self.control_token = self._ensure_control_token()
        self._load_grants()
        # A successful control/status reply is the CLI startup boundary.
        # Publishing it during restore lets an immediate claim persist a
        # partial identity map and erase records the loader has not read yet.
        self._load_identities()
        self._load_links()
        threading.Thread(target=self.control_server, daemon=True).start()
        threading.Thread(target=self.outbound_loop, daemon=True).start()
        self.write_routes()
        self.tick_loop()
        self.shutdown()


# ---- CLI client ("call") -------------------------------------------------------

def _encode_card(card):
    import base64
    return base64.b64encode(json.dumps(card).encode()).decode()


def _decode_card(blob):
    import base64
    return json.loads(base64.b64decode(blob.encode()))


def _authkeys_path():
    return os.path.join(os.path.expanduser("~"), ".ssh", "authorized_keys")


_PUBKEY_RE = re.compile(
    r"^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp256|ecdsa-sha2-nistp384|"
    r"ecdsa-sha2-nistp521|sk-ssh-ed25519@openssh\.com) "
    r"[A-Za-z0-9+/]+={0,3}( [^\r\n]*)?\Z")  # \Z: `$` would pass a trailing newline
_IP_RE = re.compile(r"^[0-9a-fA-F:.]{3,45}\Z")  # \Z: `$` would pass a trailing newline


# Text written on another machine is shown only through com8_text: _shown for
# a one-line value, _shown_body / _framed for a message body or a screen.
_shown = com8_text.shown
_escaped = com8_text.escaped
_quoted = com8_text.quoted
_shown_body = com8_text.shown_body
_framed = com8_text.framed


def _err_text(r, default="failed"):
    """A daemon's error for the terminal, at every CLI print of one. It can
    carry another machine's words (a send or reply relayed to a far daemon, a
    link, a seat), so it is one line through _shown: a trailing line break is
    dropped, and no control character and no line break of its own reach the
    screen. A link's re-point and re-key refusals are shown whole: they hold a
    command to paste and up to three addresses, and their last sentence is the
    advice the refusal exists for. Their cap is only for pathological input."""
    err = r.get("err") or default
    if isinstance(err, str):
        err = err.rstrip("\n")
    return _shown(err, 1500 if r.get("refused") in ("repoint", "rekey") else 500)


_SSH_ADDR_CHARS = re.compile(r"[A-Za-z0-9_.@:%+/\[\]-]{1,255}\Z")


def _ssh_addr_error(addr):
    """Why `addr` is unsafe to hand ssh, scp or rsync as a destination, or
    None when it is safe. The one check at every point an address enters COM8:
    a link request or a stored link record (the daemon), pair, adopt, move,
    and a peer's card.

    A link (and so a card) takes OpenSSH's own forms, since only ssh dials
    it: [user@]host (a name, a Host alias, an IPv4 or IPv6 literal, with an
    optional %zone) and ssh://[user@]host[:port]. ssh does not read a plain
    `user@host:port` as a port; that form fails at ssh exactly as it always
    did. pair, adopt and move also copy files, with scp or rsync, which read
    `host:path`: they take only a plain user@host (_plain_addr_error), and an
    IP literal, a port or an ssh:// address needs a Host alias there.

    ssh reads an argument that begins with '-' as an OPTION: -oProxyCommand=…
    would run a command from this unsandboxed process. Every call site also
    puts `--` before the address, but rsync hands `user@host:path` to ssh as
    `-l user host`, so neither the address nor its user or host part may begin
    with '-'. Whitespace and control characters never occur in a host name;
    in an argv, a log line or a remote shell command they only smuggle. ssh
    percent-decodes the user of an ssh:// address, which would get past every
    check here, so an ssh:// address may not contain '%' at all (a %zone needs
    the plain form)."""
    if not isinstance(addr, str):
        return "address is not text"
    if not addr:
        return "address is empty"
    if addr.startswith("-"):
        return "address %s starts with '-'; ssh would read it as an option" % _quoted(addr)
    if any(c.isspace() for c in addr):
        return "address %s contains whitespace" % _quoted(addr)
    if any(ord(c) < 32 or 127 <= ord(c) < 160 for c in addr):
        return "address %s contains a control character" % _quoted(addr)
    uri = addr[:6].lower() == "ssh://"
    if uri and "%" in addr:
        return ("address %s is an ssh:// address with '%%': ssh decodes "
                "%%-escapes in it, so write the user and host plainly" % _quoted(addr))
    rest = addr[6:] if uri else addr
    user, at, host = rest.rpartition("@")
    if at and not user:
        return "address %s has an empty user name" % _quoted(addr)
    if user.startswith("-"):
        return ("address %s has a user name that starts with '-'; ssh would "
                "read it as an option" % _quoted(addr))
    if not host:
        return "address %s has no host" % _quoted(addr)
    if host.startswith("-"):
        return ("address %s has a host that starts with '-'; ssh would read "
                "it as an option" % _quoted(addr))
    if not _SSH_ADDR_CHARS.match(addr):
        return ("address %s is not [user@]host: use letters, digits and "
                ". _ - @ : %% + / [ ] only (at most 255)" % _quoted(addr))
    return None


def _valid_ssh_addr(addr):
    """True when `addr` is safe to pass to ssh as a destination (see
    _ssh_addr_error for the rules and the reasons)."""
    return _ssh_addr_error(addr) is None


def _card_fp(pubkey):
    """The fingerprint of the card's OWN key material — the only fingerprint
    that may ever be displayed or pinned. The card's `fingerprint` field is
    peer-writable prose; pinning it would let a forged card carry a victim's
    real fingerprint over an attacker's key."""
    import tempfile
    if not _PUBKEY_RE.match((pubkey or "").strip()):
        return None
    with tempfile.TemporaryDirectory() as td:
        pk = os.path.join(td, "k.pub")
        with open(pk, "w") as f:
            f.write(pubkey.strip() + "\n")
        try:
            r = subprocess.run(["ssh-keygen", "-lf", pk],
                               capture_output=True, text=True, timeout=5)
            return r.stdout.split()[1] if r.returncode == 0 and r.stdout else None
        except (OSError, subprocess.TimeoutExpired, IndexError):
            return None


def _verify_card_v2(card):
    """Verify a signed (v>=2) card: signature over the canonical sig-less
    bytes, checked against the card's own pubkey. Returns (ok, fp, err) with
    fp RECOMPUTED from the key material."""
    import tempfile
    sig = card.get("sig") or ""
    pub = (card.get("pubkey") or "").strip()
    if not sig:
        return False, None, "card is unsigned"
    if not _PUBKEY_RE.match(pub):
        return False, None, "card pubkey is not a single well-formed ssh key"
    body = {k: v for k, v in card.items() if k != "sig"}
    payload = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    try:
        with tempfile.TemporaryDirectory() as td:
            pf = os.path.join(td, "payload")
            sf = os.path.join(td, "payload.sig")
            al = os.path.join(td, "allowed")
            with open(pf, "wb") as f:
                f.write(payload)
            with open(sf, "w") as f:
                f.write(sig)
            with open(al, "w") as f:
                f.write("com8 %s\n" % pub)
            with open(pf, "rb") as fin:
                r = subprocess.run(["ssh-keygen", "-Y", "verify", "-f", al,
                                    "-I", "com8", "-n", "com8-card", "-s", sf],
                                   stdin=fin, capture_output=True, text=True,
                                   timeout=10)
        if r.returncode != 0:
            return False, None, "signature does not verify"
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, None, "verify: %s" % e
    fp = _card_fp(pub)
    if not fp:
        return False, None, "cannot fingerprint the card key"
    return True, fp, None


def _card_signature_fp(card, v, allow_unsigned, noun="card"):
    """The one signature gate for a peer's card, shared by `connect` and
    `federate accept`. Returns (fp, None) with fp RECOMPUTED from the card's
    own key, or (None, refusal). A v2 card must verify; a v1 card is refused
    unless the human passed --allow-unsigned, and then a warning is printed.

    What it proves: a v2 card is signed by the key it carries, so a valid
    signature shows its fields (handle, device, addr, inbound path) were not
    changed after signing. It does NOT show who made the card: anyone can
    mint a key and sign a card with it. Only the fingerprint, confirmed with
    the person out of band, ties the key to them."""
    if v >= 2:
        okv, fp, err = _verify_card_v2(card)
        if not okv:
            return None, "refusing %s: %s" % (noun, err)
        return fp, None
    if not allow_unsigned:
        return None, ("refusing an UNSIGNED (v1) card — nothing shows its fields "
                      "came from the holder of its key.\nIf you trust the channel "
                      "it came over, re-run with --allow-unsigned.")
    fp = _card_fp(card.get("pubkey"))
    if not fp:
        return None, "refusing card: cannot fingerprint its key"
    sys.stderr.write("WARNING: unsigned v1 card accepted on your explicit "
                     "--allow-unsigned; the fingerprint below was recomputed "
                     "from its key.\n")
    return fp, None


def _has_control(text):
    return any(ord(c) < 32 or 127 <= ord(c) < 160 for c in text)


def _card_fields_error(card, addr="required"):
    """Every peer-written card field that a key install or a link will use,
    checked together, so connect and federate accept refuse a bad card
    BEFORE anything (authorized_keys included) is written, and never with a
    traceback. `addr` is "required", "optional" (accept: a card without one
    still links, inbound only) or "skip" (connect --direct). Returns None or
    the refusal."""
    if addr == "required" or (addr == "optional" and card.get("addr") not in (None, "")):
        bad = _ssh_addr_error(card.get("addr"))
        if bad:
            return "refusing card: %s" % bad
    idir = card.get("inbound_dir")
    if not isinstance(idir, str) or not idir:
        return "refusing card: its inbound_dir is missing or not text"
    if _has_control(idir):
        return "refusing card: its inbound_dir contains a control character"
    if not idir.startswith("/"):
        return "refusing card: its inbound_dir %s is not an absolute path" % _quoted(idir)
    pub = card.get("pubkey")
    if pub is not None and (not isinstance(pub, str) or not _PUBKEY_RE.match(pub)):
        return "refusing card: its pubkey is not a single well-formed ssh key"
    ip = card.get("tailscale_ip")
    if ip not in (None, "") and (not isinstance(ip, str) or not _IP_RE.match(ip)):
        return "refusing card: its tailscale_ip is not an IP"
    for name in ("fleet", "user", "device", "fingerprint"):
        value = card.get(name)
        if value is not None and not isinstance(value, str):
            return "refusing card: its %s is not text" % name
        if value and _has_control(value):
            return "refusing card: its %s contains a control character" % name
    if card.get("sig") is not None and not isinstance(card.get("sig"), str):
        return "refusing card: its sig is not text"  # armored text: lines are expected
    return None


def _card_version(card):
    """A card's version as an int (absent or 0 means 1), or None when it is
    anything but a JSON integer: `int("2\n")` would quietly read 2."""
    v = card.get("v")
    if v in (None, 0):
        return 1
    if isinstance(v, bool) or not isinstance(v, int):
        return None
    return v


def _fleet_petname_error(name, fp, mine):
    """May `name` become, or stay, a fleet link pinned to key `fp`? The one
    guard connect and federate accept share (`mine` is this device's own
    card). A petname is never one of this user's own names; never shadows a
    device link, which would turn the route to your own device into a route
    to a stranger's host; and never moves to a different key without
    `federate revoke` first. Returns (refusal or None, already linked)."""
    if name in [n for n in (mine.get("user"), mine.get("fleet")) if n]:
        return "refusing: @%s is YOUR OWN handle" % name, False
    if name == mine.get("device"):
        return "refusing: %s is one of your device names" % name, False
    links = _read_json(os.path.join(state_root(), "links.json"), {})
    prior = links.get(name) if isinstance(links, dict) else None
    if not isinstance(prior, dict) or not prior:
        return None, False
    if prior.get("kind") != "fleet":
        return ("refusing: %r is already a device link here — a handle may not "
                "shadow a device (collision)" % name), False
    if prior.get("key_fp") and prior["key_fp"] != fp:
        return ("refusing: @%s is already bound to a different key (%s).\n"
                "A re-key never happens silently — if this is real, `com8 "
                "federate revoke %s` first, and re-confirm out of band."
                % (name, prior["key_fp"], name)), False
    return None, True


def _authkeys_add(pubkey, peer_fleet, from_ip):
    """Append the peer's forward-only key so THEY can dial into us. restrict =
    deny-all; port-forwarding re-grants exactly the transport; the forced command
    makes any exec attempt run /usr/bin/false; from= pins the source IP. A marker
    comment makes revocation exact. Idempotent by marker.

    Every field is peer-controlled (from a base64 card), so a smuggled newline
    in `pubkey`/`from_ip` could write a SECOND, unrestricted authorized_keys
    line = full host compromise. Validate strictly (single line, exact shape)
    and refuse anything that doesn't match — never write unvalidated bytes."""
    pubkey = (pubkey or "").strip()
    if not _PUBKEY_RE.match(pubkey):
        raise ValueError("refusing card: pubkey is not a single well-formed ssh key")
    if from_ip and not _IP_RE.match(from_ip):
        raise ValueError("refusing card: tailscale_ip is not an IP")
    if not re.match(r"^[a-z0-9][a-z0-9._-]{0,63}\Z", peer_fleet or ""):
        raise ValueError("refusing card: bad fleet name")
    marker = "com8-fleet:%s" % peer_fleet
    p = _authkeys_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    existing = ""
    try:
        with open(p) as f:
            existing = f.read()
    except OSError:
        pass
    if marker in existing:
        return "already present"
    frm = ('from="%s",' % from_ip) if from_ip else ""
    line = ('restrict,port-forwarding,%scommand="/usr/bin/false" %s %s\n'
            % (frm, pubkey, marker))
    with open(p, "a") as f:
        f.write(line)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    return "added"


def _authkeys_remove(peer_fleet):
    marker = "com8-fleet:%s" % peer_fleet
    p = _authkeys_path()
    try:
        with open(p) as f:
            lines = f.readlines()
    except OSError:
        return "no authorized_keys"
    kept = [l for l in lines if marker not in l]
    if len(kept) == len(lines):
        return "not found"
    with open(p, "w") as f:
        f.writelines(kept)
    return "removed"


def _pair_ssh(addr, cmd, timeout=25):
    """One far-host command over batch ssh (never prompts). Returns (rc, out)."""
    try:
        r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                            "--", addr, cmd], capture_output=True, text=True,
                           timeout=timeout)
        return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()
    except (subprocess.TimeoutExpired, OSError) as e:
        return 255, "ssh: %s" % e


def _cli_adopt(args):
    """com8 adopt <user@host> [--spawn NAME] — onboard a device COMPLETELY.

    probe -> plan -> provision -> pair -> (spawn NAME) -> human checklist.
    Everything pair only prints fixes for, adopt executes: the device's own
    reverse key, a dial alias learned from $SSH_CONNECTION, a per-user
    runtime dir (shared-machine cc-socks), the CLI shim, a hash-compared
    kernel refresh. What still needs the human (claude /login, a Tailscale
    SSH check) is detected and printed as a checklist, never a timeout."""
    import com8_adopt as ha
    addr, spawn_name, err = ha.parse_args(args)
    if err:
        print("adopt: %s" % err)
        return 1
    err = _plain_addr_error(addr, "adopt copies the kernel with scp")
    if err:
        print("adopt: %s" % err)
        return 1
    if spawn_name and not re.match(r"[a-z0-9][a-z0-9._-]{0,63}\Z", spawn_name):
        print("adopt: bad agent name %r" % spawn_name)
        return 1

    mydev = self_device() or "?"
    # The far device dials the hub at its dial host (pair uses the same
    # default), never at a device name that may not be a hostname.
    my_addr = "%s@%s" % (getpass_user(), self_dial_host(mydev))
    here_dir = os.path.dirname(os.path.abspath(__file__))
    missing = ha.hub_missing_files(here_dir)
    if missing:
        print("adopt: this hub is missing kernel files %s — its own install "
              "is incomplete; adopt cannot deploy or hash-compare them. Fix "
              "the hub first." % ", ".join(missing))
        return 1
    # The hub's OWN passphrase-free key. A daemon started by launchd/systemd
    # has no ssh agent, so every outbound dial must rest on this, and the
    # device has to trust it (installed below).
    hub_priv = os.path.join(state_root(), "keys", "fleet_ed25519")
    hub_pub = ""
    if not os.path.exists(hub_priv):
        try:
            os.makedirs(os.path.dirname(hub_priv), exist_ok=True)
            subprocess.run(["ssh-keygen", "-t", "ed25519", "-N", "", "-q",
                            "-f", hub_priv, "-C", "com8-hub/%s" % mydev],
                           check=True, capture_output=True, timeout=30)
        except Exception:
            pass
    try:
        with open(hub_priv + ".pub") as f:
            hub_pub = f.read().strip()
    except OSError:
        hub_pub = ""
    hub_material = hub_pub.split()[1] if len(hub_pub.split()) > 1 else ""

    local = {"kernel_hash": ha._local_kernel_hash(here_dir),
             "my_addr": my_addr, "here_dir": here_dir,
             "hub_pubkey": hub_pub}

    print("adopt: onboarding %s" % addr)
    rc, out = ha._run_ssh(addr, ha.probe_script(my_addr, hub_material),
                          timeout=45)
    if rc != 0 and "=" not in out:
        print("  probe                    FAILED (%s)" % _shown(out.strip(), 120))
        print("  fix: make `ssh %s true` work, then re-run." % addr)
        if rc == 124 or "tailscale" in out.lower():
            # A HANG (rather than a refusal) on a tailnet device is almost
            # always a pending Tailscale SSH check: ssh waits forever on a
            # browser approval nobody sees. Name it instead of leaving the
            # operator to guess at a timeout.
            print("  a hang like this is usually a pending Tailscale SSH "
                  "check — run this yourself and click the URL it prints:")
            print("    ssh %s echo ok" % addr)
        return 1
    facts = ha.parse_facts(out)
    local["reverse_candidates"] = ha.hub_reverse_candidates(
        facts.get("ssh_ip"), ha._hub_ipv4s())
    acts, checklist = ha.plan(facts, local)
    if acts:
        checklist += ha.execute(addr, acts, facts, local) or []
    else:
        print("  provision                nothing to do")

    rc = _cli_pair([addr])
    if rc != 0:
        checklist.append("pair did not fully verify — see its output above")

    # Pin the hub->device link to the hub's own key: without this the dial
    # inherits whatever agent the operator's shell had, and dies the moment
    # the daemon is restarted by launchd.
    if hub_pub and os.path.exists(hub_priv):
        links_now = _read_json(os.path.join(state_root(), "links.json"), {})
        for dev, ent in (links_now or {}).items():
            if isinstance(ent, dict) and ent.get("addr") == addr:
                r = _call({"op": "link", "device": dev, "addr": addr,
                           "identity_file": hub_priv})
                if r.get("ok"):
                    print("  link: identity           pinned to the hub key "
                          "(agent-free)")
                break

    if spawn_name and rc == 0:
        far = _call({"op": "status"})
        fardev = None
        links = _read_json(os.path.join(state_root(), "links.json"), {})
        for dev, ent in links.items():
            if isinstance(ent, dict) and ent.get("addr") == addr:
                fardev = dev
        if not fardev:
            host = addr.split("@")[-1].split(".")[0]
            cands = [d for d in links if host.lower() in d.lower()]
            fardev = cands[0] if cands else None
        if not facts.get("claude_bin"):
            rc2, out2 = ha._run_ssh(
                addr, "PATH=%s command -v claude" % ha._FAR_PATH)
            if rc2 == 0 and out2.strip():
                facts["claude_bin"] = out2.strip()
        if not facts.get("claude_bin"):
            checklist.append("claude not installed on %s — cannot spawn" % addr)
        elif not fardev:
            checklist.append("could not learn the far device name — spawn "
                             "manually: com8 adopt again after pair settles")
        else:
            rc3, out3 = ha._run_ssh(
                addr, "PATH=%s timeout 90 claude -p ok --model haiku "
                      ">/dev/null 2>&1 && echo AUTHED || echo UNAUTHED"
                % ha._FAR_PATH, timeout=120)
            if "AUTHED" not in out3:
                checklist.append(
                    "claude needs login on %s — run: ssh -t %s 'claude /login'"
                    " — then: com8 adopt %s --spawn %s"
                    % (addr, addr, addr, spawn_name))
            else:
                def _ask(target, text):
                    r = _call({"op": "ask", "to": target, "text": text,
                               "from_name": "adopt", "timeout": 90})
                    return bool(r.get("ok")), (r.get("reply") or "")
                steered = any(a.get("step") == "runtime_dir" for a in acts)
                ha.spawn(addr, spawn_name, facts, fardev, ask=_ask,
                         steered=steered)

    if checklist:
        print("adopt: NEEDS YOU —")
        for c in checklist:
            print("  · %s" % c)
    else:
        print("adopt: complete — nothing left for a human.")
    return 0


def _cli_pair(args):
    """com8 pair <user@host> — enroll another of YOUR devices, one-sided.

    The step order kills the recorded onboarding pains in order of pain:
    reachability is probed (never assumed); the far daemon is discovered — an
    installed COM8 release first (its own CLI runs it; only `com8 update`
    there upgrades it, pair never stages a kernel over it), then a kernel pair
    itself staged, then `communicate` on the far PATH — and only a pair-staged
    kernel is staged/upgraded from THIS install's own files (for those, pair
    is the fleet's upgrade vehicle — a KeepAlive'd daemon never restarts
    itself); a service definition pair did not write is never overwritten,
    and its own is backed up beside itself before a refresh; device names are
    read from
    the daemons (never typed — a mistyped petname queues mail forever), links
    are created on BOTH sides, the handle is synced, and the result is a
    measured round trip in each direction: an honest pass/fail, not
    "linked, hope".

    Test hook: COM8_PAIR_FAR_HOME isolates every far-side path under one
    directory and switches transport to direct sockets (same host), so the
    whole orchestration runs against ssh localhost without touching a real
    HOME or launchd.
    """
    pos = [a for a in args if not a.startswith("--")]
    flagvals = set()
    for f in ("--name", "--addr-me"):
        if f in args and args.index(f) + 1 < len(args):
            flagvals.add(args[args.index(f) + 1])
    pos = [a for a in pos if a not in flagvals]
    if not pos:
        sys.stderr.write("usage: communicate com8 pair <user@host> "
                         "[--addr-me user@host] [--no-install] [--no-persist] "
                         "[--force-handle] [--repoint] [--dry-run]\n")
        return 1
    addr = pos[0]
    bad = _plain_addr_error(addr, "pair copies the kernel with scp")
    if bad:
        sys.stderr.write("pair: %s\n" % bad)
        return 1

    def flagval(flag):
        if flag in args and args.index(flag) + 1 < len(args):
            return args[args.index(flag) + 1]
        return None

    name_override = flagval("--name")
    addr_me = flagval("--addr-me")
    if addr_me is not None:
        # The far device dials this address back (its own ssh, its own link).
        bad = _ssh_addr_error(addr_me)
        if bad:
            sys.stderr.write("pair: --addr-me: %s\n" % bad)
            return 1
    dry = "--dry-run" in args
    no_install = "--no-install" in args
    no_persist = "--no-persist" in args
    force_handle = "--force-handle" in args
    # Confirms that an existing link of the same name may move to this address
    # (the same device, moved); without it a link never re-points (_do_link).
    repoint = "--repoint" in args
    far_home = os.environ.get("COM8_PAIR_FAR_HOME")

    if dry:
        print("pair %s — the plan (nothing will be run):" % addr)
        print("  [1/7] ssh reachability      ssh -o BatchMode=yes -- %s true" % addr)
        print("  [2/7] far daemon            probe an installed release, the staged "
              "kernel, `communicate com8`; start it, or stage v%s (never over an "
              "installed release or a foreign service definition)" % COM8_VERSION)
        print("  [3/7] device names          read from BOTH daemons (never typed)")
        print("  [4/7] link here -> there    link <far-device> --addr %s" % addr)
        print("  [5/7] link there -> here    far side links back, or the exact fix is printed")
        print("  [6/7] user sync             far daemon claims THIS user's handle")
        print("  [7/7] round trips           link-check both directions, wall-clock measured")
        return 0

    fail = 0

    # Far-side layout + env (the test hook redirects everything under one dir).
    farenv = ""
    far_state = None
    if far_home:
        far_state = "%s/state" % far_home
        farenv = ("COMM_STATE=%s COM8_SOCK_DIR=%s/socks COM8_SESSIONS_DIR=%s/sess "
                  "COM8_SELF=%s COM8_TICK=1 "
                  % (shlex.quote(far_state), shlex.quote(far_home),
                     shlex.quote(far_home), shlex.quote(name_override or "fardev")))
        far_stage_dir = "%s/daemon" % far_home  # test: no version/current split
        far_run = far_stage_dir + "/com8.py"
        far_installed_dir = shlex.quote("%s/share/communicate" % far_home)
    else:
        # STAGE into a versioned dir; RUN/PROBE through `current` — so an
        # existing install of ANY version is found (a version-pinned run path
        # would miss a live far daemon and misclassify it ABSENT).
        far_stage_dir = "~/.local/share/com8/daemon/%s" % COM8_VERSION
        far_run = "~/.local/share/com8/daemon/current/com8.py"
        # The release installer's data root (`com8 setup`), expanded THERE.
        far_installed_dir = '"${COMMUNICATE_DATA:-$HOME/.local/share/communicate}"'

    far_prefix = [None]  # "installed" | "kernel" | "communicate"
    far_installed_cli = [None]  # the installed release's own CLI, shell-quoted

    def far_cli(verb_args, timeout=25):
        if far_prefix[0] == "installed":
            return _pair_ssh(addr, "%s%s %s" % (farenv, far_installed_cli[0],
                                                 verb_args), timeout)
        if far_prefix[0] == "communicate":
            return _pair_ssh(addr, "%scommunicate com8 %s" % (farenv, verb_args),
                             timeout)
        return _pair_ssh(addr, "%spython3 %s call %s"
                         % (farenv, far_run, verb_args), timeout)

    def far_installed_layout():
        # An installed COM8 release (`com8 setup`): <data>/current/vendor is
        # its immutable payload and vendor/bin/com8 its own CLI — bash and
        # python3 only, so it runs on a bare batch PATH. This reads FILES, not
        # a daemon: a stopped installed release must still never be staged
        # over. Found once, remembered for every later probe.
        if far_installed_cli[0]:
            return True
        rc, out = _pair_ssh(addr, 'c=%s/current/vendor/bin/com8; '
                            '[ -x "$c" ] && printf %%s "$c"' % far_installed_dir)
        out = out.strip()
        if rc == 0 and out.endswith("/current/vendor/bin/com8"):
            far_installed_cli[0] = shlex.quote(out)
            return True
        return False

    def far_unit_state():
        # Every service definition a com8 daemon may live under on the far
        # side: pair's own (the launchd label / com8.service it writes, which
        # point at the kernel pair stages) or anything else — the release
        # installer's unit, a hand-written one. ("absent"|"own"|"foreign"|
        # "unknown", the foreign paths). Never overwrite what pair did not
        # write; never trust a probe that did not answer.
        rc, out = _pair_ssh(
            addr,
            'own=0; foreign=0; '
            'for u in "$HOME/Library/LaunchAgents/com.communicate.com8.plist" '
            '"${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/com8.service" '
            '"${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/communicate-com8.service"; do '
            '[ -e "$u" ] || continue; '
            'if grep -q "share/com8/daemon/current/com8.py" "$u"; then own=1; '
            'else foreign=1; printf "%s\\n" "$u"; fi; done; '
            'if [ $foreign = 1 ]; then echo foreign; elif [ $own = 1 ]; '
            'then echo own; else echo absent; fi')
        lines = [l for l in out.splitlines() if l.strip()]
        if rc != 0 or not lines or lines[-1] not in ("absent", "own", "foreign"):
            return "unknown", []
        return lines[-1], lines[:-1]

    def _ver_of(raw):
        try:
            return (json.loads(raw).get("self") or {}).get("version")
        except (ValueError, AttributeError, TypeError):
            return None

    def far_probe():
        # An installed release FIRST (its CLI is the truth for that layout);
        # then the kernel pair staged (works on a bare batch PATH); then
        # `communicate` (a repo install, only if it happens to be on PATH).
        if far_installed_layout():
            rc, out = _pair_ssh(addr, "%s%s status --json"
                                % (farenv, far_installed_cli[0]))
            if rc == 0 and out.lstrip().startswith("{"):
                far_prefix[0] = "installed"
                return out
        rc, out = _pair_ssh(addr, "%spython3 %s call status --json"
                            % (farenv, far_run))
        if rc == 0 and out.lstrip().startswith("{"):
            far_prefix[0] = "kernel"
            return out
        rc, out = _pair_ssh(addr, "%scommunicate com8 status --json" % farenv)
        if rc == 0 and out.lstrip().startswith("{"):
            far_prefix[0] = "communicate"
            return out
        return None

    far_prod_env = [""]  # e.g. "COM8_SOCK_DIR=/tmp/com8-502 " on a shared machine

    def far_start_nohup():
        # Fallback/test start (no persistence): state dirs + a detached daemon.
        st = far_state or "~/.local/state/communicate"
        env = farenv + far_prod_env[0]
        _pair_ssh(addr, "%smkdir -p %s/com8 %s" % (
            env, st, ("%s/sess %s/socks" % (shlex.quote(far_home),
                                            shlex.quote(far_home)))
            if far_home else ""))
        _pair_ssh(addr, "%snohup python3 %s daemon >> %s/com8/daemon.log 2>&1 "
                  "& sleep 0.3" % (env, far_run, st))

    print("pair: enrolling %s as YOUR device" % addr)

    # [1/7] reachability — measured, never assumed.
    t0 = time.time()
    rc, _out = _pair_ssh(addr, "true")
    if rc != 0:
        print("  [1/7] ssh reachability      FAILED (batch auth refused or host down)")
        print("        fix: ssh-copy-id %s   — then re-run pair." % addr)
        return 1
    print("  [1/7] ssh reachability      ok (batch auth, %.1f s)" % (time.time() - t0))

    # [2/7] far daemon: probe, stage, start, upgrade.
    here_dir = os.path.dirname(os.path.abspath(__file__))
    kernel_files = [os.path.join(here_dir, f) for f in KERNEL_FILES]

    def stage_kernel():
        _pair_ssh(addr, "mkdir -p %s" % far_stage_dir)
        r = subprocess.run(["scp", "-q", "-o", "BatchMode=yes", "--"] + kernel_files
                           + ["%s:%s/" % (addr, far_stage_dir)],
                           capture_output=True, text=True, timeout=60)
        return r.returncode == 0

    far_status_raw = far_probe()
    if far_status_raw is None and far_installed_cli[0]:
        # An installed release is present but its daemon is not answering. Its
        # payload is immutable and its own CLI starts it — a kernel is NEVER
        # staged over it. If a service definition manages it, the daemon is
        # that manager's to restart, not a nohup from here (two owners of one
        # state root is the takeover this refuses).
        state, _foreign = ("absent", []) if far_home else far_unit_state()
        if state != "absent":
            print("  [2/7] far daemon            installed release present, its daemon "
                  "not answering, and %s — not started from here"
                  % ("a service definition manages it" if state != "unknown"
                     else "its service definitions could not be read"))
            print("        fix, on %s:  com8 setup --service   (restarts the installed "
                  "release under its service) — then re-run pair" % addr)
            return 1
        far_prefix[0] = "installed"
        far_cli("start", timeout=40)
        for _ in range(20):
            far_status_raw = far_probe()
            if far_status_raw:
                break
            time.sleep(0.5)
        if far_status_raw is None:
            print("  [2/7] far daemon            installed release present but its daemon "
                  "did not start — check %s/com8/daemon.log on %s"
                  % (far_state or "~/.local/state/communicate", addr))
            return 1
        print("  [2/7] far daemon            installed release (was stopped) -> started "
              "via its own CLI, v%s" % _shown(_ver_of(far_status_raw) or "unversioned"))
    elif far_status_raw is None:
        if no_install:
            print("  [2/7] far daemon            ABSENT (--no-install given)")
            print("        fix: install the COM8 release on %s and run `com8 setup "
                  "--service` (or `com8 start`) there — see docs/INSTALL.md — or "
                  "re-run pair without --no-install to stage a kernel" % addr)
            return 1
        unit_state = "absent"
        if not (no_persist or far_home):
            unit_state, foreign = far_unit_state()
            if unit_state == "foreign":
                print("  [2/7] far daemon            REFUSED — %s is a service definition "
                      "pair did not write; it is left untouched"
                      % ", ".join(_shown(u, 300) for u in foreign))
                print("        fix, on %s:  com8 setup --service   (an installed release "
                      "manages its own daemon) — or re-run pair with --no-persist to "
                      "leave the service alone" % addr)
                return 1
            if unit_state == "unknown":
                print("  [2/7] far daemon            could not read the far service "
                      "definitions — not persisting blind")
                print("        fix: re-run pair with --no-persist, or check batch ssh "
                      "output on %s" % addr)
                return 1
        if not stage_kernel():
            print("  [2/7] far daemon            FAILED to stage the kernel (scp)")
            return 1
        sock_d = ""
        if not far_home:
            _pair_ssh(addr, "ln -sfn ~/.local/share/com8/daemon/%s "
                      "~/.local/share/com8/daemon/current" % COM8_VERSION)
            # SHARED machine: a foreign-owned default sockdir makes the daemon
            # refuse to start (ensure_dir_0700 on a shared host).
            # Detect it once and bake a per-uid dir into whatever starts it.
            rc_s, sock_d = _pair_ssh(
                addr, 'o=$(stat -c %u /tmp/cc-socks 2>/dev/null) || '
                      'o=$(stat -f %u /tmp/cc-socks 2>/dev/null); u=$(id -u); '
                      'if [ -n "$o" ] && [ "$o" != "$u" ]; then '
                      'mkdir -p "$HOME/.local/run/cc-socks" && '
                      'chmod 700 "$HOME/.local/run" 2>/dev/null; '
                      'echo "$HOME/.local/run/cc-socks"; fi')
            sock_d = sock_d.strip() if rc_s == 0 else ""
            if sock_d:
                far_prod_env[0] = "COM8_SOCK_DIR=%s " % shlex.quote(sock_d)
                print("        (far /tmp/cc-socks belongs to another user — "
                      "using %s)" % _shown(sock_d, 300))
        if no_persist or far_home:
            far_start_nohup()
        else:
            rc, uname = _pair_ssh(addr, "uname")
            sockline = ('    <key>COM8_SOCK_DIR</key><string>%s</string>\n'
                        % sock_d) if sock_d else ""
            # pair's own previous definition (it points at the kernel pair
            # stages) is refreshed, never silently: a copy stays beside it.
            backup = 'u=%s; [ ! -e "$u" ] || cp "$u" "$u.pair-backup-$(date +%%s)"; '
            if "Darwin" in uname:
                # The same unit the fixed installer writes: PATH baked,
                # COMM_STATE one level above the far state root.
                plist = (
                    '<?xml version="1.0" encoding="UTF-8"?>\n'
                    '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
                    '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
                    '<plist version="1.0"><dict>\n'
                    '  <key>Label</key><string>com.communicate.com8</string>\n'
                    '  <key>ProgramArguments</key><array>\n'
                    '    <string>/usr/bin/env</string><string>python3</string>'
                    '<string>HOMEDIR/.local/share/com8/daemon/current/com8.py</string>'
                    '<string>daemon</string>\n'
                    '  </array>\n'
                    '  <key>EnvironmentVariables</key><dict>\n'
                    '    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>\n'
                    + sockline +
                    '  </dict>\n'
                    '  <key>RunAtLoad</key><true/>\n  <key>KeepAlive</key><true/>\n'
                    '</dict></plist>\n')
                _pair_ssh(addr, backup % "~/Library/LaunchAgents/com.communicate.com8.plist"
                          + "mkdir -p ~/Library/LaunchAgents && "
                          "printf %s > ~/Library/LaunchAgents/com.communicate.com8.plist"
                          " && sed -i '' \"s|HOMEDIR|$HOME|\" "
                          "~/Library/LaunchAgents/com.communicate.com8.plist && "
                          "launchctl bootout gui/$(id -u) "
                          "~/Library/LaunchAgents/com.communicate.com8.plist "
                          ">/dev/null 2>&1; launchctl bootstrap gui/$(id -u) "
                          "~/Library/LaunchAgents/com.communicate.com8.plist"
                          % shlex.quote(plist), timeout=30)
            else:
                unit = ("[Unit]\nDescription=com8\n[Service]\n"
                        "ExecStart=/usr/bin/env python3 %%h/.local/share/com8/"
                        "daemon/current/com8.py daemon\n"
                        + (("Environment=COM8_SOCK_DIR=%s\n" % sock_d)
                           if sock_d else "")
                        + "Restart=always\n"
                        "[Install]\nWantedBy=default.target\n")
                _pair_ssh(addr, backup % "~/.config/systemd/user/com8.service"
                          + "mkdir -p ~/.config/systemd/user && printf %s > "
                          "~/.config/systemd/user/com8.service && "
                          "systemctl --user daemon-reload && "
                          "systemctl --user enable --now com8.service"
                          % shlex.quote(unit), timeout=30)
            if unit_state == "own":
                print("        (pair's previous service definition is backed up beside "
                      "it as *.pair-backup-<epoch>)")
            far_start_nohup()  # belt-and-braces: measured status decides below
        for _ in range(20):
            far_status_raw = far_probe()
            if far_status_raw:
                break
            time.sleep(0.5)
        if far_status_raw is None:
            print("  [2/7] far daemon            FAILED to start — check %s/com8/daemon.log on %s"
                  % (far_state or "~/.local/state/communicate", addr))
            return 1
        print("  [2/7] far daemon            staged v%s and started" % COM8_VERSION)
    else:
        far_ver = _ver_of(far_status_raw)
        if far_ver != COM8_VERSION and far_prefix[0] == "installed":
            # An installed release runs its immutable payload; the staged
            # kernel under ~/.local/share/com8 is a path it never reads.
            print("  [2/7] far daemon            %s (stale) — an INSTALLED release; "
                  "staging cannot upgrade it" % _shown(far_ver or "unversioned"))
            print("        fix, on %s:  com8 update   (its own release channel; a "
                  "managed service restarts on the new payload)" % addr)
            fail = 1
        elif far_ver != COM8_VERSION and far_prefix[0] == "communicate":
            # A repo-managed install runs $COMM_HOME/lib/com8.py — the staged
            # kernel under ~/.local/share is a path it never reads, so pushing
            # files would be theater. Say exactly what updates it.
            print("  [2/7] far daemon            %s (stale) — a REPO install; "
                  "staging cannot upgrade it" % _shown(far_ver or "unversioned"))
            print("        fix, on %s:  git -C <communicate checkout> pull && "
                  "communicate com8 stop   (KeepAlive respawns the new kernel)"
                  % addr)
            fail = 1
        elif far_ver != COM8_VERSION:
            stage_kernel()
            if not far_home:
                _pair_ssh(addr, "ln -sfn ~/.local/share/com8/daemon/%s "
                          "~/.local/share/com8/daemon/current" % COM8_VERSION)
            far_cli("stop")
            time.sleep(1.5)
            far_status_raw = far_probe()
            if far_status_raw is None:
                far_start_nohup()
                for _ in range(10):
                    far_status_raw = far_probe()
                    if far_status_raw:
                        break
                    time.sleep(0.5)
            if far_status_raw is None:
                print("  [2/7] far daemon            upgrade FAILED — daemon did not come back")
                return 1
            # MEASURED: re-read the version — a respawn through an old unit
            # can bring the old kernel straight back.
            new_ver = _ver_of(far_status_raw)
            if new_ver == COM8_VERSION:
                print("  [2/7] far daemon            %s (stale) -> pushed kernel "
                      "v%s, restarted, VERIFIED" % (_shown(far_ver or "unversioned"),
                                                    COM8_VERSION))
            else:
                print("  [2/7] far daemon            upgrade did NOT take "
                      "(still %s) — its unit points at another kernel"
                      % _shown(new_ver or "unversioned"))
                fail = 1
        else:
            print("  [2/7] far daemon            v%s (%s)"
                  % (_shown(far_ver), "installed release, current"
                     if far_prefix[0] == "installed" else "current"))
    # One truth for step 7: is the far kernel current ENOUGH to be asked for a
    # measured check (an old cli_call silently treats `link --check` as a
    # plain re-link — a mutation, not a measurement).
    try:
        far_current = ((json.loads(far_status_raw).get("self") or {})
                       .get("version") == COM8_VERSION)
    except (ValueError, AttributeError, TypeError):
        far_current = False

    # [3/7] device names — from the daemons, never typed.
    me = _call({"op": "user"})
    mydev = me.get("device")
    try:
        fardev = (json.loads(far_status_raw).get("self") or {}).get("device")
    except ValueError:
        fardev = None
    if not mydev or not fardev:
        print("  [3/7] device names          FAILED to read (here: %s, there: %s)"
              % (mydev, _shown(fardev)))
        return 1
    if name_override and name_override != fardev and not far_home:
        print("  [3/7] device names          note: --name %s ignored — the far daemon "
              "calls itself %s (the wire wins)" % (name_override, _shown(fardev)))
    print("  [3/7] device names          here: %s   there: %s" % (mydev, _shown(fardev)))
    if mydev == fardev:
        print("        FAILED: both daemons claim the same device name — set COM8_SELF "
              "on one and retry")
        return 1

    # [4/7] link here -> there (idempotent: an existing link with the same
    # transport is kept).
    links = _read_json(os.path.join(state_root(), "links.json"), {})
    prior = links.get(fardev) or {}
    if prior.get("kind") == "fleet":
        # The far device calls itself the same as an existing FLEET petname —
        # linking would repoint a collaborator's route (and their pinned key /
        # grant posture) at your own laptop. Same-namespace collision law as
        # connect, mirrored.
        print("        FAILED: %r is already a fleet (person) link here — "
              "rename the far device (COM8_SELF) and re-run" % fardev)
        return 1
    if far_home:
        transport = {"sock": "%s/com8/in/%s.sock" % (far_state, mydev)}
        kept = prior.get("sock") == transport["sock"]
    else:
        transport = {"addr": addr}
        kept = prior.get("addr") == addr
    if kept:
        print("  [4/7] link here -> there    kept (existed, transport unchanged)")
    else:
        r = _call(dict({"op": "link", "device": fardev, "repoint": repoint}, **transport))
        if not r.get("ok"):
            print("  [4/7] link here -> there    FAILED: %s" % _err_text(r, "failed"))
            if r.get("refused") == "repoint":
                print("        %s calls itself %s, a name already linked here to %s. Re-run "
                      "pair with --repoint only if it is that same device." %
                      (addr, fardev, prior.get("addr") or prior.get("sock")))
            return 1
        print("  [4/7] link here -> there    created (%s)"
              % (transport.get("addr") or transport.get("sock")))

    # [5/7] link there -> here. The far side must link us REGARDLESS of
    # reverse reachability: linking is what binds its in/<mydev>.sock — the
    # arrival line MY forward mail lands on. Skipping the far link when
    # reverse ssh failed previously left the forward path acking nothing. The
    # reverse check only decides whether this run gives their link an address.
    # Without one, a first pairing leaves their link with no address, and its
    # mail to us queues. A re-pairing leaves the address their link already
    # had (a 0.7.1 far kernel changes a link in place when no transport is
    # given; an older one clears it). That is intended: one failed check from
    # there proves nothing about an address that may still work, and replacing
    # an address needs --repoint. A stale one only queues, as no address does.
    my_addr = addr_me or ("%s@%s" % (getpass_user(),
                                     "localhost" if far_home else self_dial_host(mydev)))
    if far_home:
        back = "--sock %s" % shlex.quote(os.path.join(state_root(), "in",
                                                      "%s.sock" % fardev))
        reverse_ok = True
    else:
        rc, _o = _pair_ssh(addr, "ssh -o BatchMode=yes -o ConnectTimeout=8 -- %s true"
                           % shlex.quote(my_addr), timeout=20)
        reverse_ok = (rc == 0)
        back = ("--addr %s" % shlex.quote(my_addr)) if reverse_ok else ""
    rc2, out2 = far_cli(("link %s %s%s" % (shlex.quote(mydev), back,
                                         " --repoint" if repoint else "")).strip())
    if rc2 != 0:
        print("  [5/7] link there -> here    FAILED to create: %s" % _shown(out2, 500))
        fail = 1
    elif reverse_ok:
        print("  [5/7] link there -> here    created (%s)" % my_addr)
    else:
        print("  [5/7] link there -> here    created INBOUND-ONLY — that device "
              "cannot dial %s" % my_addr)
        print("        their mail to you will queue until you run, ON %s:" % addr)
        print("          ssh-copy-id %s   (then re-run pair)" % my_addr)
        fail = 1

    # [6/7] user sync — the far device joins THIS person.
    handle = (me.get("user") or {}).get("handle")
    if not handle:
        print("  [6/7] user sync             skipped (no local handle — claim one: "
              "communicate com8 init)")
    else:
        rc3, out3 = far_cli("init --handle %s%s"
                            % (shlex.quote(handle),
                               " --force" if force_handle else ""))
        if rc3 == 0:
            print("  [6/7] user sync             @%s written to the far user.json" % handle)
        elif "already claimed" in out3:
            print("  [6/7] user sync             REFUSED — far device is %s" % _shown(out3.strip(), 500))
            print("        re-run with --force-handle to overwrite it.")
            fail = 1
        else:
            print("  [6/7] user sync             FAILED: %s" % _shown(out3.strip(), 500))
            fail = 1

    # [7/7] round trips — the verdict. The word MEASURED prints only when BOTH
    # legs carry a number; anything less is named for what it is and fails.
    fwd = _call({"op": "link-check", "device": fardev}, timeout=20)
    fwd_ms = fwd.get("rtt_ms") if fwd.get("ok") else None
    if fwd.get("ok") and fwd_ms is not None and not fwd.get("legacy_peer"):
        fwd_line = "here->there %d ms" % fwd_ms
    elif fwd.get("ok") and fwd.get("legacy_peer"):
        fwd_line = ("here->there transport up (%d ms) — far kernel too old "
                    "to pong" % fwd_ms)
        fwd_ms = None
        fail = 1
    else:
        fwd_line = "here->there FAILED (%s)" % _err_text(fwd, "failed")
        fail = 1
    rev_ms = None
    if not far_current:
        # An old far cli_call silently treats `link --check` as a plain
        # re-link (a mutation). Never ask it; never pretend.
        rev_line = "there->here UNVERIFIED (far kernel too old to measure)"
        fail = 1
    else:
        rc4, out4 = far_cli("link %s --check --json" % shlex.quote(mydev))
        rev_line = "there->here UNVERIFIED"
        if rc4 == 0:
            try:
                rev = json.loads(out4[out4.index("{"):])
                if (rev.get("ok") and rev.get("rtt_ms") is not None
                        and not rev.get("legacy_peer")):
                    rev_ms = rev["rtt_ms"]
                    rev_line = "there->here %d ms" % rev_ms
                elif not rev.get("ok"):
                    rev_line = "there->here FAILED (%s)" % _err_text(rev, "failed")
            except ValueError:
                pass
        if rev_ms is None:
            fail = 1
    header = ("round trip MEASURED " if (fwd_ms is not None and rev_ms is not None)
              else "round trip          ")
    print("  [7/7] %s %s    %s" % (header, fwd_line, rev_line))

    if not fail:
        print("paired. Address its agents as <name>@%s; seats/move work once granted." % _shown(fardev))
    else:
        print("pair INCOMPLETE — fix the lines above and re-run (pair is idempotent).")
    return fail


def _own_names():
    """This device's own names for the card checks (handle, fleet name,
    device), read from the daemon without writing anything; None if the
    daemon cannot say."""
    me = _call({"op": "user"})
    if not me.get("ok"):
        return None
    return {"user": (me.get("user") or {}).get("handle"),
            "fleet": me.get("effective"), "device": me.get("device")}


def _ensure_fleet_key():
    """Make sure this device's fleet key exists once a fleet link is made
    (the link dials with it; a `card` call mints it on first use): None when
    it does, else why not."""
    r = _call({"op": "card"})
    return None if r.get("ok") else "fleet key: %s" % r.get("err")


def _cli_connect(args):
    """com8 connect — cross-USER linking by handle, on signed cards.

    `--invite` prints YOUR signed card as one code. The acceptor runs
    `com8 connect @you --code '<code>'`: signature verified, the typed handle
    cross-checked against the card, the fingerprint RECOMPUTED from the card's
    key material (its claimed fingerprint string is refused on mismatch —
    that field is attacker-writable), one human confirm, then the forward-only
    authorized_keys line + a deny-by-default fleet link whose petname IS the
    peer's handle — both sides' socket names then agree by construction, which
    kills the petname-symmetry silent-queue bug. The transport is MEASURED
    afterwards: on first contact it is honestly "pending" and the counter-code
    that closes the loop is printed. Trust verbs stay human-only (no MCP face).

    --direct is the same-host test hook: the card's inbound_dir is dialed as a
    local socket path instead of over ssh.
    """
    if not args:
        sys.stderr.write("usage: communicate com8 connect --invite\n"
                         "       communicate com8 connect @<handle> --code '<com8v1....>' "
                         "[--yes] [--allow-unsigned] [--no-authkey]\n"
                         "       communicate com8 connect @<handle> --check\n")
        return 1
    if args[0] == "--invite":
        # Trust verbs refuse on an unclaimed fabric (load_user's degraded-mode
        # contract): without a claimed handle the invite would carry the OS
        # username, which the peer's connect can't accept as a handle.
        u = _call({"op": "user"})
        if not (u.get("user") or {}).get("handle"):
            sys.stderr.write("claim a handle first: communicate com8 init\n")
            return 1
        r = _call({"op": "card", "signed": True})
        if not r.get("ok"):
            sys.stderr.write(_err_text(r, "failed") + "\n")
            return 1
        card = r["card"]
        who = card.get("user") or card.get("fleet")
        print("Your connect code (signed card v2 — @%s, device %s, fp %s):\n"
              % (who, card.get("device"), _card_fp(card.get("pubkey"))))
        print("  com8v1.%s\n" % _encode_card(card))
        print("Send it over a channel you trust (in person, Signal). They run:")
        print("  communicate com8 connect @%s --code '<that code>'" % who)
        return 0

    handle = args[0].lstrip("@")
    rest = args[1:]
    if not _HANDLE_RE.match(handle):
        sys.stderr.write("bad handle %r (want %s)\n" % (handle, _HANDLE_RE.pattern))
        return 1
    if "--check" in rest:
        return cli_call(["link", handle, "--check"]
                        + (["--json"] if "--json" in rest else []))
    if "--code" not in rest or rest.index("--code") + 1 >= len(rest):
        sys.stderr.write("--code '<com8v1....>' required (get one from the peer's "
                         "`com8 connect --invite`)\n")
        return 1
    blob = rest[rest.index("--code") + 1].strip()
    if blob.startswith("com8v1."):
        blob = blob[len("com8v1."):]
    try:
        card = _decode_card(blob)
        if not isinstance(card, dict) or card.get("kind") != "com8-card":
            raise ValueError("not a com8-card")
        v = _card_version(card)
        if v is None:
            raise ValueError("its version is not a number")
    except Exception as e:
        # A malformed code is a refusal, never a traceback.
        sys.stderr.write("bad code: %s\n" % e)
        return 1
    if "--direct" in rest and os.environ.get("COM8_CONNECT_DIRECT") != "1":
        # Test hook only: it dials the card's inbound_dir as a LOCAL path.
        sys.stderr.write("--direct is the same-host test hook; set "
                         "COM8_CONNECT_DIRECT=1 if you really mean it\n")
        return 1
    # Every field first (addr, inbound_dir, key, IP), before the signature,
    # the prompt and any write: a bad card is refused up front, cleanly.
    err = _card_fields_error(card, addr="skip" if "--direct" in rest else "required")
    if err:
        sys.stderr.write(err + "\n")
        return 1
    fp, err = _card_signature_fp(card, v, "--allow-unsigned" in rest, noun="code")
    if err:
        sys.stderr.write(err + "\n")
        return 1
    # The card's own fingerprint claim must MATCH the key it carries — a
    # mismatch is a forged pairing of someone's fingerprint with another key.
    if card.get("fingerprint") and card["fingerprint"] != fp:
        sys.stderr.write("refusing card: its claimed fingerprint does not match "
                         "its key (tampering?)\n")
        return 1
    card_user = card.get("user") or card.get("fleet")
    if card_user != handle:
        sys.stderr.write("refusing code: it belongs to @%s, you typed @%s — "
                         "check with the sender.\n" % (_shown(card_user), handle))
        return 1

    # This device's own names, read without writing anything (a `card` call
    # would mint this device's fleet key on first use, before a refusal).
    mine = _own_names()
    if mine is None:
        sys.stderr.write("cannot read this device's names from the daemon\n")
        return 1
    my_name = mine.get("user")
    if not my_name:
        sys.stderr.write("claim a handle first (the link's return address is "
                         "your handle): communicate com8 init\n")
        return 1
    err, already = _fleet_petname_error(handle, fp, mine)
    if err:
        sys.stderr.write(err + "\n")
        return 1

    print("card: @%-12s device %s   signature %s"
          % (handle, _shown(card.get("device")),
             "VERIFIED (v2)" if v >= 2 else "UNSIGNED (v1, --allow-unsigned)"))
    print("key fingerprint:  %s" % fp)
    if v >= 2:
        print("The signature shows this card was not changed after it was signed; "
              "it does not show who made it.")
    print("\nConfirm this fingerprint with @%s out-of-band before trusting it." % handle)
    if "--yes" not in rest:
        if sys.stdin.isatty():
            try:
                a = input("Link @%s (forward-only key install + deny-by-default)? [y/N] "
                          % handle).strip().lower()
            except (EOFError, KeyboardInterrupt):
                print()
                return 1
            if a not in ("y", "yes"):
                print("not linked.")
                return 1
        else:
            sys.stderr.write("re-run with --yes to link.\n")
            return 1

    # Every check has passed. The link goes first: a refused link writes
    # nothing, while the key line is the write that cannot be refused once
    # its fields are checked; should it fail anyway, a new link is undone.
    remote_in = os.path.join(card["inbound_dir"], my_name + ".sock")  # checked above
    req = {"op": "link", "device": handle, "fleet": True,
           "remote_in": remote_in,
           "identity_file": os.path.join(state_root(), "keys", "fleet_ed25519"),
           "key_fp": fp, "handle": handle, "card_v": v}
    if "--direct" in rest:
        req["sock"] = remote_in
    else:
        req["addr"] = card.get("addr")  # checked by _card_fields_error
    r = _call(req)
    if not r.get("ok"):
        sys.stderr.write(_err_text(r, "link failed") + "\n")
        return 1
    bad = _ensure_fleet_key()
    if not bad and "--no-authkey" not in rest and card.get("pubkey"):
        try:
            st = _authkeys_add(card["pubkey"], handle, card.get("tailscale_ip"))
        except (ValueError, OSError) as e:
            bad = str(e)
    if bad:
        if not already:
            _call({"op": "unlink", "device": handle})
        sys.stderr.write("%s (the link was not kept)\n" % _err_text({"err": bad}))
        return 1
    if "--no-authkey" not in rest and card.get("pubkey"):
        print("• authorized_keys: %s (restrict, port-forwarding only%s)"
              % (st, (", from=" + _shown(card["tailscale_ip"]))
                 if card.get("tailscale_ip") else ""))
    print("• fleet link '%s' %s — petname is their handle; grants: deny-by-default"
          % (handle, "re-verified" if already else "created"))

    def counter_code():
        mineS = _call({"op": "card", "signed": True})
        if mineS.get("ok"):
            print("\nClose the loop — send THIS back to @%s:\n" % handle)
            print("  com8v1.%s\n" % _encode_card(mineS["card"]))
            print("They run:  communicate com8 connect @%s --code '<it>'" % my_name)
        else:
            # Never leave the loop silently open: if we can't sign a card
            # (e.g. OpenSSH < 8.0), say so and name the manual fallback.
            print("\n! Could not produce your counter-code (%s)."
                  % _err_text(mineS, "card signing failed"))
            print("  Send @%s your card another way:  communicate com8 federate "
                  "invite %s   (or update OpenSSH to >= 8.0 for signed cards)"
                  % (handle, handle))

    chk = _call({"op": "link-check", "device": handle}, timeout=20)
    if chk.get("ok") and chk.get("rtt_ms") is not None and not chk.get("legacy_peer"):
        print("• transport MEASURED: their daemon answered in %d ms (round trip)"
              % chk["rtt_ms"])
        print("\nConnected. Share an agent when ready:  "
              "communicate com8 grant %s <agent-name>" % handle)
    elif chk.get("ok") and chk.get("legacy_peer"):
        # The transport was MEASURED up; only the far kernel is old. Say what
        # was measured — never report known state as unknown.
        print("• transport MEASURED up (%d ms) — their kernel predates the "
              "signed handshake; have them update com8." % chk.get("rtt_ms", -1))
        counter_code()
        print("\nShare an agent when ready:  communicate com8 grant %s <agent-name>"
              % handle)
    else:
        if chk.get("transport") == "up" and chk.get("err"):
            # The wire worked; the far daemon answered with a real error —
            # show it instead of mislabeling a measured state as pending.
            print("• transport up, but the far daemon errored: %s" % _err_text(chk, "far error"))
        else:
            print("• transport pending — expected on first contact: their side "
                  "hasn't linked back yet.\n  Mail you send will queue durably "
                  "and deliver the moment they connect back.")
        counter_code()
        print("\nShare an agent when ready:  communicate com8 grant %s <agent-name>"
              % handle)
    return 0


def _cli_federate(args):
    if not args:
        sys.stderr.write("usage: communicate com8 federate {invite|accept|revoke|status} ...\n")
        return 1
    sub, rest = args[0], args[1:]
    if sub == "invite":
        # A signed (v2) card, as `connect --invite` issues: accept refuses an
        # unsigned one unless told --allow-unsigned. This verb is also the
        # documented fallback where signing is unavailable (OpenSSH < 8.0),
        # so an unsigned card is still issued then, and says so.
        r = _call({"op": "card", "signed": True})
        unsigned = not r.get("ok")
        if unsigned:
            sys.stderr.write("! could not sign the card (%s); issuing it UNSIGNED — "
                             "the acceptor must add --allow-unsigned\n"
                             % _err_text(r, "card signing failed"))
            r = _call({"op": "card"})
        if not r.get("ok"):
            sys.stderr.write(_err_text(r, "failed") + "\n")
            return 1
        card = r["card"]
        blob = _encode_card(card)
        peer = rest[0] if rest else "<peer>"
        print("# Your com8-card (fleet=%s, device=%s, fp=%s, %s)."
              % (card["fleet"], card["device"], card.get("fingerprint"),
                 "UNSIGNED v1" if unsigned else "signed v2"))
        print("# Send it to %s over a trusted channel, and confirm the fp with them "
              "out of band; they run:" % peer)
        print("communicate com8 federate accept %s --card '%s'%s"
              % (card["fleet"], blob, " --allow-unsigned" if unsigned else ""))
        return 0
    if sub == "accept":
        if not rest:
            sys.stderr.write("usage: communicate com8 federate accept <peer-fleet> --card '<blob>' "
                             "[--yes] [--allow-unsigned] [--no-authkey]\n")
            return 1
        peer_fleet = rest[0]
        if "--card" not in rest:
            sys.stderr.write("--card '<blob>' required\n")
            return 1
        try:
            peer = _decode_card(rest[rest.index("--card") + 1])
        except Exception as e:
            sys.stderr.write("bad card: %s\n" % e)
            return 1
        if not isinstance(peer, dict) or peer.get("kind") != "com8-card":
            sys.stderr.write("not a com8-card\n")
            return 1
        v = _card_version(peer)
        if v is None:
            sys.stderr.write("bad card: its version is not a number\n")
            return 1
        # Every field first, then the same signature gate as connect, before
        # anything else: a v2 card must verify, a v1 card needs
        # --allow-unsigned. The fingerprint shown
        # and stored is RECOMPUTED from the key this accept is about to
        # install — never the card's own claim (a forged card can carry a
        # victim's real fingerprint over an attacker's key).
        err = _card_fields_error(peer, addr="optional")
        if err:
            sys.stderr.write(err + "\n")
            return 1
        real_fp, err = _card_signature_fp(peer, v, "--allow-unsigned" in rest)
        if err:
            sys.stderr.write(err + "\n")
            return 1
        if not re.match(r"^[a-z0-9][a-z0-9._-]{0,63}\Z", peer_fleet):
            sys.stderr.write("bad peer-fleet name\n")
            return 1
        # The petname is typed, not signed: bind it to the card's own (signed)
        # name, as connect binds its handle, so a stranger's valid card cannot
        # be accepted under the name of one of your devices or peers.
        if peer_fleet not in [n for n in (peer.get("fleet"), peer.get("user")) if n]:
            sys.stderr.write("refusing card: it names itself %s (user %s), not '%s' — "
                             "accept it under its own fleet name, and check with "
                             "the sender.\n"
                             % (_quoted(peer.get("fleet")), _quoted(peer.get("user")),
                                peer_fleet))
            return 1
        if peer.get("fingerprint") and peer["fingerprint"] != real_fp:
            sys.stderr.write("refusing card: its claimed fingerprint does not "
                             "match its key (tampering?)\n")
            return 1
        # This device's own names, read without writing anything.
        mine = _own_names()
        if mine is None:
            sys.stderr.write("cannot read this device's names from the daemon\n")
            return 1
        my_fleet = mine["fleet"]
        # connect's collision guards, here too and before any write: never one
        # of your own names, never over a device link, never a silent re-key.
        err, already = _fleet_petname_error(peer_fleet, real_fp, mine)
        if err:
            sys.stderr.write(err + "\n")
            return 1
        sys.stderr.write("peer fleet=%s device=%s fingerprint=%s signature %s\n"
                         % (_shown(peer.get("fleet")), _shown(peer.get("device")), real_fp,
                            "VERIFIED (v2)" if v >= 2
                            else "UNSIGNED (v1, --allow-unsigned)"))
        if v >= 2:
            sys.stderr.write("The signature shows this card was not changed after "
                             "it was signed; it does not show who made it.\n")
        sys.stderr.write("Confirm this fingerprint with the peer out-of-band "
                         "before trusting it.\n")
        if "--yes" not in rest:
            sys.stderr.write("re-run with --yes to install the key + link.\n")
            return 1
        # Every check has passed. Link outbound to them first (our mail lands
        # on THEIR in/<my_fleet>.sock; inbound_dir was checked up front): a
        # refused link writes nothing. Then the key line; should it fail
        # anyway, a new link is undone, as connect does.
        remote_in = os.path.join(peer["inbound_dir"], my_fleet + ".sock")
        req = {"op": "link", "device": peer_fleet, "fleet": True,
               "addr": peer.get("addr"), "remote_in": remote_in,
               "identity_file": os.path.join(state_root(), "keys", "fleet_ed25519"),
               "key_fp": real_fp}
        r = _call(req)
        if not r.get("ok"):
            sys.stderr.write(_err_text(r, "link failed") + "\n")
            return 1
        bad = _ensure_fleet_key()
        if not bad and "--no-authkey" not in rest and peer.get("pubkey"):
            try:
                st = _authkeys_add(peer["pubkey"], peer_fleet, peer.get("tailscale_ip"))
                sys.stderr.write("authorized_keys: %s\n" % st)
            except (ValueError, OSError) as e:
                bad = str(e)
        if bad:
            if not already:
                _call({"op": "unlink", "device": peer_fleet})
            sys.stderr.write("%s (the link was not kept)\n" % _err_text({"err": bad}))
            return 1
        print("federated with %s (fleet link%s). Grant identities with: "
              "communicate com8 grant %s <name>"
              % (peer_fleet, ", re-verified" if already else "", peer_fleet))
        return 0
    if sub == "revoke":
        if not rest:
            sys.stderr.write("usage: communicate com8 federate revoke <peer-fleet>\n")
            return 1
        peer_fleet = rest[0]
        st = _authkeys_remove(peer_fleet)
        _call({"op": "unlink", "device": peer_fleet})
        print("revoked %s (authorized_keys: %s, link removed)" % (peer_fleet, st))
        return 0
    if sub == "status":
        c = _call({"op": "card"})
        if c.get("ok"):
            card = c["card"]
            print("fleet=%s device=%s ip=%s fp=%s"
                  % (card["fleet"], card["device"], card.get("tailscale_ip"),
                     card.get("fingerprint")))
        g = _call({"op": "grants"})
        for f, names in sorted((g.get("grants") or {}).items()):
            print("  grant %-16s %s" % (f, ", ".join(names) or "(none)"))
        return 0
    sys.stderr.write("unknown federate subcommand: %s\n" % sub)
    return 1


# ---- move: relocate an agent-being to another device (CLI orchestration) ------

def _projects_dir():
    return os.path.join(os.environ.get("CLAUDE_CONFIG_DIR")
                        or os.path.expanduser("~/.claude"), "projects")


def _slug(p):
    return re.sub(r"[^A-Za-z0-9]", "-", p)


def _last_title(path):
    t = ""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for ln in f:
                if '"type":"custom-title"' in ln or '"type": "custom-title"' in ln:
                    try:
                        t = json.loads(ln).get("customTitle") or t
                    except Exception:
                        pass
    except OSError:
        pass
    return t


def _last_cwd(path):
    cwd = ""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for ln in f:
                m = re.search(r'"cwd":\s*"([^"]+)"', ln)
                if m:
                    cwd = m.group(1)
    except OSError:
        pass
    return cwd


def _find_transcript(name):
    """The transcript whose latest custom-title is `name` (newest wins) — the
    identity-in-the-artifact rule: the name lives inside the file."""
    import glob as _glob
    hits = []
    for f in _glob.glob(os.path.join(_projects_dir(), "*", "*.jsonl")):
        if _last_title(f) == name:
            hits.append((os.path.getmtime(f), f))
    if not hits:
        return None
    hits.sort(reverse=True)
    if len(hits) > 1:
        sys.stderr.write("note: %d transcripts named %r — using newest\n"
                         % (len(hits), name))
    return hits[0][1]


def _plain_addr_error(addr, copier):
    """_ssh_addr_error, narrowed for a verb that copies files to the address
    (`copier` says how): scp and rsync read `host:path`, so a colon, a
    bracket, a slash or a percent sign in the address would split it at the
    wrong place (`ssh://alice@host:dir/` copies to a host named `ssh`). The
    address must be a plain user@host."""
    bad = _ssh_addr_error(addr)
    if bad is None and not re.match(r"[A-Za-z0-9._@-]+\Z", addr):
        bad = ("address %s is not user@host: %s, which reads host:path, so use "
               "letters, digits and . _ - @ only (for an IPv6 literal, a port or "
               "an ssh:// address, add a Host alias in ~/.ssh/config)"
               % (_quoted(addr), copier))
    return bad


def _move_addr_error(addr):
    return _plain_addr_error(addr, "move copies with rsync")


def _ssh_run(target, script, timeout=30):
    r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                        "--", target, "bash -lc " + _shq(script)],
                       capture_output=True, text=True, timeout=timeout)
    return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()


def _shq(s):
    return "'" + s.replace("'", "'\\''") + "'"


def _cli_move(args):
    """communicate com8 move <name> <device> [--addr user@host] [--as NEW]
         [--spawn] [--fork] [--dry-run] [--allow-missing-workspace]
    Relocate an agent-being: transcript (rsync) + mailbox (staged merge) +
    identity (depart->proxy at origin, arrive->claim at target). The address
    survives: after the move, mail to <name> routes over the link."""
    name = dev = addr = as_name = None
    spawn = fork = dry = allow_missing_ws = False
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--addr" and i + 1 < len(args):
            addr = args[i + 1]; i += 2; continue
        if a == "--as" and i + 1 < len(args):
            as_name = args[i + 1]; i += 2; continue
        if a == "--spawn":
            spawn = True; i += 1; continue
        if a == "--fork":
            fork = True; i += 1; continue
        if a == "--dry-run":
            dry = True; i += 1; continue
        if a == "--allow-missing-workspace":
            allow_missing_ws = True; i += 1; continue
        if name is None:
            name = a
        elif dev is None:
            dev = a
        i += 1
    if not name or not dev:
        sys.stderr.write("usage: communicate com8 move <name> <device> "
                         "[--addr user@host] [--as NEW] [--spawn] [--fork] [--dry-run] "
                         "[--allow-missing-workspace]\n")
        return 1
    # A move's control ops are the slow kind (status measures every seat,
    # premove/depart/arrive touch the mailbox): 10s is the wrong default here.
    r = _move_run(lambda req: _call(req, timeout=60.0), name, dev, addr=addr,
                  as_name=as_name, spawn=spawn, fork=fork, dry=dry,
                  allow_missing_workspace=allow_missing_ws)
    # The report carries text the far host wrote (paths under its $HOME, its
    # arrive counts, its seat's answer): every line is shown, never raw.
    for ln in r.get("lines") or []:
        print(_shown_body(ln))
    if not r.get("ok"):
        sys.stderr.write(_shown_body(r.get("err") or "move failed").rstrip("\n") + "\n")
        return 1
    return 0


def _move_run(caller, name, dev, addr=None, as_name=None, spawn=False,
              fork=False, dry=False, allow_missing_workspace=False):
    """The move orchestration, shared by BOTH faces: the CLI passes the socket
    client as `caller`, the daemon passes its own op dispatch. One
    implementation, so `com8 move` and the MCP `move` tool can never drift.
    Returns {ok, err?, lines[], ...}."""
    report = []
    # Names/devices flow into ssh + rsync REMOTE paths (passed through the remote
    # login shell). Validate strictly so a crafted name can't inject a command.
    NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}\Z")  # \Z: `$` passes a final newline
    DEV_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
    if not NAME_RE.match(name):
        return {"ok": False, "err": "invalid agent name\n", "lines": report}
    if not DEV_RE.match(dev):
        return {"ok": False, "err": "invalid device name\n", "lines": report}
    if as_name is not None and not NAME_RE.match(as_name):
        return {"ok": False, "err": "invalid --as name (want [a-z0-9][a-z0-9._-])\n", "lines": report}
    if addr is not None:
        bad = _move_addr_error(addr)
        if bad:
            return {"ok": False, "err": "invalid --addr: %s\n" % bad, "lines": report}
    if fork and not as_name:
        return {"ok": False, "err": ("--fork needs --as <new-name>: two live claimants of one " "name on two devices would diverge silently\n"), "lines": report}

    pre = caller({"op": "premove", "name": name})
    if not pre.get("ok"):
        return {"ok": False, "err": ((pre.get("err") or "premove failed")), "lines": report}
    if pre.get("live") and not fork:
        return {"ok": False, "err": ("%s has a LIVE session here — stop it first, or --fork " "--as <new-name> to copy a snapshot\n" % name), "lines": report}
    transcript = _find_transcript(name)
    sid = os.path.basename(transcript)[:-6] if transcript else None
    lproj = _last_cwd(transcript) if transcript else None

    # The workspace is the material the agent works on -- pulled out here (before
    # the target probe) so the dry-run report can show what a real move would
    # check, not just what it will move.
    ws = pre.get("workspace") or {}
    ws_path = ws.get("path")
    ws_note = None

    # Resolve the ssh address: explicit --addr, or the link's stored addr.
    if not addr:
        st = caller({"op": "status"})
        if not st.get("ok"):
            # Don't let a daemon that didn't answer masquerade as "this device
            # has no address" — the move would refuse for the wrong reason.
            return {"ok": False, "lines": report,
                    "err": ("could not read com8 status (%s) — pass --addr "
                            "user@host" % (st.get("err") or "no reply"))}
        addr = ((st.get("links") or {}).get(dev) or {}).get("addr")
        if addr:
            # A stored address can come from a peer's card: the same rules.
            bad = _move_addr_error(addr)
            if bad:
                return {"ok": False, "lines": report,
                        "err": ("refusing the link address stored for %s: %s "
                                "(pass --addr user@host)\n" % (dev, bad))}
    if not addr:
        return {"ok": False, "err": ("no ssh address for %s (link it with --addr, or pass --addr here)" % dev), "lines": report}

    if dry:
        report.append("agent     : %s%s" % (name, " (LIVE - fork)" if pre.get("live") else ""))
        report.append("transcript: %s" % (transcript or "(none - mailbox-only identity)"))
        report.append("workspace : %s" % (ws_path or "(none recorded)"))
        report.append("mailbox   : %s lines, %s" % (pre.get("lines"), "no record of what was read"
                                                     if pre.get("cursor") is None else "cursor %s" % pre["cursor"]))
        report.append("target    : %s via %s" % (dev, addr))
        report.append("mode      : %s" % ("fork -> %s" % as_name if fork else "move (depart+arrive)"))
        return {"ok": True, "lines": report, "dry": True}

    # 1. probe the target: remote home + communicate + its com8 state root.
    rc, out, err = _ssh_run(addr, "printf 'H:%s\\n' \"$HOME\"; "
                                  "printf 'C:%s\\n' \"$(command -v communicate || "
                                  "ls \"$HOME/.local/bin/communicate\" 2>/dev/null | head -1)\"; "
                                  "printf 'S:%s\\n' \"$(communicate com8 statepath 2>/dev/null)\"")
    if rc != 0:
        return {"ok": False, "err": ("cannot reach %s (%s): %s" % (dev, addr, _shown(err, 500))), "lines": report}
    rhome = rcomm = rstate = ""
    for ln in out.splitlines():
        if ln.startswith("H:"):
            rhome = ln[2:]
        elif ln.startswith("C:"):
            rcomm = ln[2:]
        elif ln.startswith("S:"):
            rstate = ln[2:]
    if not rhome or not rcomm:
        return {"ok": False, "err": ("target %s lacks communicate on PATH — install it there first" % dev), "lines": report}
    if not rstate:
        rstate = rhome + "/.local/state/communicate/com8"

    # The workspace is the material the agent works on. Moving the mind without
    # the world produces an agent with a complete memory of a repository that
    # does not exist on the target -- so check, and refuse by default.
    if ws_path:
        wpath = ws_path
        home = os.path.expanduser("~")
        if wpath.startswith(home) and rhome != home:
            wpath = rhome + wpath[len(home):]
        # WSCHECK is a shell comment, not a command: over real ssh a bare bareword
        # would execute and spray "command not found" on stderr for no reason.
        rc, wout, werr = _ssh_run(addr, "# WSCHECK\nif [ -d %s ]; then "
                                        "printf 'WS:present\\n'; else printf 'WS:missing\\n'; fi"
                                  % _shq(wpath))
        # A failed probe is not evidence of an absent workspace: reporting a
        # transient ssh failure as "target has no workspace at X" sends the
        # operator to clone a repo that is probably already there.
        probed = (rc == 0)
        present = probed and "WS:present" in (wout or "")
        if not probed and not allow_missing_workspace:
            return {"ok": False, "lines": report,
                    "err": ("could not probe %s for the workspace at %s (ssh "
                            "exit %s: %s) -- refusing to move on a guess. Fix "
                            "the connection, or pass --allow-missing-workspace "
                            "to move anyway."
                            % (dev, wpath, rc, _shown((werr or "").strip()[-200:], 200)))}
        if not probed:
            ws_note = ("workspace : UNVERIFIED on %s (%s) -- the probe failed; "
                       "proceeding by request" % (dev, wpath))
        elif not present and not allow_missing_workspace:
            return {"ok": False, "lines": report,
                    "err": ("target %s has no workspace at %s -- the agent would "
                            "arrive with a memory of a repo that is not there. "
                            "Clone/checkout it there first, or pass "
                            "--allow-missing-workspace." % (dev, wpath))}
        elif not present:
            ws_note = ("workspace : MISSING on %s (%s) -- proceeding by request"
                       % (dev, wpath))
        else:
            ws_note = "workspace : %s%s" % (
                wpath, (" @ %s" % ws["ref"][:8]) if ws.get("ref") else "")

    target_name = as_name or name
    ssh_e = "ssh -o BatchMode=yes -o ConnectTimeout=8"

    # 2. transcript first (big + safe: the origin still owns the name).
    if transcript:
        rproj = lproj or rhome
        home = os.path.expanduser("~")
        if rproj.startswith(home) and rhome != home:
            rproj = rhome + rproj[len(home):]
        rdir = "%s/.claude/projects/%s" % (rhome, _slug(rproj))
        rc, _, err = _ssh_run(addr, "mkdir -p %s %s" % (_shq(rdir), _shq(rproj)))
        if rc != 0:
            return {"ok": False, "err": ("target prep failed: %s" % _shown(err, 500)), "lines": report}
        srcs = [transcript]
        side = os.path.join(os.path.dirname(transcript), sid)
        if os.path.isdir(side):
            srcs.append(side)
        rc = subprocess.run(["rsync", "-az", "-s", "-e", ssh_e] + srcs
                            + ["%s:%s/" % (addr, rdir)]).returncode
        if rc != 0:
            return {"ok": False, "err": ("transcript rsync failed\n"), "lines": report}
        if as_name:
            rec = json.dumps({"type": "custom-title", "customTitle": as_name,
                              "sessionId": sid})
            _ssh_run(addr, "printf '%s\\n' %s >> %s"
                     % ("%s", _shq(rec), _shq("%s/%s.jsonl" % (rdir, sid))))

    dep = {}
    if not fork:
        # 3. depart: atomically release + proxy home=dev. From here, new mail
        #    routes over the link (the target auto-claims on first delivery).
        dep = caller({"op": "depart", "name": name, "device": dev})
        if not dep.get("ok"):
            return {"ok": False, "err": ((dep.get("err") or "depart failed")), "lines": report}

    # 4. mailbox (now frozen at the origin): stage + merge on the target.
    merged = {"merged_delivered": 0, "merged_undelivered": 0}
    if os.path.exists(pre["mailbox"]):
        staged = "%s/staging-%s-inbox.jsonl" % (rstate, target_name)
        rc, _, err = _ssh_run(addr, "mkdir -p %s" % _shq(rstate))
        rc = subprocess.run(["rsync", "-az", "-s", "-e", ssh_e, pre["mailbox"],
                             "%s:%s" % (addr, staged)]).returncode
        if rc != 0:
            return {"ok": False, "err": ("mailbox rsync failed (mail stays at origin; " "identity already departed)\n"), "lines": report}
        # The record is the one depart reported as the name left (premove's
        # for an origin that does not report it). Without --cursor the name
        # arrives as one with no record of what it has read; a release that
        # does not know that takes it as 0.
        held = dep["cursor"] if "cursor" in dep else pre.get("cursor")
        record = "" if held is None else " --cursor %d" % int(held)
        rc, out, err = _ssh_run(addr, "%s com8 arrive %s --staged %s%s"
                                % (_shq(rcomm), _shq(target_name), _shq(staged), record), timeout=60)
        try:
            merged = json.loads(out.splitlines()[-1]) if out else merged
        except Exception:
            pass
        _ssh_run(addr, "rm -f %s" % _shq(staged))
        if rc != 0:
            return {"ok": False, "err": ("arrive on %s failed: %s %s" % (dev, _shown(out, 500), _shown(err, 500))), "lines": report}
    else:
        # No mailbox file — still claim the name on the target.
        _ssh_run(addr, "%s com8 arrive %s --staged /dev/null --cursor 0"
                 % (_shq(rcomm), _shq(target_name)))

    report.append("moved %s -> %s%s" % (name, dev,
          (" as %s" % as_name) if as_name else ""))
    if transcript:
        report.append("  transcript: %s:%s/" % (dev, rdir))
    if ws_note:
        report.append("  " + ws_note)
    report.append("  mailbox   : +%s delivered, +%s undelivered (deduped)"
          % (_shown("%s" % merged.get("merged_delivered")), _shown("%s" % merged.get("merged_undelivered"))))
    if not fork:
        report.append("  address   : %s now proxies here -> %s (mail keeps flowing)" % (name, dev))

    # 5. optionally resume it in a seat over the cross-device seat plane.
    if spawn and sid:
        r = caller({"op": "seat", "sub": "spawn",
                   "cmd": "claude --resume %s" % sid,
                   "cwd": rproj if transcript else None,
                   "device": dev, "name": target_name})
        if r.get("ok"):
            report.append("  seat      : resumed in %s" % _shown(r.get("seat")))
        else:
            report.append("  seat      : not spawned (%s) — resume there: claude --resume %s"
                  % (_err_text(r, "failed"), sid))
    elif sid:
        report.append("  resume    : (on %s) cd %s && claude --resume %s"
              % (dev, rproj if transcript else "~", sid))
    return {"ok": True, "lines": report, "name": name, "device": dev,
            "as": as_name, "merged": merged}


def _lstart_epoch(text):
    """`ps -o lstart=` text read in UTC, as Claude Code records its procStart
    ("Sat Nov 28 00:02:04 2026"), in seconds since the epoch; None if it is not
    such a time."""
    import calendar
    try:
        return float(calendar.timegm(time.strptime(" ".join(str(text).split()),
                                                   "%a %b %d %H:%M:%S %Y")))
    except (TypeError, ValueError, OverflowError):
        return None


def _process_started(pid):
    """When process `pid` started, in seconds since the epoch, or None when that
    cannot be read. Linux: /proc/PID/stat's starttime after /proc/stat's btime;
    elsewhere `ps -o lstart=` in UTC, which is how Claude Code measures its own
    procStart."""
    try:
        with open("/proc/%d/stat" % pid) as f:
            ticks = int(f.read().rsplit(")", 1)[1].split()[19])
        with open("/proc/stat") as f:
            btime = next(int(line.split()[1]) for line in f if line.startswith("btime "))
        return btime + ticks / float(os.sysconf("SC_CLK_TCK"))
    except (OSError, ValueError, IndexError, StopIteration):
        pass
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True,
                             text=True, timeout=5,
                             env=dict(os.environ, LC_ALL="C", TZ="UTC")).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return _lstart_epoch(out)


def _ancestor_chain(pid=None):
    """[(pid, command name)] for `pid` (default: this process's parent) and its
    parents, nearest first, from the process table as `com8 adopt` reads it;
    None when the table cannot be read."""
    try:
        out = subprocess.run(["ps", "-eo", "pid=,ppid=,comm="], capture_output=True,
                             text=True, timeout=5, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    parent, comm = {}, {}
    for line in out.splitlines():
        fields = line.split(None, 2)
        if len(fields) >= 2 and fields[0].isdigit() and fields[1].isdigit():
            parent[int(fields[0])] = int(fields[1])
            comm[int(fields[0])] = fields[2].strip() if len(fields) > 2 else ""
    chain, seen, pid = [], set(), (os.getppid() if pid is None else pid)
    while pid > 1 and pid not in seen and len(chain) < 64:
        seen.add(pid)
        chain.append((pid, comm.get(pid, "")))
        pid = parent.get(pid, 0)
    return chain


def _ancestor_pids(pid=None):
    """The pids of `_ancestor_chain`, nearest first; None when the table cannot
    be read."""
    chain = _ancestor_chain(pid)
    return None if chain is None else [p for p, _ in chain]


# Programs that may stand between a session and a pull typed in its shell
# without being another agent: shells and the wrappers a command line uses.
_SHELL_COMMANDS = frozenset(("sh", "bash", "zsh", "dash", "ksh", "mksh", "fish", "csh",
                             "tcsh", "env", "nohup", "timeout", "setsid", "stdbuf",
                             "nice", "time"))


def _shell_command(comm):
    return os.path.basename(str(comm or "")).lstrip("-") in _SHELL_COMMANDS


def _call(req, timeout=10.0):
    path = os.path.join(state_root(), "com8.sock")
    seat_send = req.get("op") == "seat" and req.get("sub") == "send"
    # Carry the control credential if one exists (harmless when the daemon isn't
    # enforcing it; required once a fleet link is active). Local file read —
    # the 0700 state dir means only this uid can see it.
    if "auth" not in req:
        try:
            with open(os.path.join(state_root(), "control.token")) as f:
                tok = f.read().strip()
            if tok:
                req = dict(req, auth=tok)
        except OSError:
            pass
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(path)
    except OSError:
        sys.stderr.write("com8 not running (no listener at %s)\n" % path)
        sys.exit(1 if seat_send else 2)
    buf = b""
    try:
        s.sendall((json.dumps(req) + "\n").encode("utf-8"))
        try:
            s.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    except socket.timeout:
        # The daemon took the connection and then said nothing in time — a big
        # fleet or one unresponsive pane can do that now that agents/status
        # measure every seat through tmux. An error the caller can print beats
        # a traceback out of a CLI.
        if seat_send:
            return com8_seat.submission_unknown()
        return {"ok": False, "err": "com8 did not answer in %gs (op %s)"
                                    % (timeout, req.get("op"))}
    except OSError as e:
        if seat_send:
            return com8_seat.submission_unknown()
        return {"ok": False, "err": "com8 connection failed: %s" % e}
    finally:
        s.close()
    line = buf.split(b"\n", 1)[0].strip()
    if not line:
        if seat_send:
            return com8_seat.submission_unknown()
        sys.stderr.write("no reply from com8\n")
        sys.exit(2)
    try:
        if seat_send:
            return _decode_seat_reply(line)
        return json.loads(line.decode("utf-8", "replace"))
    except ValueError:
        if seat_send:
            return com8_seat.submission_unknown()
        return {"ok": False, "err": "unparseable reply from com8: %s"
                                    % line[:200].decode("utf-8", "replace")}


STOP_WAIT_S = 20.0   # how long `com8 stop` waits for the daemon to exit


def _process_identity(pid):
    """What tells this pid's process from any later one given the same pid,
    while it runs: (start, uid, command). None once it has exited, a zombie
    included (an exited process not yet reaped holds no socket or lock);
    False when it cannot be read here."""
    if os.path.exists("/proc/self/stat"):
        # Linux: the kernel's own record. starttime is field 22, counted in
        # clock ticks after boot; the command name before it may hold spaces.
        try:
            with open("/proc/%d/stat" % pid, "rb") as f:
                fields = f.read().rsplit(b")", 1)[1].split()
            if fields[0] == b"Z":
                return None
            uid = os.stat("/proc/%d" % pid).st_uid
            with open("/proc/%d/cmdline" % pid, "rb") as f:
                command = f.read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
            return (fields[19].decode(), uid, command)
        except (FileNotFoundError, ProcessLookupError):
            return None
        except (OSError, IndexError):
            return False
    # Elsewhere ps: -ww so that no command is cut short, C locale for one
    # start format ("Tue Dec  1 05:45:36 2026", five words).
    try:
        out = subprocess.run(["ps", "-ww", "-o", "stat=,uid=,lstart=,command=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=5,
                             env=dict(os.environ, LC_ALL="C"))
    except (OSError, subprocess.SubprocessError):
        return False
    fields = out.stdout.split(None, 7)
    if out.returncode != 0 or not fields:
        return None
    if len(fields) < 7 or not fields[1].isdigit():
        return False
    if fields[0].startswith("Z"):
        return None
    return (" ".join(fields[2:7]), int(fields[1]), fields[7].strip() if len(fields) > 7 else "")


def _daemon_identity(pid):
    """The identity of this pid's process if it is a com8 process of this
    user, else None: that start, with the pid, is what is waited on."""
    ident = _process_identity(pid) if pid else None
    if ident and ident[1] == os.getuid() and "com8" in ident[2]:
        return ident
    return None


def _cli_stop(args):
    """Ask the daemon to stop, then wait until its process has exited and its
    control socket no longer answers, so an immediate start, or a restart by
    an upgrade, finds nothing left of it. The process is named by its pid and
    its start, read while it was known to be the daemon, so a later process
    given the same pid is not taken for it. The wait is bounded; the daemon
    is never signalled from here."""
    usage = "usage: communicate com8 stop [--timeout SEC]\n"
    wait_s = STOP_WAIT_S
    if args:
        try:
            if len(args) != 2 or args[0] != "--timeout":
                raise ValueError(args)
            wait_s = float(args[1])
            if not 0 < wait_s < float("inf"):
                raise ValueError(args)
        except ValueError:
            sys.stderr.write(usage)
            return 1
    root = state_root()
    sock = os.path.join(root, "com8.sock")
    # A daemon from before the stop reply carried its pid is named by its pid
    # file, which it removes while it shuts down: read it, and who runs at
    # that pid, first.
    try:
        with open(os.path.join(root, "daemon.pid")) as f:
            filed = int(f.read().strip())
    except (OSError, ValueError):
        filed = None
    if filed is not None and filed <= 1:
        filed = None
    filed_ident = _daemon_identity(filed)
    r = _call({"op": "stop"})
    if not r.get("ok"):
        print(json.dumps(r))
        return 1
    reply_pid = r.get("pid") if type(r.get("pid")) is int and r.get("pid") > 1 else None
    exited = False
    if reply_pid is None:
        pid, ident = filed, filed_ident
    else:
        # The daemon answers before it shuts down, so it still runs here. For
        # its pid file's pid, the identity read before the stop is kept: by
        # now that pid could name another process.
        pid = reply_pid
        ident = filed_ident if reply_pid == filed and filed_ident else _daemon_identity(reply_pid)
        exited = ident is None and _process_identity(reply_pid) is None
    lock = os.path.join(root, "daemon.lock")
    deadline = time.monotonic() + wait_s
    while True:
        if exited:
            gone = True
        elif ident:
            now = _process_identity(pid)
            gone = now is None or (now is not False and now[0] != ident[0])
        else:
            # Nothing names its process: the lock is the last thing it releases.
            gone = not os.path.isdir(lock)
        if gone:
            if probe(sock) != "live":
                print("stopped")
                return 0
            if ident or exited:
                # The process that was asked has exited, so another one answers.
                print("stopped%s; another com8 daemon now answers at %s, "
                      "perhaps restarted by a service manager" % (" (pid %d)" % pid if pid else "", sock))
                return 0
        if time.monotonic() >= deadline:
            what = ("the daemon (pid %d)" % pid) if ident else ("the daemon holding %s" % lock)
            sys.stderr.write(
                "com8 stop: %s was asked to stop and has not exited after %gs; "
                "nothing was signalled. Its log: %s. A new daemon cannot start "
                "until it has exited.\n" % (what, wait_s, os.path.join(root, "daemon.log")))
            return 1
        time.sleep(0.1)


def _human_status(st):
    self_ = st.get("self", {})
    u = self_.get("user") or {}
    who = ("@%s, " % u["handle"]) if u.get("handle") else "unclaimed, "
    out = ["com8 @ %s (%sv%s, pid %s)" % (self_.get("device"), who,
                                          self_.get("version"), self_.get("pid"))]
    for label, s in sorted((self_.get("socks") or {}).items()):
        out.append("  %-28s %-5s [%s]" % (label, s.get("state"), s.get("provenance")))
    idents = st.get("identities") or {}
    if idents:
        out.append("identities:")
        for n, e in sorted(idents.items()):
            out.append("  %-24s %s" % (n, e.get("sock", "")))
    parked = st.get("parked") or {}
    if parked:
        out.append("not answering (kept on file; release or rename them):")
        for n, e in sorted(parked.items()):
            out.append("  %-24s %s" % (n, e.get("err", "")))
    return "\n".join(out)


def _output_has_no_reader():
    """Whether what this process prints can reach nobody any more: its output
    is a pipe, socket or terminal whose other end has closed."""
    try:
        watch = select.poll()
        # Asked whether it can be written to, a closed far end is reported as
        # a hang-up or an error. POLLNVAL is what some systems say of a device
        # and means nothing here.
        watch.register(sys.stdout.fileno(), select.POLLOUT)
        return any(event & (select.POLLHUP | select.POLLERR) for _, event in watch.poll(0))
    except (AttributeError, OSError, ValueError):
        return False


def _printable(text, stream):
    """`text` as `stream` can write it, whatever it holds: a character that
    the stream's encoding cannot carry, such as a lone surrogate or a byte of
    another encoding that a sender passed on undecoded, becomes its backslash
    escape."""
    encoding = getattr(stream, "encoding", None) or "utf-8"
    try:
        return text.encode(encoding, "backslashreplace").decode(encoding)
    except (LookupError, UnicodeError):
        return text.encode("ascii", "backslashreplace").decode("ascii")


def _say(text):
    """Write `text` to standard error, and never fail: a pull that has printed
    its mail goes on to acknowledge it whatever has become of standard error,
    closed or with its reader gone. After a failure standard error is the
    null device, so that the interpreter does not fail on it as it exits.
    An interpreter started with no standard error has none to write to, and
    its descriptor 2 may since belong to another file, such as the pull's own
    connection: nothing is written and descriptor 2 is left alone."""
    if sys.stderr is None:
        return
    try:
        sys.stderr.write(text)
        sys.stderr.flush()
    except (AttributeError, OSError, ValueError):
        try:
            null = os.open(os.devnull, os.O_WRONLY)
            if null != 2:
                os.dup2(null, 2)
                os.close(null)
        except OSError:
            pass


def _wait_args(args, pull):
    """The (name, timeout) of a `wait` command line, or None when it is not one.

    The name comes before or after the options, and `--timeout` takes the
    word after it. A pull takes only the options it knows and a timeout of
    more than 0 and at most a day. A plain wait takes any finite number, and
    passes over an option it does not know and a second name, as it always
    has."""
    to, timed, names, rest = 60.0, False, [], list(args)
    while rest:
        a = rest.pop(0)
        if a == "--timeout":
            try:
                given = float(rest.pop(0))
            except (IndexError, ValueError):
                return None
            if given != given or abs(given) == float("inf") or (pull and not 0 < given <= 86400):
                return None
            if not timed:   # of two, the first, as it always was
                to, timed = given, True
        elif not a.startswith("-"):
            names.append(a)
        elif pull and a not in ("--unread", "--json", "--ack-on-stdin"):
            return None
    if not names or (pull and len(names) != 1):
        return None
    return names[0], to


def _cli_pull(name, to, as_json, ack_on_stdin, host=None):
    """`wait <name> --unread`: print the mail the name has not been given yet,
    and acknowledge it to the daemon only after it has been printed.

    The pull is at-least-once: the next pull hands over again the mail that
    was not acknowledged. Mail that could not be printed is not acknowledged;
    the command exits with status 1, and says why on its standard error unless
    nobody is left to read what it prints. Nor is mail that the program
    reading it could not pass on (--ack-on-stdin: that program writes a line
    `ok` to this command's input after it has read the mail); the command
    exits with status 3. A daemon started before the pull existed answers a
    plain wait: the command prints and acknowledges nothing of it, and exits
    with status 2. Without --json a character the output cannot carry is
    printed as its backslash escape, so that no message fails every pull.
    The command ends itself, with nothing taken, when nobody is left to read
    what it prints."""
    def refused(reply, code=1):
        if as_json:
            print(json.dumps(reply))
        else:
            _say(_err_text(reply, "timeout") + "\n")
        return code

    # What this command runs under, and its MCP server's host when it has one:
    # a claim by the session whose own pull this is is then not refused as
    # another agent's (_own_pull).
    req = {"op": "wait", "name": name, "timeout": to, "unread": True,
           "callers": [[p, c] for p, c in (_ancestor_chain() or [])]}
    if host is not None:
        req["host"] = host
    try:
        with open(os.path.join(state_root(), "control.token")) as f:
            tok = f.read().strip()
        if tok:
            req["auth"] = tok
    except OSError:
        pass
    path = os.path.join(state_root(), "com8.sock")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        try:
            s.connect(path)
        except OSError:
            return refused({"ok": False, "name": name,
                            "err": "com8 not running (no listener at %s)" % path}, 2)
        parts, end = [], time.monotonic() + to + 30
        try:
            s.sendall((json.dumps(req) + "\n").encode("utf-8"))
            # The sending side stays open: the acknowledgement goes back on it.
            while True:
                if _output_has_no_reader():
                    return 1
                ready, _, _ = select.select([s], [], [], 1.0)
                if not ready:
                    if time.monotonic() > end:
                        return refused({"ok": False, "name": name,
                                        "err": "com8 did not answer in %gs (op wait)" % (to + 30)})
                    continue
                chunk = s.recv(1 << 16)
                if not chunk:
                    break
                parts.append(chunk)
                if b"\n" in chunk:
                    break
        except OSError as e:
            return refused({"ok": False, "name": name, "err": "com8 connection failed: %s" % e}, 2)
        # The spaces the daemon writes while it waits come before the answer.
        line = b"".join(parts).split(b"\n", 1)[0].strip()
        if not line:
            return refused({"ok": False, "name": name,
                            "err": "com8 closed the connection before it answered (it may have been "
                                   "restarted); pull again"}, 2)
        try:
            reply = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            reply = None
        if not isinstance(reply, dict):
            return refused({"ok": False, "name": name, "err": "unparseable reply from com8: %s"
                                                              % line[:200].decode("utf-8", "replace")})
        if "more" not in reply and (reply.get("ok") or reply.get("err") == "timeout"):
            # A daemon that serves a pull says in `more` how much is left, in
            # every answer that hands mail over and in a timeout. One that
            # does not was started before the pull existed and answered a
            # plain wait: it took nothing and counts nothing as delivered, so
            # nothing is printed or acknowledged.
            return refused({"ok": False, "name": name,
                            "err": "the com8 daemon running here predates the pull of unread mail and answered a "
                                   "plain wait, so nothing was handed over or taken; restart it (com8 stop, then "
                                   "com8 start) and pull again. For a name with no record of what it has read, "
                                   "mail from before the restart is then counted in earlier, and com8 inbox "
                                   "shows it"}, 2)
        if not reply.get("ok"):
            return refused(reply)
        if ack_on_stdin:
            # Whatever was written to this command before it had printed
            # anything cannot be about the mail it is going to print.
            try:
                while select.select([sys.stdin], [], [], 0)[0] and os.read(sys.stdin.fileno(), 4096):
                    pass
            except (OSError, ValueError):
                pass
        try:
            if as_json:
                sys.stdout.write(json.dumps(reply) + "\n")
            else:
                # A message is printed whatever it holds. One that the output
                # could not carry would fail every pull, unacknowledged, and
                # hold back all the mail behind it.
                sys.stdout.write(_printable("".join(
                    "%s:\n%s\n" % (_shown(m.get("from_name") or "?"), _framed(m.get("text", "")))
                    for m in reply.get("messages", [])), sys.stdout))
            sys.stdout.flush()
        except (AttributeError, OSError, ValueError) as e:
            # Not printed, so not acknowledged. A reader that has gone is how a
            # caller ends; any other failure is said.
            gone = isinstance(e, BrokenPipeError) or _output_has_no_reader()
            # Nothing more can be printed either: keep the interpreter from
            # failing on that again.
            try:
                os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
            except (AttributeError, OSError, ValueError):
                pass
            if not gone:
                _say("the mail could not be printed (%s): it is not acknowledged, "
                     "and the next pull hands it over again\n" % e)
            return 1
        if not as_json:
            # Said on the way to the acknowledgement, and unable to stop it.
            if reply.get("note"):
                _say(reply["note"] + "\n")
            if reply.get("more"):
                _say("%d more unread; pull again\n" % reply["more"])
        passed_on = True
        if ack_on_stdin:
            said, end = b"", time.monotonic() + 8.0
            try:
                while b"\n" not in said and len(said) < 64:
                    left = end - time.monotonic()
                    if left <= 0 or not select.select([sys.stdin], [], [], left)[0]:
                        break
                    part = os.read(sys.stdin.fileno(), 64)
                    if not part:
                        break
                    said += part
            except (OSError, ValueError):
                pass
            passed_on = b"\n" in said and said.split(b"\n", 1)[0].strip() == b"ok"
        if passed_on:
            try:
                s.sendall(b'{"ack": true}\n')
            except OSError:
                passed_on = False   # it never reached the daemon
            else:
                # The daemon closes once it has counted the mail as delivered.
                # If it is slow to, the mail may be counted all the same:
                # reporting it as unacknowledged would have it withheld and
                # never handed over again. At worst it arrives twice.
                try:
                    s.settimeout(15.0)
                    while s.recv(4096):
                        pass
                except OSError:
                    pass
        # 3: the mail was printed and no acknowledgement was sent, so it is
        # not counted as delivered and the next pull hands it over again.
        return 0 if passed_on else 3
    finally:
        s.close()


def cli_call(argv):
    if not argv:
        sys.stderr.write("usage: com8.py call <op> [args...]\n")
        return 1
    op, args = argv[0], argv[1:]
    if op == "model":
        import model_connections
        return model_connections.main(args)
    # status and agents MEASURE: one tmux round trip per seated identity, plus
    # a socket probe each. On a fleet that adds up, so give them real slack
    # instead of the 10s default meant for a bookkeeping call.
    ROSTER_TIMEOUT = 60.0
    if op == "status":
        st = _call({"op": "status"}, timeout=ROSTER_TIMEOUT)
        if "--json" in args:
            print(json.dumps(st, indent=1))
        elif not st.get("ok"):
            sys.stderr.write(_err_text(st, "status failed") + "\n")
        else:
            print(_human_status(st))
        return 0 if st.get("ok") else 1
    if op == "stop":
        return _cli_stop(args)
    if op == "agents":
        r = _call({"op": "agents"}, timeout=ROSTER_TIMEOUT)
        if "--json" in args:
            print(json.dumps(r, indent=1))
        elif not r.get("ok"):
            sys.stderr.write(_err_text(r, "agents failed") + "\n")
        else:
            for a in r.get("agents", []):
                seat = ("  seat:" + a["seat"]) if a.get("seat") else ""
                print("%-22s %-6s %-8s%s" % (a["name"], a["kind"],
                                             a.get("state") or "-", seat))
        return 0 if r.get("ok") else 1
    if op == "wait":
        usage = ("usage: communicate com8 wait <name> [--unread [--ack-on-stdin]] [--timeout SEC] [--json]\n"
                 "  --unread: exit 3 = mail was printed and not acknowledged; it is handed over again\n"
                 "  --unread: exit 2 = no daemon served the pull: none is running, it went away, or it predates\n"
                 "            the pull and must be restarted\n")
        pull = "--unread" in args
        host = None
        if pull and "--mcp-session" in args:
            # Set by com8_wait's pull, to its MCP server's parent (as claim's).
            i = args.index("--mcp-session")
            value = args[i + 1] if i + 1 < len(args) else ""
            args = args[:i] + args[i + 2:]
            parents = _ancestor_pids()
            if not value.isdigit() or (parents is not None and int(value) not in parents):
                sys.stderr.write("--mcp-session needs a parent process of this command\n")
                return 1
            host = int(value)
        parsed = _wait_args(args, pull)
        if parsed is None:
            sys.stderr.write(usage)
            return 1
        name, to = parsed
        if pull:
            return _cli_pull(name, to, "--json" in args, "--ack-on-stdin" in args, host)
        # A plain wait: the daemon takes the timeout as it always has (0 is a
        # minute, a negative one ends at once).
        r = _call({"op": "wait", "name": name, "timeout": to}, timeout=max(to, 0.0) + 15)
        if "--json" in args:
            print(json.dumps(r))
        elif r.get("ok"):
            # Each body escaped and set apart from COM8's own lines.
            for m in r.get("messages", []):
                print("%s:" % _shown(m.get("from_name") or "?"))
                print(_framed(m.get("text", "")))
        else:
            sys.stderr.write(_err_text(r, "timeout") + "\n")
        return 0 if r.get("ok") else 1
    if op in ("claim", "release"):
        boxed = "--boxed" in args
        worktree = "--worktree" in args
        cwd = None
        if "--cwd" in args:
            i = args.index("--cwd")
            try:
                cwd = args[i + 1]
            except IndexError:
                sys.stderr.write("--cwd needs a path\n")
                return 1
            args = args[:i] + args[i + 2:]
        # Set only by the com8_claim MCP tool, to its server's parent pid: the
        # claim is that Claude Code session's claim for itself, and binds the
        # name to it. A claim typed in a shell, a Claude session's Bash tool
        # included, has no such flag and binds nothing.
        mcp_session = None
        unbound_note = None
        if op == "claim" and "--mcp-session" in args:
            i = args.index("--mcp-session")
            value = args[i + 1] if i + 1 < len(args) else ""
            if not value.isdigit() or int(value) <= 1:
                sys.stderr.write("--mcp-session needs the pid of the Claude Code process "
                                 "that runs the MCP server\n")
                return 1
            mcp_session = int(value)
            args = args[:i] + args[i + 2:]
            parents = _ancestor_pids()
            if parents is None:
                # Nothing proves which session asked: claim, and bind nothing.
                unbound_note = "the process table could not be read, so no session could be bound"
                mcp_session = None
            elif mcp_session not in parents:
                sys.stderr.write("--mcp-session %d is not a parent process of this command; only "
                                 "the com8_claim MCP tool sets it, for the session that runs its "
                                 "server\n" % mcp_session)
                return 1
        args = [a for a in args if a not in ("--boxed", "--worktree")]
        if not args:
            sys.stderr.write("usage: communicate com8 %s <name> "
                             "[--cwd DIR] [--worktree] [--boxed]\n" % op)
            return 1
        req = {"op": op, "name": args[0]}
        if op == "claim":
            if boxed:
                req["boxed"] = True
            if cwd:
                req["cwd"] = cwd
            if worktree:
                req["worktree"] = True
            if mcp_session is not None:
                req["mcp_session"] = mcp_session
        r = _call(req)
        if r.get("ok") and (mcp_session is not None or unbound_note) and not r.get("boxed"):
            # Printed, not written to stderr: the MCP tool returns what this
            # prints, and an agent told only "claimed" would wait for pushes.
            done = "was already claimed" if r.get("already") else "claimed"
            pull = "pull its mail with com8_wait and unread: true, or read it with com8_inbox"
            bound = r.get("bound")
            if unbound_note:
                print("%s %s, but %s: its mail is not pushed to this session. Until a claim from this "
                      "session binds it, %s" % (args[0], done, unbound_note, pull))
            elif "bound" not in r:
                print("%s %s, but the COM8 daemon that answered predates session binding, so no session "
                      "was bound and its mail is not pushed here. Restart the daemon (com8 stop, then "
                      "com8 start) and claim the name again; until then %s" % (args[0], done, pull))
            elif bound:
                print("%s %s; messages to it are pushed into this Claude Code session "
                      "(pid %s), which they wake when it is idle%s"
                      % (args[0], done, bound.get("pid"),
                         " (moved from the session in pid %s)" % r["moved_from"]
                         if r.get("moved_from") else ""))
            elif r.get("arrives"):
                # It reaches its agent another way: say which, not "pull".
                print("%s %s; %s: %s" % (args[0], done, r.get("unbound") or "no session is bound",
                                         r["arrives"]))
            else:
                print("%s %s. Its mail is not pushed to this session (%s): %s"
                      % (args[0], done, r.get("unbound") or "no Claude Code session", pull))
            return 0
        if r.get("ok"):
            if r.get("boxed"):
                print("claimed %s (boxed). Publish these from the container:" % args[0])
                print("  --publish-socket %s:/run/com8/agent.sock" % r.get("publish_in"))
                print("  --publish-socket %s:/run/com8/outbox.sock" % r.get("publish_out"))
            elif r.get("already"):
                # Say what actually happened: a claim that changed nothing must
                # not read like a fresh claim.
                wsp = (r.get("workspace") or {}).get("path")
                if r.get("workspace_recorded"):
                    print("%s was already claimed; recorded its workspace: %s"
                          % (args[0], wsp))
                elif cwd and wsp:
                    print("%s already claimed (workspace stays %s)" % (args[0], wsp))
                else:
                    print("%s already claimed (nothing changed)" % args[0])
            else:
                print("%s %s" % (op + ("ed" if op == "claim" else "d"), args[0]))
            return 0
        sys.stderr.write(_err_text(r, "failed") + "\n")
        # 4: another agent's execution holds the name. The MCP server then
        # keeps this session from reading or pulling the name's mail.
        return 4 if r.get("held") else 1
    if op == "describe":
        what = askfor = None
        if "--what" in args:
            what = args[args.index("--what") + 1]
        if "--ask-me-for" in args:
            askfor = args[args.index("--ask-me-for") + 1]
        names = [a for a in args if not a.startswith("--")
                 and a not in (what, askfor)]
        if not names or (what is None and askfor is None):
            sys.stderr.write("usage: communicate com8 describe <name> "
                             "[--what TEXT] [--ask-me-for TEXT]\n")
            return 1
        r = _call({"op": "describe", "name": names[0], "what": what,
                   "ask_me_for": askfor})
        if r.get("ok"):
            print("described %s: %s" % (r["name"], r["card"]["what"]))
            return 0
        sys.stderr.write(_err_text(r, "failed") + "\n")
        return 1
    if op == "send":
        literal = []
        if "--" in args:
            boundary = args.index("--")
            args, literal = args[:boundary], args[boundary + 1:]
        frm = "cli"
        explicit_from = "--from" in args
        empty_from = False
        if explicit_from:
            i = args.index("--from")
            try:
                frm = args[i + 1]
            except IndexError:
                sys.stderr.write("--from needs a value\n")
                return 1
            args = args[:i] + args[i + 2:]
            if not frm:
                # The daemon sends an empty sender as 'cli' (--from "$NAME" with NAME unset): say that, below.
                frm, explicit_from, empty_from = "cli", False, True
        args = args + literal
        if len(args) < 2:
            sys.stderr.write("usage: communicate com8 send <name> <message...> [--from NAME]\n")
            return 1
        r = _call({"op": "send", "to": args[0], "text": " ".join(args[1:]),
                   "from": frm})
        if r.get("ok"):
            print("routed: %s" % r.get("routed"))
            if r.get("from_unclaimed"):
                # Locally honest, globally false — the write succeeded, but
                # the return address does not exist, so a reply to it dies.
                # The daemon's answer carries no sender name: name the one
                # this command sent.
                if explicit_from:
                    sys.stderr.write(
                        "warning: --from %r is not claimed on this device, so a "
                        "reply addressed to that name will fail\n"
                        "         (claim it first: com8 claim %s)\n" % (frm, frm))
                else:
                    sys.stderr.write(
                        "warning: sent as %r (%s), which is not claimed "
                        "on this device, so a reply cannot reach you\n"
                        "         (com8 claim NAME, then send with --from NAME)\n"
                        % (frm, "--from was empty" if empty_from else "no --from given"))
            return 0
        sys.stderr.write(_err_text(r, "failed") + "\n")
        return 1
    if op in ("ask", "ask-strict"):
        literal = []
        if "--" in args:
            boundary = args.index("--")
            args, literal = args[:boundary], args[boundary + 1:]
        frm, timeout = "asker", 240.0
        want_json = "--json" in args
        strict = op == "ask-strict" or "--strict" in args
        error = None
        rest = []
        options = iter(args)
        for arg in options:
            if arg in ("--strict", "--json"):
                continue
            if arg == "--from":
                frm = next(options, "")
                if not Com8._NAME_RE.fullmatch(frm) or frm in Com8._RESERVED:
                    error = "invalid --from identity"
                    break
            elif arg == "--timeout":
                timeout = _ask_timeout(next(options, None))
                if timeout is None:
                    error = "invalid ask timeout"
                    break
            elif arg.startswith(("--strict=", "--json=", "--from=", "--timeout=")):
                # Never let a malformed option become question text or turn
                # an intended strict request into an ordinary ask.
                error = "invalid ask option format for " + arg.partition("=")[0]
                break
            else:
                rest.append(arg)
        rest.extend(literal)
        if not error and len(rest) < 2:
            error = ("usage: communicate com8 ask <name> [--from NAME] [--timeout SEC] "
                     "[--strict] [--json] -- <question...>")
        # The blocking ask holds the control connection; give the socket slack.
        # A separate op lets older daemons refuse strict asks before sending.
        local_device = None
        if not error and op == "ask-strict" and "@" in rest[0]:
            # The daemon's device can differ from the caller's environment.
            # The read-only user operation does not probe seats like status.
            info = _call({"op": "user"})
            local_device = info.get("device")
            if info.get("ok") is not True or not isinstance(local_device, str) or not local_device.strip():
                error = "cannot verify the local device before a qualified strict ask"
        if error:
            r = {"ok": False, "err": error}
        else:
            r = _call({"op": "ask-strict" if strict else "ask", "to": rest[0], "text": " ".join(rest[1:]),
                       "from": frm, "timeout": timeout}, timeout=timeout + 15)
            if local_device and r.get("ok"):
                device = rest[0].split("@", 1)[1]
                expected = None if device == local_device else device
                if "via" not in r or r["via"] != expected:
                    r = {"ok": False, "err": "strict reply route mismatch. Inspect the inbox before retrying"}
                else:
                    r["local_device"] = local_device
        if want_json:
            print(json.dumps(r))
        elif r.get("ok"):
            # The reply is the answerer's text: escaped, and set apart from
            # COM8's own lines so none of it can pass for one.
            label = "uncorrelated reply" if r.get("correlated") is False else "reply"
            print("%s from %s:" % (label, _shown(r.get("from") or rest[0])))
            print(_framed(r.get("reply", "")))
        else:
            sys.stderr.write(_err_text(r, "failed") + "\n")
        return 0 if r.get("ok") else 1
    if op == "reply":
        literal = []
        if "--" in args:
            boundary = args.index("--")
            args, literal = args[:boundary], args[boundary + 1:]
        frm = ""
        if "--from" in args:
            i = args.index("--from")
            try:
                frm = args[i + 1]
            except IndexError:
                sys.stderr.write("--from needs a value\n"); return 1
            args = args[:i] + args[i + 2:]
        args = args + literal
        if len(args) < 2:
            sys.stderr.write("usage: communicate com8 reply <token> <answer...> [--from NAME]\n")
            return 1
        r = _call({"op": "reply", "token": args[0], "text": " ".join(args[1:]),
                   "from": frm})
        if r.get("ok"):
            print("replied" + (" (resolved)" if r.get("resolved") else ""))
            return 0
        sys.stderr.write(_err_text(r, "failed") + "\n")
        return 1
    if op == "group":
        frm = "cli"
        if "--from" in args:
            i = args.index("--from")
            try:
                frm = args[i + 1]
            except IndexError:
                sys.stderr.write("--from needs a value\n"); return 1
            args = args[:i] + args[i + 2:]
        if len(args) < 2:
            sys.stderr.write("usage: communicate com8 group <n1,n2,...> <message...> [--from NAME]\n")
            return 1
        names = [x for x in args[0].split(",") if x]
        r = _call({"op": "group", "names": names, "text": " ".join(args[1:]),
                   "from": frm})
        print(json.dumps(r.get("results", {})))
        return 0 if r.get("ok") else 1
    if op == "notify":
        frm = ""
        if "--from" in args:
            i = args.index("--from")
            try:
                frm = args[i + 1]
            except IndexError:
                sys.stderr.write("--from needs a value\n"); return 1
            args = args[:i] + args[i + 2:]
        if not args:
            sys.stderr.write("usage: communicate com8 notify <reason...> [--from NAME]\n")
            return 1
        r = _call({"op": "notify", "reason": " ".join(args), "from": frm})
        print("notified" if r.get("ok") else _err_text(r))
        return 0 if r.get("ok") else 1
    if op in ("spawn", "fan", "consult"):
        options = args[:args.index("--")] if "--" in args else args
        if op == "spawn" and "--recheck" in options:
            names = [arg for arg in args if arg not in ("--json", "--recheck")]
            if len(names) != 1 or not Com8._NAME_RE.match(names[0]):
                sys.stderr.write("usage: com8 spawn NAME --recheck [--json]\n")
                return 1
            r = _call({"op": "spawn-recheck", "name": names[0]}, timeout=30)
            print(json.dumps(r) if "--json" in args else
                  ("%s -> %s (verified)" % (names[0], r["seat"]) if r.get("ok") else _err_text(r)))
            return 0 if r.get("ok") else 1
        # Only the Claude selector requests native session verification.
        # A raw command owns its startup, regardless of its executable name.
        cli = None
        cmd = None
        cwd = prefix = None
        n = 1
        timeout = 120.0
        want_json = "--json" in args
        worktree = False
        model_connection = None
        rest = []
        i = 0
        while i < len(args):
            a = args[i]
            if a == "--worktree":
                worktree = True; i += 1; continue
            if a == "--cli" and i + 1 < len(args):
                cli = args[i + 1]; i += 2; continue
            if a == "--model-connection" and (i + 1 >= len(args) or args[i + 1].startswith("--")):
                sys.stderr.write("--model-connection needs a value\n"); return 1
            if a == "--model-connection":
                model_connection = args[i + 1]; i += 2; continue
            if a == "--cwd" and i + 1 < len(args):
                cwd = args[i + 1]; i += 2; continue
            if a == "--prefix" and i + 1 < len(args):
                prefix = args[i + 1]; i += 2; continue
            if a == "--n" and i + 1 < len(args):
                n = int(args[i + 1]); i += 2; continue
            if a == "--timeout" and i + 1 < len(args):
                timeout = float(args[i + 1]); i += 2; continue
            if a == "--":
                cmd = " ".join(args[i + 1:]); break
            if a == "--json":
                i += 1; continue
            rest.append(a); i += 1
        # Resolve the launch command + adopt default from --cli.
        adopt = False
        name_arg = None
        missing_provider = None
        if op == "consult" and cmd is not None and cli in ("claude", "codex"):
            err = "consult cannot mix a provider selector with a raw command"
            if want_json:
                print(json.dumps({"ok": False, "err": err}))
            else:
                sys.stderr.write(err + "\n")
            return 1
        if model_connection is not None:
            if cmd is not None or cli not in ("claude", "codex"):
                sys.stderr.write("--model-connection requires --cli claude|codex and cannot accompany a raw command\n")
                return 1
            try:
                import model_connections
                cmd = model_connections.spawn_command(model_connection, cli)
                adopt = cli == "claude"
                if adopt:
                    name_arg = "-- --name"
            except (model_connections.ConnectionError, OSError, ValueError, KeyError, TypeError):
                sys.stderr.write("model connection unavailable or invalid; check com8 model list and client setup before spawning\n")
                return 1
        elif cmd is None and cli in ("claude", "codex"):
            # tmux and the daemon may predate the caller's PATH. Pin only
            # built-in selectors; command overrides are shell programs.
            import shutil
            adopt = cli == "claude"
            override = os.environ.get("COM8_%s_CMD" % cli.upper())
            if override is not None:
                cmd = override
            else:
                if adopt:
                    name_arg = "--name"
                executable = shutil.which(cli)
                if executable:
                    cmd = shlex.quote(os.path.abspath(executable))
                else:
                    missing_provider = ("%s executable not found on caller PATH. "
                                        "Install it or set COM8_%s_CMD." % (cli, cli.upper()))
                    if op != "consult":
                        if want_json:
                            print(json.dumps({"ok": False, "err": missing_provider}))
                        else:
                            sys.stderr.write(missing_provider + "\n")
                        return 1
                    # Allow an existing built-in consultant, never a command
                    # override or a named model connection.
                    cmd = ""
            if adopt and not missing_provider:
                # A com8-spawned worker must be able to RECEIVE com8 mail as
                # turns without a human clicking through a held-message dialog —
                # scoped to this agent's process, never the user's settings.
                if override is None or "crossSessionInbound" not in cmd:
                    cmd += " --settings '" + json.dumps(
                        {"crossSessionInbound": "accept"}) + "'"
        elif cmd is None and cli:
            cmd = cli  # a raw command name
        if not cmd and not missing_provider:
            sys.stderr.write("provide --cli claude|codex|<cmd> or `-- <command>`\n")
            return 1
        # Older daemons must reject adoption instead of typing /rename into
        # an unverified pane that could still be showing a trust dialog.
        request_op = op + "-verified" if adopt else op
        # An intermediate daemon could verify the launched Claude pane but
        # still accept a bare correlation ID as the answer. Require both.
        if op == "consult" and cli in ("claude", "codex"):
            request_op = "consult-" + cli
        if op == "spawn":
            if not rest:
                sys.stderr.write("usage: communicate com8 spawn <name> --cli claude|codex "
                                 "[--model-connection NAME] [--cwd DIR] [--worktree] [--json]\n")
                return 1
            req = {"op": request_op, "name": rest[0], "cmd": cmd, "cwd": cwd,
                   "adopt": adopt, "cli": cli, "worktree": worktree, "name_arg": name_arg}
            r = _call(req, timeout=60)
            if adopt and r.get("ok") and not want_json and not r.get("adopted"):
                reason = (r.get("adoption") or {}).get("status", "unconfirmed")
                sys.stderr.write("Claude adoption %s. Inspect the seat before dispatch.\n" % _shown(reason))
            print(json.dumps(r) if want_json
                  else (("%s -> %s" % (r.get("name"), r.get("seat")))
                        if r.get("ok") else _err_text(r)))
            return 0 if r.get("ok") else 1
        if op == "fan":
            req = {"op": request_op, "n": n, "cmd": cmd, "cli": cli,
                   "prefix": prefix or (rest[0] if rest else "worker"),
                   "cwd": cwd, "adopt": adopt, "name_arg": name_arg}
            r = _call(req, timeout=max(120, 30 * min(n, 32) + 15) if adopt else 120)
            print(json.dumps(r.get("group", [])) if not want_json else json.dumps(r))
            return 0 if r.get("ok") else 1
        if op == "consult":
            if not rest:
                sys.stderr.write("usage: communicate com8 consult <question...> "
                                 "--cli claude|codex [--timeout SEC] [--json]\n")
                return 1
            nm = "consult-" + (cli or "peer")
            req = {"op": request_op, "name": nm, "cmd": cmd, "cli": cli,
                   "text": " ".join(rest), "timeout": timeout, "adopt": adopt, "name_arg": name_arg,
                   "builtin": model_connection is None and cli in ("claude", "codex")
                              and "COM8_%s_CMD" % cli.upper() not in os.environ and "--" not in args}
            r = _call(req, timeout=timeout + 30)
            if request_op in ("consult-claude", "consult-codex") and not r.get("ok") and "unknown op" in str(r.get("err")):
                r["err"] = "running daemon lacks correlated %s consultation; upgrade before retrying" % cli
            if missing_provider and r.get("err") == "spawn needs a command (--cli or a command)":
                r["err"] = missing_provider
            print(json.dumps(r) if want_json
                  else (_framed(r.get("reply", "")) if r.get("ok") else _err_text(r)))
            return 0 if r.get("ok") else 1
    if op == "statepath":
        print(state_root())
        return 0
    if op == "restart":
        if not args:
            sys.stderr.write("usage: communicate com8 restart <name>\n")
            return 1
        # A pre-upgrade daemon could still retire a recycled bare pane.
        # Never retry its older operation, even when this one is unknown.
        r = _call({"op": "restart-guarded", "name": args[0]}, timeout=60)
        if not r.get("ok") and "unknown op" in str(r.get("err")):
            sys.stderr.write("running daemon lacks guarded restart; upgrade the daemon before retrying\n")
            return 1
        if r.get("ok"):
            print("restarted %s on %s" % (r["name"], r["seat"]))
            if r.get("previous") and not r.get("previous_killed"):
                print("previous pane %s was not retired by restart; check com8 seat ls --json"
                      % _shown(r["previous"]))
            return 0
        sys.stderr.write(_err_text(r, "failed") + "\n")
        return 1
    if op == "premove":
        if not args:
            sys.stderr.write("usage: communicate com8 premove <name> [--json]\n")
            return 1
        r = _call({"op": "premove", "name": args[0]})
        print(json.dumps(r))
        return 0 if r.get("ok") else 1
    if op == "depart":
        if len(args) < 2:
            sys.stderr.write("usage: communicate com8 depart <name> <device>\n")
            return 1
        # As long as a move waits for it: a depart may wait for the name's
        # mail to be handed over, and a shorter wait here could report a
        # failure for a name that then leaves.
        r = _call({"op": "depart", "name": args[0], "device": args[1]}, timeout=60.0)
        print(json.dumps(r))
        return 0 if r.get("ok") else 1
    if op == "arrive":
        name = args[0] if args else ""
        staged = cursor = None
        if "--staged" in args:
            staged = args[args.index("--staged") + 1]
        if "--cursor" in args:
            cursor = int(args[args.index("--cursor") + 1])
        if not name or staged is None:
            sys.stderr.write("usage: communicate com8 arrive <name> --staged <inbox.jsonl> [--cursor N]\n")
            return 1
        # No --cursor: the name had no record of what it had read.
        r = _call({"op": "arrive", "name": name, "staged": staged,
                   "cursor": cursor})
        print(json.dumps(r))
        return 0 if r.get("ok") else 1
    if op == "move":
        return _cli_move(args)
    if op == "seat":
        if not args:
            sys.stderr.write("usage: communicate com8 seat "
                             "{ls|spawn|send|read|state|wait|respond|bind|kill} ...\n")
            return 1
        sub, sargs = args[0], args[1:]
        req = {"op": "seat", "sub": sub}
        sock_to = 12.0
        if sub == "ls":
            if any(arg != "--json" for arg in sargs):
                sys.stderr.write("usage: com8 seat ls [--json]\n")
                return 1
            r = _call(req)
            if "--json" in sargs:
                print(json.dumps(r))
            else:
                for s in (r.get("seats") or []):
                    # A pane's title is whatever its program set (a far host's
                    # session included): shown, never raw.
                    print("%-7s %-12s %s" % (_shown(s["seat"]), _shown(s["cmd"]), _shown(s["title"])))
            return 0 if r.get("ok") else 1
        if sub == "spawn":
            cwd = winname = dev = None
            want_json = False
            rest = []
            i = 0
            while i < len(sargs):
                if sargs[i] == "--":
                    rest.extend(sargs[i + 1:]); break
                if sargs[i] == "--json":
                    want_json = True; i += 1; continue
                if sargs[i] in ("--cwd", "--name", "--device") and (
                        i + 1 >= len(sargs) or sargs[i + 1].startswith("--")):
                    sys.stderr.write("%s needs a value\n" % sargs[i]); return 1
                if sargs[i] == "--cwd" and i + 1 < len(sargs):
                    cwd = sargs[i + 1]; i += 2; continue
                if sargs[i] == "--name" and i + 1 < len(sargs):
                    winname = sargs[i + 1]; i += 2; continue
                if sargs[i] == "--device" and i + 1 < len(sargs):
                    dev = sargs[i + 1]; i += 2; continue
                if sargs[i].startswith("-"):
                    sys.stderr.write("Unknown seat option %s; quote the command or put its arguments after --\n" % sargs[i])
                    return 1
                rest.append(sargs[i]); i += 1
            if not rest:
                sys.stderr.write("usage: communicate com8 seat spawn <command...> "
                                 "[--cwd DIR] [--name WIN] [--device DEV] [--json] "
                                 "[-- command...]\n")
                return 1
            req.update({"cmd": " ".join(rest), "cwd": cwd, "name": winname,
                        "device": dev})
            r = _call(req, timeout=40)
            # A remote seat op returns the far daemon's own result: shown.
            print(json.dumps(r) if want_json else
                  _shown(r.get("seat")) if r.get("ok") else _err_text(r, "failed"))
            return 0 if r.get("ok") else 1
        if sub in ("send",):
            # A `--` after the seat separates the text, even text that is
            # exactly -h or --help; it is not typed.
            text_args = sargs[1:]
            if text_args[:1] == ["--"]:
                text_args = text_args[1:]
            if not sargs or not text_args:
                sys.stderr.write("usage: communicate com8 seat send <seat> [--] <text...>\n")
                return 1
            req.update({"seat": sargs[0], "text": " ".join(text_args)})
            r = com8_seat.submission_result(_call(req))
            if r.get("ok"):
                if r.get("screen_changed"):
                    print("sent (tmux acknowledged one Enter, screen changed, delivery unverified)")
                elif r.get("enter_acknowledged"):
                    print("sent (tmux acknowledged one Enter, delivery unverified)")
                else:
                    print("sent")
                return 0
            sys.stderr.write(_err_text(r, "failed") + "\n")
            return 2 if r.get("submission") == "unknown" else 1
        if sub == "read":
            raw = "--raw" in sargs
            lines = 40
            if "--lines" in sargs:
                lines = int(sargs[sargs.index("--lines") + 1])
            seatid = [a for a in sargs if not a.startswith("--")
                      and a != str(lines)][0] if sargs else ""
            req.update({"seat": seatid, "lines": lines, "raw": raw})
            r = _call(req)
            if "--json" in sargs:
                print(json.dumps(r))
                return 0 if r.get("ok") else 1
            if r.get("ok"):
                # A screen can hold what a capture keeps (C1 controls such as
                # U+009B and U+0085, bidi controls), and a far daemon writes the
                # whole string: always escaped. --raw only turns off redaction;
                # --json is how a tool takes the content.
                print(_shown_body(r.get("screen", "")))
                return 0
            sys.stderr.write(_err_text(r, "failed") + "\n")
            return 1
        if sub == "state":
            req["seat"] = sargs[0] if sargs else ""
            r = _call(req)
            print(_shown(r.get("state")) if r.get("ok") else _err_text(r, "failed"))
            return 0 if r.get("ok") else 1
        if sub == "wait":
            to = 120.0
            if "--timeout" in sargs:
                to = float(sargs[sargs.index("--timeout") + 1])
            req.update({"seat": sargs[0] if sargs else "", "timeout": to})
            r = _call(req, timeout=to + 15)
            print(json.dumps({k: r.get(k) for k in ("ok", "state", "sawbusy")}))
            return 0 if r.get("ok") else 1
        if sub == "respond":
            req.update({"seat": sargs[0] if sargs else "",
                        "decision": "deny" if "--deny" in sargs else "allow"})
            r = _call(req)
            print(_shown(r.get("responded")) if r.get("ok") else _err_text(r, "failed"))
            return 0 if r.get("ok") else 1
        if sub == "bind":
            relay = "--relay" in sargs
            pos = [a for a in sargs if a != "--relay"]
            if len(pos) < 2:
                sys.stderr.write("usage: communicate com8 seat bind <seat> <name> "
                                 "[--relay]\n")
                return 1
            req.update({"seat": pos[0], "name": pos[1], "relay": relay})
            r = _call(req)
            print(("bound (mail relay ON)" if relay else "bound")
                  if r.get("ok") else _err_text(r, "failed"))
            return 0 if r.get("ok") else 1
        if sub in ("kill", "interrupt"):
            req["seat"] = sargs[0] if sargs else ""
            r = _call(req)
            print("ok" if r.get("ok") else _err_text(r, "failed"))
            return 0 if r.get("ok") else 1
        sys.stderr.write("unknown seat op: %s\n" % sub)
        return 1
    if op in ("grant", "ungrant"):
        if len(args) < 2:
            sys.stderr.write("usage: communicate com8 %s <fleet> <name>\n" % op)
            return 1
        r = _call({"op": "grant" if op == "grant" else "revoke-grant",
                   "fleet": args[0], "name": args[1]})
        if r.get("ok"):
            print("%s: %s" % (r["fleet"], ", ".join(r.get("granted") or []) or "(none)"))
            return 0
        sys.stderr.write(_err_text(r, "failed") + "\n")
        return 1
    if op == "grants":
        r = _call({"op": "grants"})
        fleets = sorted(set(r.get("grants") or {}) | set(r.get("auto") or {}))
        for f in fleets:
            names = (r.get("grants") or {}).get(f) or []
            print("%-20s %s" % (f, ", ".join(names) or "(none)"))
            auto = (r.get("auto") or {}).get(f) or {}
            for n, exp in sorted(auto.items()):
                hrs = max(0, int((exp - time.time()) / 3600))
                # A return path, not a human grant — shown so "who can reach me"
                # is honest; revoke with: communicate com8 ungrant <fleet> <name>
                print("  %-18s (auto, ~%dh left)" % (n, hrs))
        return 0 if r.get("ok") else 1
    if op == "card":
        r = _call({"op": "card"})
        if r.get("ok"):
            print(json.dumps(r["card"], indent=1) if "--json" in args
                  else _encode_card(r["card"]))
            return 0
        sys.stderr.write(_err_text(r, "failed") + "\n")
        return 1
    if op == "user":
        r = _call({"op": "user"})
        if not r.get("ok"):
            sys.stderr.write(_err_text(r, "failed") + "\n")
            return 1
        if "--json" in args:
            print(json.dumps(r, indent=1))
            return 0
        u = r.get("user")
        if u:
            disp = (" (%s)" % u["display"]) if u.get("display") else ""
            print("@%s%s — device %s, daemon v%s [source: %s]"
                  % (u.get("handle"), disp, r.get("device"),
                     r.get("version"), r.get("source")))
        else:
            print("unclaimed — no user on this fabric yet; the wire falls back "
                  "to %r [%s]. Claim a handle: communicate com8 init"
                  % (r.get("effective"), r.get("source")))
        return 0
    if op == "init":
        handle = display = None
        force = "--force" in args
        try:
            if "--handle" in args:
                handle = args[args.index("--handle") + 1]
            if "--display" in args:
                display = args[args.index("--display") + 1]
        except IndexError:
            sys.stderr.write("--handle/--display need a value\n")
            return 1
        if not handle and sys.stdin.isatty():
            cur = _call({"op": "user"})
            if (cur.get("user") or {}).get("handle") and not force:
                print("already claimed as @%s (re-run with --force to change)"
                      % cur["user"]["handle"])
                return 0
            print("Your handle names YOU — every device and agent here hangs "
                  "under it,\nand other people reach your agents as "
                  "<agent>@<handle>.\nLowercase letters, digits, hyphen; max "
                  "32. This claim is local — no server involved.\nIf you "
                  "already claimed a handle on another device, type the SAME "
                  "one.")
            try:
                handle = input("  handle> ").strip().lstrip("@")
                if display is None:
                    display = input("  display name (optional)> ").strip() or None
            except (EOFError, KeyboardInterrupt):
                print()
                return 1
        if not handle:
            sys.stderr.write("usage: communicate com8 init --handle H "
                             "[--display NAME] [--force]\n")
            return 1
        r = _call({"op": "user-set", "handle": handle.lstrip("@"),
                   "display": display, "force": force, "via": "cli"})
        if r.get("ok"):
            u = r.get("user") or {}
            print("claimed @%s%s — user.json written; the handle now rides "
                  "every card and status"
                  % (u.get("handle"), (" (%s)" % u["display"])
                     if u.get("display") else ""))
            return 0
        sys.stderr.write(_err_text(r, "failed") + "\n")
        return 1
    if op == "board":
        # The fabric's front end — a VIEW over the measured ops, extracted to
        # its own module (com8.py must not grow a renderer).
        try:
            import com8_board
        except ModuleNotFoundError as error:
            if error.name != "com8_board":
                raise
            sys.stderr.write("The historical COM8 board is not included in this core installation. "
                             "Use com8 bus dashboard for the bus interface.\n")
            return 1
        return com8_board.main(args)
    if op == "pair":
        return _cli_pair(args)
    if op == "adopt":
        if "--pane" in args:
            import argparse
            parser = argparse.ArgumentParser(prog="com8 adopt")
            parser.add_argument("name")
            parser.add_argument("--pane", required=True)
            parser.add_argument("--socket", help="exact tmux socket path; defaults to the caller's server")
            options = parser.parse_args(args)
            try:
                result = com8_seat.adopt_pane(options.name, options.pane, sessions_dir(),
                                              socket_path=options.socket)
            except (com8_seat.SeatError, OSError, subprocess.SubprocessError) as error:
                sys.stderr.write("adopt: %s\n" % error)
                return 1
            if result.get("ok"):
                print("session in %s adopted '%s' (its sidecar confirms)" % (options.pane, options.name))
                return 0
            sys.stderr.write(_err_text(result, "adoption unconfirmed") + "\n")
            return 2 if result.get("sent") or result.get("submission") == "unknown" else 1
        return _cli_adopt(args)
    if op == "connect":
        return _cli_connect(args)
    if op == "federate":
        return _cli_federate(args)
    if op in ("link", "unlink"):
        if not args:
            sys.stderr.write("usage: communicate com8 %s <device> [--addr user@host] [--sock path] [--check]\n" % op)
            return 1
        if op == "link" and "--check" in args:
            r = _call({"op": "link-check", "device": args[0]}, timeout=20)
            if "--json" in args:
                print(json.dumps(r, indent=1))
            elif r.get("ok") and r.get("legacy_peer"):
                print("link %s: transport up, %d ms — far daemon predates the "
                      "measured handshake (upgrade it: com8 pair)"
                      % (args[0], r.get("rtt_ms", -1)))
            elif r.get("ok") and r.get("far_device"):
                # The far daemon wrote these: shown, never printed raw.
                who = (", @%s" % _shown(r["far_user"])) if r.get("far_user") else ""
                print("link %s: round trip %d ms (far: %s, v%s%s)"
                      % (args[0], r.get("rtt_ms", -1), _shown(r.get("far_device")),
                         _shown(r.get("far_version")), who))
            elif r.get("ok"):
                # A fleet peer answers a bare pong (no roster oracle for
                # foreign operators) — the measurement is the whole story.
                print("link %s: round trip %d ms (transport up)"
                      % (args[0], r.get("rtt_ms", -1)))
            else:
                # A far daemon's own error text can come back here: shown.
                sys.stderr.write(_err_text(r, "link check failed") + "\n")
            return 0 if r.get("ok") else 1
        req = {"op": op, "device": args[0]}
        if "--sock" in args:
            try:
                req["sock"] = args[args.index("--sock") + 1]
            except IndexError:
                sys.stderr.write("--sock needs a value\n")
                return 1
        if "--addr" in args:
            try:
                req["addr"] = args[args.index("--addr") + 1]
            except IndexError:
                sys.stderr.write("--addr needs a value\n")
                return 1
        if "--print-cmd" in args:
            req["print_cmd"] = True
        if "--allow-seats" in args:
            req["allow_seats"] = True
        if "--revoke-seats" in args:
            req["allow_seats"] = False
        if "--fleet" in args:
            req["fleet"] = True
        if "--repoint" in args:
            req["repoint"] = True
        for flag, key in (("--remote-in", "remote_in"),
                          ("--identity-file", "identity_file"),
                          ("--key-fp", "key_fp")):
            if flag in args:
                try:
                    req[key] = args[args.index(flag) + 1]
                except IndexError:
                    sys.stderr.write("%s needs a value\n" % flag)
                    return 1
        r = _call(req)
        if r.get("ok") and r.get("cmd"):
            print(" ".join(r["cmd"]))
            return 0
        if r.get("ok"):
            seatnote = ""
            if "allow_seats" in r:
                seatnote = " (seats %s)" % ("granted" if r["allow_seats"] else "denied")
            print("%sed %s%s" % (op, args[0], seatnote))
            return 0
        sys.stderr.write(_err_text(r, "failed") + "\n")
        return 1
    sys.stderr.write("unknown op: %s\n" % op)
    return 1


def cli_retitle(argv):
    """Dormant rename-sync (beam's method): append a custom-title record to a
    transcript so the session carries the fabric name when next resumed."""
    if len(argv) != 2:
        sys.stderr.write("usage: com8.py retitle <transcript.jsonl|session-uuid> <name>\n")
        return 1
    target, name = argv
    path = target
    if not os.path.exists(path):
        import glob
        base = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR")
                            or os.path.expanduser("~/.claude"), "projects")
        hits = glob.glob(os.path.join(base, "*", target + ".jsonl"))
        if not hits:
            sys.stderr.write("no transcript found for %s\n" % target)
            return 1
        path = hits[0]
    sid = os.path.basename(path)[:-len(".jsonl")]
    rec = {"type": "custom-title", "customTitle": name, "sessionId": sid}
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")
    print("retitled %s -> %s" % (sid, name))
    return 0


def main():
    if len(sys.argv) < 2:
        sys.stderr.write("usage: com8.py {daemon|call|retitle|selfname [--json]|sockdir [--json]} ...\n")
        sys.exit(1)
    # A device name COM8 will not use stops whatever needed it, with one line that says why (a daemon start writes it
    # to daemon.log), never a traceback.
    try:
        _main(sys.argv[1])
    except DeviceNameError as error:
        sys.stderr.write("com8: %s\n" % error)
        sys.exit(1)


def _main(mode):
    if mode == "daemon":
        Com8().run()
    elif mode == "selfname":
        # Reads only: a setup preview and doctor show the name a start would
        # take (or keep) without saving it.
        name, source = resolve_device()
        if "--json" in sys.argv[2:]:
            print(json.dumps({"device": name, "source": source}))
        else:
            print(name)
    elif mode == "sockdir":
        # Reads only, like selfname: where a start would bind COM8's sockets.
        d, source = resolve_sock_dir()
        if "--json" in sys.argv[2:]:
            print(json.dumps({"sock_dir": d, "source": source}))
        else:
            print(d)
    elif mode == "retitle":
        sys.exit(cli_retitle(sys.argv[2:]))
    elif mode == "call":
        sys.exit(cli_call(sys.argv[2:]))
    else:
        sys.stderr.write("unknown mode: %s\n" % mode)
        sys.exit(1)


if __name__ == "__main__":
    main()
