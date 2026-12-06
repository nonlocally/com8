#!/usr/bin/env python3
"""End-to-end test of the bus /v1 conformance suite against throwaway reference brokers on loopback.

1. Local mode: one broker (scripts/bus-test-clock.py) and the whole suite twice against it, with the clock hook and
   this repository's lib/ as --client-lib, so reruns against one server and the released-client checks are covered;
   then once more without --clock-url, where every check that needs the clock or a restart must SKIP.
2. Gateway mode: a broker with a gateway credential and chat readers, and the suite with the matching
   --gateway-secret and --chat-reader options and --gateway-required-everywhere (the reference broker requires the
   credential on every route); every browser and chat-bridge check must run and pass.
3. Migration manifest: a seeding run (--seed-out), a restart, then two verifying runs (--seed-in) against the same
   broker; X20 and then X21-X29 must pass every time, since verification can be repeated.
4. A liar server that answers 200 {"ok": true, "is_admin": true} to everything (so that it passes the operator
   preflight) must turn the suite RED (exit status 1) through FAILs, never ERRORs: a check that reads a member the
   server did not send fails.

A check marked as a known defect of the reference broker must report XFAIL wherever it runs.

Secrets reach the suite as --admin-token=VALUE and --gateway-secret=VALUE, because a generated token can begin with
"-". Nothing outside a temporary directory is written, and every server binds to 127.0.0.1.
"""
import http.server
import importlib.util
import json
import os
from pathlib import Path
import secrets
import signal
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
SUITE = ROOT / "scripts" / "bus-conformance.py"
WRAPPER = ROOT / "scripts" / "bus-test-clock.py"
RUN_TIMEOUT = 300
# Chat readers as the broker is configured with them, and as the suite is told about them.
CHAT_READERS = {
    "owui.4f9a3c1e-0b6d-4e2a-9c7f-1d2e3f4a5b6c": {"identity": "conformance-chat-a", "buses": ["general"]},
    "conformance-web-a": {"identity": "conformance-chat-a", "buses": ["general"]},
    "owui.7c1d2e3f-4a5b-4c6d-8e9f-0a1b2c3d4e5f": {"identity": "conformance-chat-b", "buses": ["general"]},
}


def load_registry():
    """The suite's checks: what each needs, and which are known defects (read from the module, running nothing)."""
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("bus_conformance_under_test", SUITE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    checks = module.REGISTRY.checks
    return ({cid: set(check.needs) for cid, check in checks.items()},
            {cid for cid, check in checks.items() if check.known_defect})


NEEDS, KNOWN_DEFECTS = load_registry()


class Broker:
    """scripts/bus-test-clock.py in its own process group, with a temporary state directory."""

    def __init__(self, workdir, env=()):
        self.ready = Path(workdir) / ("ready-%s.json" % secrets.token_hex(4))
        self.log = open(Path(workdir) / (self.ready.stem + ".log"), "w")
        command = [sys.executable, "-I", str(WRAPPER), "--ready-file", str(self.ready)]
        for item in env:
            command += ["--env", item]
        self.process = subprocess.Popen(command, stdout=self.log, stderr=subprocess.STDOUT, start_new_session=True)
        deadline = time.time() + 30
        while not (self.ready.exists() and self.ready.stat().st_size):
            if self.process.poll() is not None or time.time() > deadline:
                self.stop()
                raise RuntimeError("bus-test-clock.py did not start: %s" % Path(self.log.name).read_text()[-2000:])
            time.sleep(0.05)
        self.info = json.loads(self.ready.read_text())

    def stop(self):
        try:
            os.killpg(self.process.pid, signal.SIGTERM)
            self.process.wait(15)
        except ProcessLookupError:
            pass
        except subprocess.TimeoutExpired:
            os.killpg(self.process.pid, signal.SIGKILL)
            self.process.wait(5)
        self.log.close()


class Liar(http.server.BaseHTTPRequestHandler):
    """Answers 200 {"ok": true, "is_admin": true} to every request, whatever it asks."""

    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):
        return

    def answer(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        body = b'{"ok": true, "is_admin": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = answer


class LiarServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        # Never wait on reverse DNS for a loopback fixture.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class ConformanceSuiteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="bus-conformance-test-")
        self.addCleanup(self.tmp.cleanup)

    def broker(self, env=()):
        broker = Broker(self.tmp.name, env)
        self.addCleanup(broker.stop)
        return broker

    def suite(self, url, *args, label):
        report = Path(self.tmp.name) / ("report-%s.json" % secrets.token_hex(4))
        completed = subprocess.run([sys.executable, "-I", str(SUITE), "--url", url, "--json", str(report)] + list(args),
                                   capture_output=True, text=True, timeout=RUN_TIMEOUT)
        summary = [line for line in completed.stdout.splitlines() if line.startswith("bus-conformance ")]
        print("%s: %s" % (label, summary[-1] if summary else "no summary (exit %d)" % completed.returncode),
              file=sys.stderr, flush=True)
        results = {}
        if report.exists():
            results = {row["id"]: row["status"] for row in json.loads(report.read_text())["results"]}
        return completed, results

    def assert_green(self, completed, results, label):
        bad = {cid: status for cid, status in results.items() if status in ("FAIL", "ERROR")}
        self.assertEqual(completed.returncode, 0, "%s must be GREEN; failing: %s\n%s\n%s"
                         % (label, bad, completed.stdout[-4000:], completed.stderr[-2000:]))
        self.assertEqual(set(results), set(NEEDS), "%s must run every check" % label)

    def assert_statuses(self, results, wanted, label):
        """wanted(needs) -> the status each check must have, or None for any. A known defect of the reference that
        runs reports XFAIL instead of PASS."""
        wrong = {}
        for cid, needs in NEEDS.items():
            status = wanted(needs)
            if status == "PASS" and cid in KNOWN_DEFECTS:
                status = "XFAIL"
            if status is not None and results.get(cid) != status:
                wrong[cid] = results.get(cid)
        self.assertEqual(wrong, {}, "%s: checks with an unexpected status" % label)

    def test_local_mode_twice_and_without_the_clock(self):
        broker = self.broker()
        info = broker.info
        common = ["--admin-token=" + info["admin_token"]]
        for run in (1, 2):
            label = "local mode, run %d of 2 (clock hook, --client-lib)" % run
            completed, results = self.suite(info["url"], *common, "--clock-url", info["clock_url"],
                                            "--client-lib", str(ROOT / "lib"), label=label)
            self.assert_green(completed, results, label)
            # Without a gateway only B01 of group B runs; without a seed manifest X20-X29 skip.
            self.assert_statuses(results, lambda needs: "SKIP" if needs & {"gateway", "seed", "seeded"} else "PASS",
                                 label)
        label = "local mode, run 3 (no clock hook)"
        completed, results = self.suite(info["url"], *common, label=label)
        self.assert_green(completed, results, label)
        self.assert_statuses(results, lambda needs: "SKIP" if needs & {"clock", "restart", "gateway", "client", "seed",
                                                                       "seeded"} else "PASS", label)
        if KNOWN_DEFECTS:
            # --strict counts known defects: the reference's own deviations then make the run RED, and nothing else.
            label = "local mode, run 4 (--strict)"
            completed, results = self.suite(info["url"], *common, "--clock-url", info["clock_url"], "--strict",
                                            "--only", ",".join(sorted(KNOWN_DEFECTS)), label=label)
            self.assertEqual(completed.returncode, 1, "%s: the known defects must count\n%s"
                             % (label, completed.stdout[-2000:]))
            self.assertEqual(results, {cid: "FAIL" for cid in KNOWN_DEFECTS}, label)

    def test_gateway_mode_with_chat_readers(self):
        secret = secrets.token_urlsafe(36)
        broker = self.broker(["BUS_GATEWAY_SHARED_SECRET=" + secret, "BUS_OPENWEBUI_READERS=1",
                              "BUS_CHAT_READERS=" + json.dumps(CHAT_READERS)])
        info = broker.info
        readers = ["--chat-reader=%s=%s" % (login, grant["identity"]) for login, grant in CHAT_READERS.items()]
        label = "gateway mode with chat readers"
        completed, results = self.suite(info["url"], "--admin-token=" + info["admin_token"], "--clock-url",
                                        info["clock_url"], "--gateway-secret=" + secret, "--gateway-required-everywhere",
                                        *readers, label=label)
        self.assert_green(completed, results, label)
        self.assertEqual(results.get("B01"), "SKIP", "B01 checks a server without a gateway")
        self.assert_statuses(results, lambda needs: "SKIP" if needs & {"client", "seed", "seeded"} else None, label)
        self.assert_statuses(results, lambda needs: "PASS" if needs & {"gateway", "chat"} else None, label)

    def test_a_migration_manifest_verifies_twice(self):
        broker = self.broker()
        info = broker.info
        common = ["--admin-token=" + info["admin_token"], "--clock-url", info["clock_url"], "--only", "X"]
        manifest = Path(self.tmp.name) / "seed.json"
        label = "seeding run (--seed-out)"
        completed, results = self.suite(info["url"], *common, "--seed-out", str(manifest), label=label)
        self.assertEqual(completed.returncode, 0, "%s must be GREEN:\n%s" % (label, completed.stdout[-3000:]))
        self.assertEqual(results.get("X20"), "PASS", label)
        self.assertEqual(manifest.stat().st_mode & 0o777, 0o600, "the manifest holds bearer tokens: mode 0600")
        self.assertIn("migration", json.loads(manifest.read_text()))
        group = {cid for cid in NEEDS if cid.startswith("X")}
        self.assertEqual(set(results), group, "%s must run group X" % label)
        # A seeding run never advances the clock; the checks that need it, and X21-X29, skip.
        self.assertEqual({cid for cid in group if results[cid] == "SKIP"},
                         {cid for cid in group if NEEDS[cid] & {"clock", "seeded"}}, label)
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                urllib.request.Request(info["clock_url"] + "/restart", data=b"{}", method="POST",
                                       headers={"Content-Type": "application/json"}), timeout=60) as response:
            self.assertEqual(json.loads(response.read()), {"restarted": True})
        for run in (1, 2):
            label = "verifying run %d of 2 (--seed-in)" % run
            completed, results = self.suite(info["url"], *common, "--seed-in", str(manifest), label=label)
            self.assertEqual(completed.returncode, 0, "%s must be GREEN:\n%s" % (label, completed.stdout[-3000:]))
            verified = {cid: results.get(cid) for cid in NEEDS if "seeded" in NEEDS[cid]}
            self.assertEqual(verified, {cid: "PASS" for cid in verified}, label)
            # A verifying run never advances the clock, so nothing ages the manifest between verifications.
            self.assertEqual({cid for cid in group if results.get(cid) == "SKIP"},
                             {cid for cid in group if NEEDS[cid] & {"clock", "seed"}}, label)

    def test_a_server_that_says_yes_to_everything_is_red(self):
        server = LiarServer(("127.0.0.1", 0), Liar)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = "http://127.0.0.1:%d" % server.server_address[1]
        completed, results = self.suite(url, "--admin-token=" + "-liar" + "x" * 40, label="liar server")
        self.assertEqual(completed.returncode, 1, "a server that answers 200 {ok:true} to everything must be RED:\n%s"
                         % (completed.stdout[-3000:] + completed.stderr[-1000:]))
        self.assertIn("-> RED", completed.stdout)
        # A check that reads a member the liar never sends FAILs (it never ERRORs).
        errors = {cid for cid, status in results.items() if status == "ERROR"}
        self.assertEqual(errors, set(), "the liar run must report FAILs, not ERRORs:\n%s" % completed.stdout[-3000:])
        red = {cid for cid, status in results.items() if status == "FAIL"}
        self.assertTrue({"T01", "T02", "T04", "E04", "M01", "S01", "C01"} <= red,
                        "the liar must fail the transport, enrolment, messaging, fence and snapshot checks: %s"
                        % results)


if __name__ == "__main__":
    unittest.main()
