#!/usr/bin/env python3
"""Tests for service-healer's dependency gate, backoff, and JSONL log.

Run: python3 test_service_healer.py  (or pytest)

No real systemd is touched: systemctl calls are faked by monkeypatching the
module's run()/is_active() seams.
"""
import importlib.util
import json
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("service_healer", HERE / "service-healer.py")
sh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sh)

_ORIG_RUN = sh.run
_ORIG_IS_ACTIVE = sh.is_active


def make_healer(tmp: Path, services, active_map):
    config = {"max_backoff_minutes": 30, "services": services}
    healer = sh.Healer(config, tmp / "state.json", tmp / "log.jsonl")
    sh.is_active = lambda name: active_map.get(name, False)
    return healer


def test_file_dependency():
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "ready"
        ok, _ = sh.check_dependency({"type": "file", "path": str(p)})
        assert not ok
        p.touch()
        ok, _ = sh.check_dependency({"type": "file", "path": str(p)})
        assert ok


def test_command_dependency_uses_argv_no_shell():
    sh.run = _ORIG_RUN  # undo any monkeypatching by earlier tests
    ok, _ = sh.check_dependency({"type": "command", "argv": ["true"]})
    assert ok
    ok, _ = sh.check_dependency({"type": "command", "argv": ["false"]})
    assert not ok
    # A shell metacharacter in an argument must be inert data, not syntax:
    ok, detail = sh.check_dependency(
        {"type": "command", "argv": ["test", "-f", "/nonexistent; rm -rf /"]}
    )
    assert not ok  # file doesn't exist; nothing was executed as a shell


def test_heal_skips_service_with_unsatisfied_deps():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        svc = {"name": "app.service",
               "dependencies": [{"type": "file", "path": str(tmp / "missing")}]}
        healer = make_healer(tmp, [svc], {"app.service": False})
        restarts = []
        sh.run = lambda argv, timeout=30: (restarts.append(argv), (0, "", ""))[1]
        assert healer.cmd_heal() == 0
        assert restarts == []  # never restarted
        events = [json.loads(l) for l in (tmp / "log.jsonl").read_text().splitlines()]
        assert events[-1]["action"] == "skip-deps"


def test_heal_restarts_when_deps_satisfied_and_doubles_backoff():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        ready = tmp / "ready"
        ready.touch()
        svc = {"name": "app.service",
               "dependencies": [{"type": "file", "path": str(ready)}]}
        healer = make_healer(tmp, [svc], {"app.service": False})
        calls = []
        def fake_run(argv, timeout=30):
            calls.append(argv)
            return 0, "active" if "is-active" in argv else "", ""
        sh.run = fake_run
        assert healer.cmd_heal() == 0
        assert ["systemctl", "restart", "app.service"] in calls
        st = healer.state["app.service"]
        assert st["restarts"] == 1 and st["backoff_minutes"] == 2
        events = [json.loads(l) for l in (tmp / "log.jsonl").read_text().splitlines()]
        assert events[-1]["action"] == "restart" and events[-1]["success"] is True


def test_backoff_blocks_immediate_second_restart():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        svc = {"name": "app.service", "dependencies": []}
        healer = make_healer(tmp, [svc], {"app.service": False})
        healer.state["app.service"] = {
            "restarts": 3, "last_restart": time.time(), "backoff_minutes": 8,
        }
        assert healer.backoff_wait("app.service") > 0
        calls = []
        sh.run = lambda argv, timeout=30: (calls.append(argv), (0, "", ""))[1]
        assert healer.cmd_heal() == 0
        assert ["systemctl", "restart", "app.service"] not in calls


def test_healthy_service_resets_backoff():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        svc = {"name": "app.service", "dependencies": []}
        healer = make_healer(tmp, [svc], {"app.service": True})
        healer.state["app.service"] = {
            "restarts": 5, "last_restart": time.time(), "backoff_minutes": 16,
        }
        assert healer.cmd_heal() == 0
        assert healer.state["app.service"]["backoff_minutes"] == 1


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL {t.__name__}: {e}")
    sys.exit(1 if failed else 0)
