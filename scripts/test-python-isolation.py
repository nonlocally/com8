#!/usr/bin/env python3
"""Python started by COM8's shell front end never loads modules from the current folder.

`python3 -c CODE` and `python3 - <<SCRIPT` put the current folder first on sys.path, so a json.py (shlex.py,
uuid.py, ...) in the folder where a command runs would run as the user. COM8's MCP tools run the front end in the
agent's project folder, so a repository holding such a file could run it through an ordinary tool call. Every such
call is started with -I -B (isolated: no current folder, no PYTHONPATH, no user site-packages).

- A guard scans every shipped shell file (what the release vendors: bin/, lib/*.sh, plugins/communicate, .agents and
  profiles) for python3 -c, python3 - or python3 -m without -I. It is shown failing on planted copies first.
- A family of real commands runs from a folder holding modules named like the stdlib ones they import, each of which
  writes a marker when imported: nothing may be written.
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CLI = str(ROOT / "bin/communicate")
SHIPPED = ["bin", "lib", "plugins/communicate", ".agents", "profiles"]
CALL = re.compile(r"""(?<![\w./-])python3?(?:\.\d+)?((?:[ \t]+-[A-Za-z]+)*)[ \t]+(-c|-m|-)(?=[ \t'"]|$)""")


def shell_files(root):
    for top in SHIPPED:
        base = root / top
        for path in sorted([base] if base.is_file() else base.rglob("*")):
            if not path.is_file() or path.is_symlink():
                continue
            if path.suffix in (".sh", ".bash", ".zsh"):
                yield path
                continue
            try:
                with path.open("rb") as stream:
                    head = stream.readline(200)
            except OSError:
                continue
            if head.startswith(b"#!") and re.search(rb"\b(ba|z)?sh\b", head):
                yield path


def unisolated(root):
    """(file, line number, text) for each python3 -c / - / -m in a shipped shell file that lacks -I."""
    found = []
    for path in shell_files(root):
        for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            for match in CALL.finditer(line):
                if not any("I" in flag[1:] for flag in match.group(1).split()):
                    found.append((str(path.relative_to(root)), number, line.strip()))
    return found


class GuardTest(unittest.TestCase):
    def test_the_guard_finds_a_planted_call(self):
        with tempfile.TemporaryDirectory(prefix="com8-pyguard-") as temp:
            root = Path(temp)
            (root / "lib").mkdir()
            (root / "lib" / "planted.sh").write_text(
                "#!/usr/bin/env bash\n"
                "a() { python3 -c 'import json'; }\n"
                "b() { python3 - \"$1\" <<'PY'\nimport json\nPY\n}\n"
                "c() { python3 -m json.tool; }\n"
                'd() { local r="${pp}python3 -c $(quote x)"; }\n'
                "e() { python3 -B -c 'import json'; }\n"
                "# python3 -c in a comment\n"
                "ok1() { python3 -I -B -c 'import json'; }\n"
                "ok2() { python3 -I -B - <<'PY'\nPY\n}\n"
                'ok3() { python3 "$COM8_PY" daemon; python3 "$ROOT/x.py" -; }\n')
            (root / "bin").mkdir()
            (root / "bin" / "tool").write_text("#!/bin/sh\npython3 -c 'print(1)'\n")
            for top in SHIPPED[2:]:
                (root / top).mkdir(parents=True, exist_ok=True)
            found = unisolated(root)
            self.assertEqual([(f, n) for f, n, _ in found],
                             [("bin/tool", 2), ("lib/planted.sh", 2), ("lib/planted.sh", 3), ("lib/planted.sh", 7),
                              ("lib/planted.sh", 8), ("lib/planted.sh", 9)], found)

    def test_every_shipped_shell_file_starts_python_isolated(self):
        found = unisolated(ROOT)
        self.assertEqual(found, [], "python3 started without -I in a shipped shell file:\n" +
                         "\n".join("%s:%d: %s" % row for row in found))


class FamilyTest(unittest.TestCase):
    """Real commands, run from a folder holding a planted json.py (and subprocess.py, shlex.py, uuid.py)."""

    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="com8-pyiso-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.temp, ignore_errors=True)
        self.work = self.temp / "work"
        self.work.mkdir()
        self.marker = self.temp / "marker"
        # Each a module some front-end script imports: json for most, subprocess for the codex queue adapter,
        # shlex and uuid for the profile.
        for name in ("json", "subprocess", "shlex", "uuid"):
            (self.work / (name + ".py")).write_text(
                "import os\nwith open(%r, 'a') as f:\n    f.write('%s.py from the working folder ran\\n')\n"
                % (str(self.marker), name))
        bin_dir = self.temp / "bin"
        bin_dir.mkdir()
        # A codex that only queues, and an ssh that runs the far command here, in the caller's folder.
        (bin_dir / "codex").write_text("#!/usr/bin/env bash\n[ \"${1:-}\" = --version ] && { echo codex-cli 0.151.0; exit 0; }\n"
                                       "echo queued\n")
        (bin_dir / "ssh").write_text("#!/usr/bin/env bash\nwhile [ $# -gt 0 ]; do case \"$1\" in -o) shift 2;; -*) shift;; "
                                     "*) break;; esac; done\nshift\nbash -c \"$1\"\n")
        for tool in ("codex", "ssh"):
            (bin_dir / tool).chmod(0o755)
        home = self.temp / "home"
        (home / ".codex").mkdir(parents=True)
        (home / ".codex" / "session_index.jsonl").write_text("")
        self.env = dict(os.environ, HOME=str(home), COMM_STATE=str(self.temp / "state"),
                        COM8_SESSIONS_DIR=str(self.temp / "sessions"), CLAUDE_CONFIG_DIR=str(home / ".claude"),
                        COMMUNICATE_DATA=str(self.temp / "data"), COM8_SOCK_DIR=str(self.temp / "socks"),
                        COMM_CODEX_PATH=str(bin_dir), PATH=str(bin_dir) + os.pathsep + os.environ["PATH"],
                        PYTHONDONTWRITEBYTECODE="1")
        for key in ("CLAUDE_CODE_MESSAGING_SOCKET", "CODEX_THREAD_ID", "COM8_SOCK", "PYTHONPATH"):
            self.env.pop(key, None)
        (self.temp / "sessions").mkdir()

    def run_here(self, *argv):
        if self.marker.exists():
            self.marker.unlink()
        subprocess.run(list(argv), cwd=str(self.work), env=self.env, capture_output=True, text=True, timeout=60)
        return self.marker.read_text() if self.marker.exists() else ""

    def test_front_end_commands_never_import_from_the_working_folder(self):
        cases = {
            "whereis": [CLI, "whereis", "nobody"],
            "json_get": ["bash", "-c", '. "$1/lib/common.sh"; printf "%s" "{\\"pid\\": 1}" | json_get pid', "-", str(ROOT)],
            "card set": [CLI, "card", "set", "nobody", "--what", "a test card"],
            "ask (router, then the codex index)": [CLI, "ask", "nobody", "hello", "--timeout", "1"],
            "route (peer)": [CLI, "route", "nobody", "hello"],
            "codex queue, local": [CLI, "codex", "queue", "local", "thread-1", "--", "hello"],
            "codex queue, over ssh": [CLI, "codex", "queue", "far-device", "thread-1", "--", "hello"],
            "setup-repo --dry-run": [CLI, "setup-repo", "--dry-run"],
        }
        for label, argv in cases.items():
            with self.subTest(label):
                self.assertEqual(self.run_here(*argv), "", label)

    def test_profile_shortcuts_never_import_from_the_working_folder(self):
        account = (ROOT / "profiles/runtime/accounts/account").read_text(encoding="utf-8")
        runnable = re.search(r"^_codex_command_runnable\(\) \{.*?^\}", account, re.S | re.M).group(0)
        uuid_call = re.search(r"python3[^\n]*import uuid; print\(uuid\.uuid4\(\)\)'\)?", account).group(0).rstrip(")")
        self.assertIn("import uuid", uuid_call)
        self.assertEqual(self.run_here("bash", "-c", runnable + '\n_codex_command_runnable "codex hook codex stop"'), "")
        self.assertEqual(self.run_here("bash", "-c", uuid_call), "")


if __name__ == "__main__":
    unittest.main()
