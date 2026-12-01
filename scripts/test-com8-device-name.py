#!/usr/bin/env python3
"""The device name: a new installation gets a stable neutral name, an upgrade keeps the name it already had, and an
explicit COM8_SELF wins.

Real isolated daemons: their own HOME, state, sessions and socket directories under one temporary folder. No session
of a client, no seat, no network, and never the real home or socket directory.

COM8_KERNEL_DIR (test-only) points the suite at another copy of lib/, to show it failing against a kernel without
the fix.
"""
import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
LIB = Path(os.environ.get("COM8_KERNEL_DIR") or ROOT / "lib")
KERNEL = str(LIB / "com8.py")
NEUTRAL = re.compile(r"(mac|linux|device)-[0-9a-f]{10}\Z")


class DeviceNameTest(unittest.TestCase):
    def setUp(self):
        # Socket paths are short, so the fixture sits directly under /tmp as the other durable suites do.
        self.temp = Path(tempfile.mkdtemp(prefix="com8-name-", dir="/tmp"))
        self.state = self.temp / "state"
        self.env = dict(os.environ, HOME=str(self.temp / "home"), COMM_STATE=str(self.state),
                        COM8_SOCK_DIR=str(self.temp / "socks"), COM8_SESSIONS_DIR=str(self.temp / "sessions"),
                        CLAUDE_CONFIG_DIR=str(self.temp / "claude"), COMMUNICATE_DATA=str(self.temp / "data"),
                        COM8_TICK="1", COM8_TMUX_SOCKET="com8-name-" + self.temp.name, PYTHONDONTWRITEBYTECODE="1")
        for key in ("COM8_SELF", "CLAUDE_CODE_MESSAGING_SOCKET", "CODEX_THREAD_ID", "XDG_STATE_HOME",
                    "XDG_RUNTIME_DIR", "COM8_SOCK"):
            self.env.pop(key, None)
        for sub in ("home", "sessions", "claude"):
            (self.temp / sub).mkdir()
        self.daemon = None
        self.addCleanup(shutil.rmtree, self.temp, ignore_errors=True)
        self.addCleanup(self.stop)

    # -- helpers --
    def selfname(self, env=None):
        r = subprocess.run([sys.executable, "-B", KERNEL, "selfname", "--json"], env=env or self.env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        try:
            return json.loads(r.stdout)
        except ValueError:
            return {"device": r.stdout.strip(), "source": None}

    def call(self, *args, env=None):
        return subprocess.run([sys.executable, "-B", KERNEL, "call"] + list(args), env=env or self.env,
                              capture_output=True, text=True, timeout=30)

    def start(self, env=None):
        self.assertIsNone(self.daemon)
        (self.state / "com8").mkdir(parents=True, exist_ok=True)
        log = open(self.state / "com8" / "test-daemon.log", "a")
        self.daemon = subprocess.Popen([sys.executable, "-B", KERNEL, "daemon"], env=env or self.env,
                                       stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd="/")
        log.close()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            r = self.call("status", "--json", env=env)
            if r.returncode == 0 and r.stdout.lstrip().startswith("{"):
                return json.loads(r.stdout)
            self.assertIsNone(self.daemon.poll(), "daemon exited: %s" %
                              (self.state / "com8" / "test-daemon.log").read_text())
            time.sleep(0.1)
        self.fail("daemon did not answer")

    def stop(self):
        """Stop this fixture's own daemon, by the process this test started."""
        if self.daemon is None:
            return
        self.call("stop")
        try:
            self.daemon.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.daemon.send_signal(signal.SIGKILL)
            self.daemon.wait(timeout=5)
        self.daemon = None

    def saved(self):
        try:
            return json.loads((self.state / "com8" / "device.json").read_text()).get("device")
        except (OSError, ValueError):
            return None

    def write_state(self, name, value):
        (self.state / "com8").mkdir(parents=True, exist_ok=True)
        (self.state / "com8" / name).write_text(json.dumps(value))

    # -- the three rules --
    def test_new_install_gets_a_stable_neutral_name(self):
        first = self.selfname()
        self.assertRegex(first["device"], NEUTRAL)
        self.assertEqual(first["source"], "default")
        host = platform.node().split(".")[0].lower()
        user = (os.environ.get("USER") or "").lower()
        for private in (host, user):
            if len(private) >= 3 and private not in "mac-linux-device":
                self.assertNotIn(private, first["device"])
        self.assertEqual(self.selfname()["device"], first["device"], "the default is not stable")
        self.assertFalse((self.state / "com8" / "device.json").exists(), "a preview saved the name")
        status = self.start()
        self.assertEqual(status["self"]["device"], first["device"], "the daemon took another name than the preview")
        self.assertEqual(self.saved(), first["device"], "the first start did not save the name")
        self.stop()
        # The next start keeps the saved name, whatever the default would compute by then.
        self.write_state("device.json", {"device": "mac-0a1b2c", "source": "default"})
        self.assertEqual(self.start()["self"]["device"], "mac-0a1b2c")
        self.assertEqual(self.selfname()["source"], "saved")

    def test_default_hides_its_inputs_and_differs_per_account(self):
        sys.path.insert(0, str(LIB))
        try:
            import com8  # noqa: E402
        finally:
            sys.path.remove(str(LIB))
        secret = "1234ABCD-0000-4000-8000-00000000ABCD"
        one = com8.default_device_name(identifier=secret, uid=501, platform="darwin")
        self.assertRegex(one, r"mac-[0-9a-f]{10}\Z")
        self.assertEqual(one, com8.default_device_name(identifier=secret, uid=501, platform="darwin"))
        self.assertNotEqual(one, com8.default_device_name(identifier=secret, uid=502, platform="darwin"),
                            "two accounts on one machine share a name")
        self.assertNotEqual(one, com8.default_device_name(identifier=secret[:-1] + "E", uid=501,
                                                          platform="darwin"))
        self.assertNotIn(secret.lower()[:6], one)
        self.assertRegex(com8.default_device_name(identifier=secret, uid=501, platform="linux"),
                         r"linux-[0-9a-f]{10}\Z")
        # No stable identifier at all (a container without a machine-id and with a made-up address): the hostname
        # stands in, so the name is still reproducible, and differs between such hosts.
        with mock.patch.object(com8, "_machine_identifier", return_value=None):
            a1 = com8.default_device_name(uid=0, platform="linux", hostname="c0ffee01")
            self.assertEqual(a1, com8.default_device_name(uid=0, platform="linux", hostname="c0ffee01"))
            self.assertNotEqual(a1, com8.default_device_name(uid=0, platform="linux", hostname="c0ffee02"))
            self.assertNotIn("c0ffee", a1)
        with mock.patch.object(com8.uuid, "getnode", return_value=0x010000000001), \
                mock.patch("builtins.open", side_effect=OSError), \
                mock.patch.object(com8.subprocess, "run", side_effect=OSError):
            self.assertIsNone(com8._machine_identifier(), "a made-up network address counted as an identifier")

    def test_upgrade_keeps_the_recorded_name_even_a_dhcp_one(self):
        # What a 0.7.0 daemon leaves: identities, and routes.json with the name it ran under. No device.json.
        old = "dhcp-pool-10-0-0-7"
        self.write_state("identities.json", {"kept": {"claimed_at": 1, "kind": "local"}})
        self.write_state("routes.json", {"self": {"device": old, "sock_dir": str(self.temp / "socks")}})
        self.assertEqual(self.selfname()["device"], old)
        self.assertEqual(self.selfname(), {"device": old, "source": "recorded"})
        status = self.start()
        self.assertEqual(status["self"]["device"], old)
        self.assertEqual(self.saved(), old, "the upgrade did not save the name it kept")
        self.stop()
        (self.state / "com8" / "routes.json").unlink()
        self.assertEqual(self.selfname(), {"device": old, "source": "saved"})

    def write_ledger(self, state, name):
        """The installer's ledger with a managed service that pins COM8_SELF=name for `state`."""
        data = self.temp / "data"
        data.mkdir(exist_ok=True)
        (data / "install.json").write_text(json.dumps({"schema": 1, "service": {
            "environment": {"COM8_SELF": name, "COMM_STATE": str(state), "PATH": "/usr/bin:/bin"},
            "state": str(state)}}))

    def test_the_installed_services_name_is_the_same_for_start_and_setup(self):
        # 0.7.0 pinned the service to the hostname; a later unmanaged start ran under another name.
        self.write_state("routes.json", {"self": {"device": "tailnet-label"}})
        self.write_state("device.json", {"device": "mac-0a1b2c3d4e", "source": "default"})
        self.write_ledger(self.state, "dhcp-pool-10-0-0-7")
        self.assertEqual(self.selfname()["device"], "dhcp-pool-10-0-0-7")
        self.assertEqual(self.selfname()["source"], "service")
        self.assertEqual(self.start()["self"]["device"], "dhcp-pool-10-0-0-7", "com8 start took another name")
        self.assertEqual(self.saved(), "dhcp-pool-10-0-0-7")
        self.stop()
        # A service that runs another state root says nothing about this one.
        self.write_ledger(self.temp / "other-state", "someone-else")
        self.assertEqual(self.selfname()["device"], "dhcp-pool-10-0-0-7")
        self.assertEqual(self.selfname()["source"], "saved")

    def test_an_explicit_name_wins_and_is_kept(self):
        self.write_state("device.json", {"device": "mac-0a1b2c", "source": "default"})
        self.write_state("routes.json", {"self": {"device": "dhcp-pool-1-2-3-4"}})
        self.write_ledger(self.state, "service-name")
        explicit = dict(self.env, COM8_SELF="studio")
        self.assertEqual(self.selfname(explicit)["device"], "studio")
        self.assertEqual(self.selfname(explicit), {"device": "studio", "source": "explicit"})
        self.assertEqual(self.start(explicit)["self"]["device"], "studio")
        self.assertEqual(self.saved(), "studio")
        self.stop()
        # Set once, it stays: a later start without COM8_SELF keeps it (no service pins another name).
        (self.temp / "data" / "install.json").unlink()
        self.assertEqual(self.start()["self"]["device"], "studio")

    def test_peers_dial_the_dial_host_not_the_device_name(self):
        # A stand-in tailscale that is not running, so the fallback is this machine's hostname.
        stand_in = self.temp / "bin"
        stand_in.mkdir()
        (stand_in / "tailscale").write_text("#!/bin/sh\nexit 1\n")
        (stand_in / "tailscale").chmod(0o755)
        env = dict(self.env, COM8_SELF="mac-0a1b2c3d4e", COM8_FLEET_USER="you",
                   PATH=str(stand_in) + os.pathsep + self.env.get("PATH", ""))
        self.start(dict(env, COM8_DIAL_HOST="studio.example"))
        card = json.loads(self.call("card", "--json", env=env).stdout or "{}")
        if "card" in card:
            card = card["card"]
        self.assertEqual(card.get("addr"), "you@studio.example", card)
        self.assertEqual(card.get("device"), "mac-0a1b2c3d4e")
        self.stop()
        # Unset: the hostname, never the device name; a value shaped like an ssh option is refused.
        sys.path.insert(0, str(LIB))
        try:
            import com8  # noqa: E402
        finally:
            sys.path.remove(str(LIB))
        host = (platform.node().split(".")[0] or "localhost").lower()
        with mock.patch.dict(os.environ, {"PATH": env["PATH"]}):
            os.environ.pop("COM8_DIAL_HOST", None)
            self.assertEqual(com8.self_dial_host("mac-0a1b2c3d4e"), host)
            os.environ["COM8_DIAL_HOST"] = "-oProxyCommand=touch"
            self.assertEqual(com8.self_dial_host("mac-0a1b2c3d4e"), host)
            os.environ["COM8_DIAL_HOST"] = "studio.example"
            self.assertEqual(com8.self_dial_host("mac-0a1b2c3d4e"), "studio.example")


if __name__ == "__main__":
    unittest.main()
