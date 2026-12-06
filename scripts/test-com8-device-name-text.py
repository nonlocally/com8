#!/usr/bin/env python3
"""Device names hold no invisible or control character.

A device name is part of every name@device address, so COM8 refuses one that holds a Unicode control (Cc), format
(Cf: zero-width and bidi marks) or surrogate (Cs) character, or that is empty or longer than 128 UTF-8 bytes. The
refusal names where the name came from, the code point and its position, and how to fix it. It applies to every
source resolve_device reads (COM8_SELF, the installed service's record, the saved and recorded names) and to the
names given with `com8 bus connect --device` and `com8 bus device --name`, which are refused before anything is
started or sent. Whatever resolve_device returns passes the bus hub's own check of the field (bus_broker._text) and
the client's device_text, so nothing fails only at the hub.

COM8_KERNEL_DIR (test-only) points the suite at another copy of lib/, to show it failing against a changed kernel.
"""
import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
LIB = Path(os.environ.get("COM8_KERNEL_DIR") or ROOT / "lib")
KERNEL = str(LIB / "com8.py")
sys.path.insert(0, str(LIB))
import com8  # noqa: E402
import bus  # noqa: E402
from bus_broker import Broker, _text  # noqa: E402
sys.path.remove(str(LIB))

# The five the ruling names: a zero-width space, a right-to-left override, a C1 control (NEXT LINE), DEL, and a lone
# surrogate (what a byte that is not UTF-8 in the environment becomes).
HOSTILE = {"U+200B": "studio​", "U+202E": "stu‮dio", "U+0085": "studio\u0085", "U+007F": "\x7fstudio",
           "U+DCFF": "studio\udcff"}
# More that must never reach the hub: a C0 control, blank, too long in ASCII and in other scripts.
REFUSED_TOO = ["a\x01b", "", "   ", "x" * 129, "機" * 43]
ACCEPTED = ["studio", "café", "スタジオ", "mac-0a1b2c3d4e", "linux-0a1b2c3d4e"]


def hub_accepts(name):
    """The real hub check of the field, and the client's own."""
    try:
        _text(name, "device", 128)
    except Exception:
        return False
    return bus.device_text(name, 128) == name.strip()


class DeviceNameTextTest(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="com8-devtext-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.temp, ignore_errors=True)
        self.state = self.temp / "state"
        (self.state / "com8").mkdir(parents=True)
        self.data = self.temp / "data"
        self.data.mkdir()
        self.env = dict(os.environ, HOME=str(self.temp / "home"), COMM_STATE=str(self.state),
                        COMMUNICATE_DATA=str(self.data), COM8_SOCK_DIR=str(self.temp / "socks"),
                        COM8_SESSIONS_DIR=str(self.temp / "sessions"), CLAUDE_CONFIG_DIR=str(self.temp / "claude"),
                        COM8_TMUX_SOCKET="com8-devtext-" + self.temp.name, PYTHONDONTWRITEBYTECODE="1")
        for key in ("COM8_SELF", "CLAUDE_CODE_MESSAGING_SOCKET", "CODEX_THREAD_ID", "XDG_STATE_HOME",
                    "XDG_RUNTIME_DIR", "COM8_SOCK"):
            self.env.pop(key, None)
        for sub in ("home", "sessions", "claude"):
            (self.temp / sub).mkdir()

    def resolve(self, explicit=None):
        env = {k: v for k, v in self.env.items() if k != "COM8_SELF"}
        if explicit is not None:
            env["COM8_SELF"] = explicit
        with mock.patch.dict(os.environ, env, clear=True):
            return com8.resolve_device(str(self.state / "com8"))

    def ledger(self, name):
        (self.data / "install.json").write_text(json.dumps({"schema": 1, "service": {
            "environment": {"COM8_SELF": name, "COMM_STATE": str(self.state), "PATH": "/usr/bin:/bin"},
            "state": str(self.state)}}))

    def assert_refused(self, call, code, source_words, fix_words):
        with self.assertRaises(com8.DeviceNameError) as caught:
            call()
        message = str(caught.exception)
        for words in (code, *source_words, *fix_words):
            self.assertIn(words, message)
        self.assertRegex(message, r"at character \d+")
        self.assertTrue(all(ch.isprintable() for ch in message), repr(message))

    # -- each source --
    def test_com8_self_with_an_invisible_or_control_character_is_refused(self):
        for code, name in HOSTILE.items():
            self.assert_refused(lambda: self.resolve(name), code, ["COM8_SELF"], ["Set COM8_SELF"])

    def test_the_service_record_with_an_invisible_or_control_character_is_refused(self):
        for code, name in HOSTILE.items():
            self.ledger(name)
            self.assert_refused(lambda: self.resolve(), code, ["installed service", "install.json"],
                                ["com8 setup --service"])

    def test_saved_recorded_host_and_default_names_never_carry_one(self):
        # Saved and recorded names are used only when they are plain names, so a hostile one is passed over; a
        # host-derived name only feeds a hash.
        for name in list(HOSTILE.values()) + REFUSED_TOO:
            (self.state / "com8" / "device.json").write_text(json.dumps({"device": name}))
            (self.state / "com8" / "routes.json").write_text(json.dumps({"self": {"device": name}}))
            got, source = self.resolve()
            self.assertEqual(source, "default", (name, got))
            self.assertTrue(hub_accepts(got), (name, got))
            with mock.patch.object(com8, "_machine_identifier", return_value=None):
                self.assertTrue(hub_accepts(com8.default_device_name(hostname=name)), name)

    def test_ordinary_names_in_any_script_and_the_neutral_default_are_kept(self):
        for name in ACCEPTED:
            self.assertEqual(self.resolve(name), (name, "explicit"))
            self.ledger(name)
            self.assertEqual(self.resolve(), (name, "service"))
            (self.data / "install.json").unlink()
        got, source = self.resolve()
        self.assertEqual(source, "default")
        self.assertRegex(got, r"^(mac|linux|device)-[0-9a-f]{10}$")

    def test_empty_and_overlong_names_are_refused(self):
        for name in ("   ", "x" * 129, "機" * 43):
            with self.assertRaises(com8.DeviceNameError) as caught:
                self.resolve(name)
            self.assertIn("COM8_SELF", str(caught.exception))

    # -- parity with the hub --
    def test_whatever_resolve_device_returns_passes_the_hubs_own_check(self):
        for name in list(HOSTILE.values()) + REFUSED_TOO + ACCEPTED:
            for source in ("explicit", "service"):
                if source == "service":
                    self.ledger(name)
                try:
                    got, _ = self.resolve(name if source == "explicit" else None)
                except com8.DeviceNameError:
                    continue
                finally:
                    if (self.data / "install.json").exists():
                        (self.data / "install.json").unlink()
                self.assertTrue(hub_accepts(got), (source, repr(name), repr(got)))

    # -- the names given on the bus command line --
    def test_bus_connect_device_and_bus_device_name_are_refused_before_anything_is_sent(self):
        broker = Broker(self.temp / "broker")
        invite = broker.handle(broker.admin_token, {"op": "invite", "bus": "general", "user": "peer"})
        card = base64.urlsafe_b64encode(json.dumps({"url": "https://fixture.example",
                                                    "invite": invite["invite"]}).encode()).decode()
        sent = []

        def request(conn, op, **payload):
            sent.append(op)
            return broker.handle(conn.get("token"), dict(payload, op=op))

        def no_connection(*args, **kwargs):
            raise AssertionError("a connection was opened (a local broker could start) for a refused name")

        with mock.patch.dict(os.environ, {k: v for k, v in self.env.items() if k != "COM8_SELF"}, clear=True), \
                mock.patch("bus.config", return_value={"connections": {}}), \
                mock.patch("bus.save_connection"), mock.patch("bus.request", side_effect=request), \
                mock.patch("bus.connection", side_effect=no_connection):
            for code, name in HOSTILE.items():
                for argv, flag in ((["connect", "commbus1." + card, "--device", name], "--device"),
                                   (["device", "--name", name], "--name")):
                    with self.assertRaises(bus.BusError) as caught:
                        bus.run(bus.parser().parse_args(argv))
                    message = str(caught.exception)
                    for words in (code, "given with " + flag, "at character"):
                        self.assertIn(words, message)
            # The same check as resolve_device: one message shape.
            with self.assertRaises(com8.DeviceNameError) as direct:
                com8.check_device_name("studio​", "--device")
            with self.assertRaises(bus.BusError) as given:
                bus.run(bus.parser().parse_args(["connect", "commbus1." + card, "--device", "studio​"]))
            self.assertEqual(str(given.exception), str(direct.exception))
            # Without --device, a refused COM8_SELF stops the enrollment too, instead of a substitute label.
            os.environ["COM8_SELF"] = "studio‮"
            with self.assertRaises(bus.BusError) as caught:
                bus.run(bus.parser().parse_args(["connect", "commbus1." + card]))
            self.assertIn("U+202E", str(caught.exception))
            self.assertIn("COM8_SELF", str(caught.exception))
            self.assertEqual(sent, [], "a request was sent for a refused name")
            # Ordinary names still enroll.
            del os.environ["COM8_SELF"]
            enrolled = bus.run(bus.parser().parse_args(["connect", "commbus1." + card, "--device", "café"]))
            self.assertEqual(enrolled["device"], "café")
            self.assertEqual(sent, ["redeem"])

    # -- never silent --
    def test_selfname_and_a_daemon_start_say_why_and_change_nothing(self):
        env = dict(self.env, COM8_SELF="studio​")
        r = subprocess.run([sys.executable, "-B", KERNEL, "selfname", "--json"], env=env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(r.stdout, "")
        self.assertIn("com8: The device name in COM8_SELF has U+200B", r.stderr)
        # The real start: `com8 start` runs the daemon with its output in daemon.log.
        r = subprocess.run(["bash", str(ROOT / "bin/communicate"), "com8", "start"], env=env,
                           capture_output=True, text=True, timeout=60)
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        log = (self.state / "com8" / "daemon.log").read_text(encoding="utf-8")
        self.assertIn("com8: The device name in COM8_SELF has U+200B at character 7", log)
        self.assertNotIn("Traceback", log)
        self.assertFalse((self.state / "com8" / "device.json").exists(), "a refused name was saved")
        self.assertFalse((self.state / "com8" / "daemon.pid").exists() and
                         subprocess.run(["kill", "-0", (self.state / "com8" / "daemon.pid").read_text().strip()],
                                        capture_output=True).returncode == 0, "a daemon runs")

    def test_doctor_shows_the_problem_in_its_device_name_row(self):
        env = dict(self.env, COM8_SELF="studio‮")
        r = subprocess.run(["node", str(ROOT / "packages/communicate/src/com8.mjs"), "doctor"], env=env,
                           capture_output=True, text=True, timeout=120)
        rows = [line.strip() for line in r.stdout.splitlines() if line.strip().startswith("device name ")]
        self.assertEqual(len(rows), 1, r.stdout + r.stderr)
        self.assertIn("U+202E", rows[0])
        self.assertIn("COM8_SELF", rows[0])


if __name__ == "__main__":
    unittest.main()
