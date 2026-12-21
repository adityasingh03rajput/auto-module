"""Telemetry for background automations.

Mirrors Nus Companion's task tracking: every task logs its initiation,
each iteration (round) and its final completion state. Logs go to stdout
and to telemetry.log beside the client state file so automations are visible.
"""

import json
import os
import time
import threading

_LOCK = threading.Lock()


def _log_path():
    try:
        from .persist import state_path
        return os.path.join(os.path.dirname(state_path()), "telemetry.log")
    except Exception:
        return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "telemetry.log")


def _write(line):
    try:
        with _LOCK:
            with open(_log_path(), "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except Exception:
        pass
    try:
        print(line, flush=True)
    except Exception:
        pass


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def task_init(task_id, instruction, pathway):
    line = "[telemetry] %s task_init id=%s pathway=%s instruction=%s" % (
        now(), task_id, pathway, (instruction or "")[:120].replace("\n", " "))
    _write(line)


def iteration(task_id, round_no, detail=""):
    line = "[telemetry] %s iteration id=%s round=%d %s" % (
        now(), task_id, round_no, (detail or "")[:160].replace("\n", " "))
    _write(line)


def completion(task_id, state, detail=""):
    line = "[telemetry] %s completion id=%s state=%s %s" % (
        now(), task_id, state, (detail or "")[:200].replace("\n", " "))
    _write(line)


def event(name, detail=""):
    line = "[telemetry] %s event=%s %s" % (now(), name, (detail or "")[:200].replace("\n", " "))
    _write(line)
