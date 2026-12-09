#!/usr/bin/env python3
"""
Systemd Service Healer — restart dead services like an adult.

For each service in a JSON config:
  1. check `systemctl is-active`
  2. if it's down, verify its declared dependencies are satisfied BEFORE
     restarting (a service whose database is down should not be restarted
     into the same wall)
  3. apply exponential backoff so a crash-looping service is not restarted
     forever (backoff doubles per restart, capped, and resets when the
     service is seen healthy)
  4. log every check/restart event as one JSON object per line (JSONL)

Usage:
    python3 service-healer.py check     # report status only, change nothing
    python3 service-healer.py heal      # restart what's down (deps + backoff permitting)
    python3 service-healer.py status    # show backoff state

Options:
    --config FILE   services config (default: services.json, or $SERVICE_HEALER_CONFIG)
    --state FILE    backoff state   (default: .service-healer-state.json next to the config)
    --log FILE      JSONL event log (default: service-healer.jsonl next to the config)

Config format (see services.json.example):
    {
      "max_backoff_minutes": 30,
      "services": [
        {"name": "my-api.service",
         "dependencies": [
            {"type": "service", "name": "postgresql.service"},
            {"type": "command", "argv": ["test", "-f", "/path/to/socket"]}
         ]}
      ]
    }

Dependency types:
    service — satisfied when `systemctl is-active <name>` succeeds
    command — satisfied when the argv (run without a shell) exits 0
    file    — {"type": "file", "path": "..."} satisfied when the path exists

All subprocess calls use argv lists. Nothing is ever run through a shell.
"""
import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path


def run(argv, timeout=30):
    """Run an argv list (never a shell). Returns (returncode, stdout, stderr)."""
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr
    except (OSError, subprocess.SubprocessError) as e:
        return 127, "", str(e)


def is_active(name: str) -> bool:
    rc, out, _ = run(["systemctl", "is-active", name], timeout=10)
    return rc == 0 and out.strip() == "active"


def restart_count(name: str) -> int:
    rc, out, _ = run(
        ["systemctl", "show", name, "--property=NRestarts", "--value"], timeout=10
    )
    try:
        return int(out.strip())
    except ValueError:
        return 0


def check_dependency(dep: dict) -> tuple:
    """Returns (satisfied, human-readable detail)."""
    dtype = dep.get("type")
    if dtype == "service":
        ok = is_active(dep["name"])
        return ok, f"service {dep['name']} {'active' if ok else 'NOT active'}"
    if dtype == "command":
        rc, _, _ = run(dep["argv"], timeout=15)
        return rc == 0, f"command {dep['argv']} exited {rc}"
    if dtype == "file":
        ok = Path(dep["path"]).exists()
        return ok, f"file {dep['path']} {'exists' if ok else 'missing'}"
    return False, f"unknown dependency type: {dtype!r}"


def check_dependencies(service: dict) -> tuple:
    """All declared dependencies must pass. Returns (ok, [details])."""
    details = []
    for dep in service.get("dependencies", []):
        ok, detail = check_dependency(dep)
        details.append(detail)
        if not ok:
            return False, details
    return True, details


class Healer:
    def __init__(self, config: dict, state_file: Path, log_file: Path):
        self.services = config.get("services", [])
        self.max_backoff = config.get("max_backoff_minutes", 30)
        self.state_file = state_file
        self.log_file = log_file
        self.state = self._load_state()

    def _load_state(self) -> dict:
        if self.state_file.exists():
            try:
                return json.loads(self.state_file.read_text())
            except (json.JSONDecodeError, OSError):
                pass
        return {}

    def save_state(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(json.dumps(self.state, indent=2))

    def _svc_state(self, name: str) -> dict:
        return self.state.setdefault(
            name, {"restarts": 0, "last_restart": 0, "backoff_minutes": 1}
        )

    def log_event(self, service, was_active, action, success, detail=""):
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "service": service,
            "was_active": was_active,
            "action": action,
            "success": success,
            "detail": detail,
        }
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        with open(self.log_file, "a") as f:
            f.write(json.dumps(entry) + "\n")

    def backoff_wait(self, name: str):
        """Seconds left in backoff for this service, or 0 if it may restart."""
        st = self._svc_state(name)
        remaining = st["last_restart"] + st["backoff_minutes"] * 60 - time.time()
        return max(0, int(remaining))

    def cmd_check(self) -> int:
        print("Service status:")
        for svc in self.services:
            name = svc["name"]
            active = is_active(name)
            status = "running" if active else "DOWN"
            print(f"  {status:7s} {name} (systemd restarts: {restart_count(name)})")
            self.log_event(name, active, "check", active)
        return 0

    def cmd_heal(self) -> int:
        failures = 0
        print("Healing services...")
        for svc in self.services:
            name = svc["name"]
            st = self._svc_state(name)
            if is_active(name):
                st["backoff_minutes"] = 1  # healthy again: reset backoff
                print(f"  {name}: healthy")
                self.log_event(name, True, "check", True)
                continue

            wait = self.backoff_wait(name)
            if wait > 0:
                print(f"  {name}: down, in backoff ({wait}s left) — not restarting")
                self.log_event(name, False, "skip-backoff", False, f"{wait}s left")
                continue

            deps_ok, details = check_dependencies(svc)
            if not deps_ok:
                print(f"  {name}: down, dependencies NOT satisfied — not restarting")
                for d in details:
                    print(f"      - {d}")
                self.log_event(name, False, "skip-deps", False, "; ".join(details))
                continue

            rc, _, err = run(["systemctl", "restart", name])
            ok = rc == 0
            st["restarts"] += 1
            st["last_restart"] = time.time()
            st["backoff_minutes"] = min(self.max_backoff, st["backoff_minutes"] * 2)
            self.log_event(name, False, "restart", ok, err.strip()[:200])
            if ok:
                print(f"  {name}: restarted (next backoff {st['backoff_minutes']}min)")
            else:
                failures += 1
                print(f"  {name}: restart FAILED: {err.strip()[:120]}")
        self.save_state()
        return 1 if failures else 0

    def cmd_status(self) -> int:
        for svc in self.services:
            name = svc["name"]
            st = self._svc_state(name)
            last = st["last_restart"]
            last_s = (
                datetime.fromtimestamp(last, tz=timezone.utc).isoformat()
                if last else "never"
            )
            print(f"{name}:")
            print(f"  healer restarts: {st['restarts']}")
            print(f"  backoff: {st['backoff_minutes']}min (cap {self.max_backoff}min)")
            print(f"  last restart: {last_s}")
        return 0


def load_config(path: Path) -> dict:
    with open(path) as f:
        return json.load(f)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Restart dead systemd services with dependency checks and backoff.")
    parser.add_argument("command", nargs="?", default="check",
                        choices=["check", "heal", "status"])
    parser.add_argument("--config")
    parser.add_argument("--state")
    parser.add_argument("--log")
    args = parser.parse_args(argv)

    config_path = Path(
        args.config or os.getenv("SERVICE_HEALER_CONFIG") or "services.json"
    )
    if not config_path.exists():
        print(f"Config not found: {config_path} (see services.json.example)")
        return 2
    base = config_path.resolve().parent
    state_file = Path(args.state) if args.state else base / ".service-healer-state.json"
    log_file = Path(args.log) if args.log else base / "service-healer.jsonl"

    healer = Healer(load_config(config_path), state_file, log_file)
    if args.command == "check":
        return healer.cmd_check()
    if args.command == "heal":
        return healer.cmd_heal()
    return healer.cmd_status()


if __name__ == "__main__":
    sys.exit(main())
