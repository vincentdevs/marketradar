"""Install/remove a profile-specific macOS launchd worker. No sources are created."""

import argparse
import hashlib
import json
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["install", "remove", "status"])
    parser.add_argument("--data-dir", required=True, type=Path)
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("This helper supports macOS launchd; use the documented cron/systemd command on Linux")
    root = Path(__file__).resolve().parent.parent
    data = args.data_dir.expanduser().resolve()
    label = "com.marketradar.worker." + hashlib.sha256(str(data).encode()).hexdigest()[:12]
    domain = f"gui/{os.getuid()}"
    target = f"{domain}/{label}"
    plist_path = Path.home() / "Library" / "LaunchAgents" / (label + ".plist")
    if args.action == "status":
        result = subprocess.run(["launchctl", "print", target], capture_output=True, text=True)
        print(json.dumps({"registered": result.returncode == 0, "label": label, "plist": str(plist_path)}))
        return
    if args.action == "remove":
        subprocess.run(["launchctl", "bootout", target], capture_output=True)
        plist_path.unlink(missing_ok=True)
        print(json.dumps({"removed": True, "label": label}))
        return
    uv = shutil.which("uv")
    if not uv:
        parser.error("uv is required")
    data.mkdir(parents=True, exist_ok=True)
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "Label": label,
        "ProgramArguments": [
            uv,
            "run",
            "--frozen",
            "--directory",
            str(root),
            "marketradar",
            "--db",
            str(data / "radar.sqlite3"),
            "worker",
        ],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 30,
        "WorkingDirectory": str(root),
        "StandardOutPath": str(data / "worker.stdout.log"),
        "StandardErrorPath": str(data / "worker.stderr.log"),
    }
    encoded = plistlib.dumps(payload)
    if plist_path.exists() and plist_path.read_bytes() != encoded:
        parser.error(
            "A different worker configuration exists at this path; remove it explicitly before replacing it"
        )
    probe = subprocess.run(["launchctl", "print", target], capture_output=True)
    if probe.returncode != 0:
        plist_path.write_bytes(encoded)
        os.chmod(plist_path, 0o600)
        boot = subprocess.run(
            ["launchctl", "bootstrap", domain, str(plist_path)], capture_output=True, text=True
        )
        if boot.returncode:
            plist_path.unlink(missing_ok=True)
            parser.error("launchctl could not register the worker: " + boot.stderr.strip())
    print(json.dumps({"installed": True, "label": label, "data_dir": str(data), "plist": str(plist_path)}))


if __name__ == "__main__":
    main()
