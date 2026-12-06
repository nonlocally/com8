#!/usr/bin/env python3
"""Install an authenticated bus origin as this user's macOS LaunchAgent or Linux systemd user unit.

Run on the hub host after staging a tested release. Settings are a private JSON
file containing BUS_GATEWAY_SHARED_SECRET and BUS_ADMIN_READERS; secret values
never enter process arguments or the plist/unit. Networking is configured separately.
"""
import argparse
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys


def _systemd_quote(value):
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return '"%s"' % escaped


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source", type=Path, required=True, help="tested release containing lib/bus_broker.py")
    p.add_argument("--state", type=Path, required=True)
    p.add_argument("--settings", type=Path, required=True)
    p.add_argument("--port", type=int, default=7433)
    p.add_argument("--platform", choices=["darwin", "linux"], help="override OS platform detection")
    p.add_argument("--dry-run", action="store_true", help="render runner and unit config without writing or loading")
    args = p.parse_args()
    plat = (args.platform or sys.platform).lower()
    if plat.startswith("darwin"):
        plat = "darwin"
    elif plat.startswith("linux"):
        plat = "linux"
    else:
        p.error("this installer supports macOS and Linux; use your service manager with bus serve on other systems")
    source, state, settings = (path.expanduser().absolute() for path in (args.source, args.state, args.settings))
    if not (source / "lib/bus_broker.py").is_file():
        p.error("source is missing the tested broker")
    if settings.is_symlink() or settings.stat().st_uid != os.getuid() or settings.stat().st_mode & 0o077:
        p.error("settings must be a private file owned by this user (mode 0600)")
    values = json.loads(settings.read_text())
    if not isinstance(values.get("BUS_GATEWAY_SHARED_SECRET"), str) or len(values["BUS_GATEWAY_SHARED_SECRET"]) < 32:
        p.error("settings must configure an origin authentication secret")
    if values.get("BUS_OPENWEBUI_READERS") not in (None, "0", "1"):
        p.error("BUS_OPENWEBUI_READERS must be the string 0 or 1")
    if not 1 <= args.port <= 65535:
        p.error("invalid port")
    runner = state / "run-hub.py"
    runner_text = """import json, os, sys
from pathlib import Path
config = json.loads(Path(%r).read_text())
for name in ('BUS_GATEWAY_SHARED_SECRET', 'BUS_ADMIN_READERS', 'BUS_OPENWEBUI_READERS'):
    if name in config:
        os.environ[name] = config[name]
for name in ('BUS_READER_USERS', 'BUS_ACCOUNT_LABELS', 'BUS_CHAT_READERS', 'BUS_CHAT_OPENWEBUI_TARGETS', 'BUS_REGISTRATION_LIMITS'):
    if name in config:
        value = config[name]
        os.environ[name] = json.dumps(value) if isinstance(value, (dict, list)) else value
sys.path.insert(0, %r)
from bus_broker import Broker, serve
serve(Broker(%r), '127.0.0.1', %r)
""" % (str(settings), str(source / "lib"), str(state / "broker"), args.port)

    if plat == "darwin":
        agents = Path.home() / "Library/LaunchAgents"
        label = "com.communicate.bus-hub"
        plist = agents / (label + ".plist")
        data = {"Label": label, "ProgramArguments": [sys.executable, "-u", str(runner)],
                "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 5,
                "WorkingDirectory": str(state), "Umask": 0o077,
                "StandardOutPath": str(state / "hub.log"), "StandardErrorPath": str(state / "hub.err")}
        if args.dry_run:
            print(json.dumps({"dry_run": True, "platform": plat, "service": label, "path": str(plist),
                              "state": str(state), "port": args.port,
                              "content": plistlib.dumps(data).decode("utf-8")}))
            return
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        state.chmod(0o700)
        runner.write_text(runner_text)
        runner.chmod(0o600)
        agents.mkdir(parents=True, exist_ok=True)
        temp = plist.with_suffix(".plist.new")
        with temp.open("wb") as stream:
            plistlib.dump(data, stream)
        temp.chmod(0o600)
        subprocess.run(["plutil", "-lint", str(temp)], check=True, capture_output=True)
        domain = "gui/%d" % os.getuid()
        subprocess.run(["launchctl", "bootout", domain + "/" + label], capture_output=True)
        os.replace(temp, plist)
        subprocess.run(["launchctl", "bootstrap", domain, str(plist)], check=True, capture_output=True)
        print(json.dumps({"service": label, "state": str(state), "port": args.port,
                          "status": "installed; verify authenticated health before publishing"}))
        return

    unit_name = "com8-bus-hub.service"
    xdg_config = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    unit_dir = Path(xdg_config) / "systemd/user"
    unit_path = unit_dir / unit_name
    unit_text = "\n".join([
        "[Unit]",
        "Description=COM8 Self-Hosted Bus Hub",
        "After=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        "WorkingDirectory=%s" % _systemd_quote(state),
        "ExecStart=%s -u %s" % (_systemd_quote(sys.executable), _systemd_quote(runner)),
        "Restart=always",
        "RestartSec=5",
        "UMask=0077",
        "StandardOutput=append:%s" % str(state / "hub.log"),
        "StandardError=append:%s" % str(state / "hub.err"),
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ])
    if args.dry_run:
        print(json.dumps({"dry_run": True, "platform": plat, "service": unit_name, "path": str(unit_path),
                          "state": str(state), "port": args.port, "content": unit_text}))
        return
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    state.chmod(0o700)
    runner.write_text(runner_text)
    runner.chmod(0o600)
    unit_dir.mkdir(parents=True, exist_ok=True)
    temp = unit_path.with_suffix(".service.new")
    temp.write_text(unit_text)
    temp.chmod(0o600)
    os.replace(temp, unit_path)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True, capture_output=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", unit_name], check=True, capture_output=True)
    print(json.dumps({"service": unit_name, "state": str(state), "port": args.port,
                      "status": "installed; verify authenticated health before publishing"}))


if __name__ == "__main__":
    main()
