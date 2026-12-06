#!/usr/bin/env python3
"""Run the reference bus broker on loopback with a controllable clock, for tests.

    python3 scripts/bus-test-clock.py [--port 0] [--clock-port 0] [--state-dir DIR]
                                      [--env KEY=VALUE ...] [--frozen] [--ready-file PATH]

Prints one JSON line when both servers are listening:

    {"url": "http://127.0.0.1:PORT", "admin_token": "...", "clock_url": "http://127.0.0.1:CPORT",
     "state_dir": "...", "pid": N}

and serves until SIGINT or SIGTERM. The broker's /v1 API is the unmodified lib/bus_broker.py; only
its clock is injected. The clock-control port speaks the test-only protocol that
docs/BUS-PROTOCOL-V1.md defines for conformance runs:

    GET  /now                      -> {"now": <epoch seconds>}
    POST /advance {"seconds": N}   -> {"now": <epoch seconds>}   (N >= 0; time never moves backwards)
    POST /restart                  -> {"restarted": true}         (rebuild the broker from its state dir; a restart
                                                                  that fails answers 500 {"restarted": false})

By default the clock runs in real time plus an offset that /advance increases; --frozen holds it still
except for /advance. Everything binds to 127.0.0.1. This is a test fixture: never expose it.
"""

import argparse
import json
import os
import shutil
import signal
import socketserver
import sys
import tempfile
import threading
import time
import http.server
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAX_ADVANCE = 10 * 365 * 86400


class TestClock:
    """Monotonic test time: real time plus an offset, or a frozen instant."""

    def __init__(self, frozen, start=None):
        self._lock = threading.Lock()
        self._frozen = frozen
        self._offset = 0.0
        self._fixed = float(start if start is not None else time.time())
        if not frozen and start is not None:
            self._offset = float(start) - time.time()
        self._last = 0.0

    def now(self):
        with self._lock:
            value = self._fixed if self._frozen else time.time() + self._offset
            # Never let a caller observe time running backwards.
            self._last = max(self._last, value)
            return self._last

    def advance(self, seconds):
        with self._lock:
            if self._frozen:
                self._fixed += seconds
            else:
                self._offset += seconds
        return self.now()


class Harness:
    def __init__(self, broker_module, state_dir, host, port, clock):
        self.bus = broker_module
        self.state_dir = state_dir
        self.host = host
        self.port = port
        self.clock = clock
        self.lock = threading.Lock()
        self.server = None
        self.thread = None
        self.broker = None
        self._start()

    def _start(self):
        self.broker = self.bus.Broker(self.state_dir, clock=self.clock.now)
        server = self.bus.BusHTTPServer((self.host, self.port), self.bus.handler_factory(self.broker))
        self.port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.server, self.thread = server, thread

    def restart(self):
        with self.lock:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(5)
            self._start()

    def stop(self):
        with self.lock:
            if self.server is not None:
                self.server.shutdown()
                self.server.server_close()
                self.server = None


class ControlServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        # HTTPServer.server_bind resolves its address with getfqdn; a loopback test fixture must never wait
        # on reverse DNS (the broker's own server makes the same choice).
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def control_handler(harness, clock):
    class Control(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, fmt, *args):
            return

        def _send(self, status, data):
            payload = json.dumps(data).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            if self.path == "/now":
                return self._send(200, {"now": clock.now()})
            return self._send(404, {"error": "not found"})

        def do_POST(self):
            try:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8")) if 0 < length <= 4096 else {}
            except (ValueError, UnicodeError):
                return self._send(400, {"error": "invalid JSON body"})
            if self.path == "/advance":
                seconds = body.get("seconds") if isinstance(body, dict) else None
                if (isinstance(seconds, bool) or not isinstance(seconds, (int, float))
                        or not 0 <= seconds <= MAX_ADVANCE):
                    return self._send(400, {"error": "seconds must be a number from 0 to %d" % MAX_ADVANCE})
                return self._send(200, {"now": clock.advance(float(seconds))})
            if self.path == "/restart":
                try:
                    harness.restart()
                except Exception as exc:  # noqa: BLE001 - reported to the caller, which must not see a restart
                    return self._send(500, {"restarted": False, "error": "%s: %s" % (type(exc).__name__, exc)})
                return self._send(200, {"restarted": True})
            return self._send(404, {"error": "not found"})

    return Control


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--host", default="127.0.0.1", help="loopback address for both servers")
    parser.add_argument("--port", type=int, default=0, help="broker port (0 picks a free one)")
    parser.add_argument("--clock-port", type=int, default=0, help="clock-control port (0 picks a free one)")
    parser.add_argument("--state-dir", help="broker state directory (default: a fresh temporary one, removed at exit)")
    parser.add_argument("--keep", action="store_true", help="keep a temporary state directory at exit")
    parser.add_argument("--start", type=float, help="initial clock value in epoch seconds (default: now)")
    parser.add_argument("--frozen", action="store_true", help="hold the clock still except for /advance")
    parser.add_argument("--env", action="append", default=[], metavar="KEY=VALUE",
                        help="broker configuration, applied before it starts (repeatable)")
    parser.add_argument("--lib", default=str(ROOT / "lib"), help="directory containing bus_broker.py")
    parser.add_argument("--ready-file", help="also write the ready JSON line to this file")
    args = parser.parse_args(argv)

    for item in args.env:
        key, sep, value = item.partition("=")
        if not sep or not key:
            parser.error("--env takes KEY=VALUE")
        os.environ[key] = value
    # Under python3 -I PYTHONDONTWRITEBYTECODE is ignored; never write a __pycache__ into the broker's lib/.
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(args.lib).resolve()))
    import bus_broker  # noqa: E402  (imported after the configuration it reads)

    temporary = args.state_dir is None
    state_dir = Path(args.state_dir) if args.state_dir else Path(tempfile.mkdtemp(prefix="bus-test-clock-"))
    clock = TestClock(args.frozen, args.start)
    harness = Harness(bus_broker, state_dir, args.host, args.port, clock)
    control = ControlServer((args.host, args.clock_port), control_handler(harness, clock))
    threading.Thread(target=control.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    ready = {"url": "http://%s:%d" % (args.host, harness.port), "admin_token": harness.broker.admin_token,
             "clock_url": "http://%s:%d" % (args.host, control.server_address[1]),
             "state_dir": str(state_dir), "pid": os.getpid()}
    line = json.dumps(ready)
    if args.ready_file:
        # The line holds the operator token: write it for this user only, and in one piece.
        partial = Path(args.ready_file + ".partial")
        with os.fdopen(os.open(str(partial), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as handle:
            handle.write(line + "\n")
        os.replace(str(partial), args.ready_file)
    print(line, flush=True)

    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    try:
        while not stop.wait(0.5):
            pass
    finally:
        control.shutdown()
        control.server_close()
        harness.stop()
        if temporary and not args.keep:
            shutil.rmtree(state_dir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
