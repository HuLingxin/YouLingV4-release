# -*- coding: utf-8 -*-
"""Hierarchical per-launch log files under logs/YYYY/MM/DD/."""
import json
import logging
import tempfile
from datetime import datetime

from config import LOG_DIR

_configured = False
_SESSION_STATE_NAME = "session_state.json"


def _atomic_write_json(path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with open(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        import os
        os.replace(tmp, str(path))
    except BaseException:
        try:
            import os
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _next_session_number(now: datetime) -> int:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    state_path = LOG_DIR / _SESSION_STATE_NAME
    state = {}
    if state_path.exists():
        try:
            with open(state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                state = data
        except (OSError, ValueError):
            state = {}

    key = now.strftime("%Y%m%d")
    count = int(state.get(key, 0)) + 1
    state[key] = count
    _atomic_write_json(state_path, state)
    return count


def setup_file_logging() -> str:
    """Configure file logging for this launch and return the log file path.

    Path layout:
        logs/YYYY/MM/DD/YYYYMMDD_N.log
    where N is the launch number for that calendar day. The counter is
    incremented once per real process launch; tray minimize/reopen does not
    start a new process and therefore does not increment it.
    """
    global _configured
    if _configured:
        return ""
    _configured = True

    root = logging.getLogger("youling")
    if root.handlers:
        return ""

    now = datetime.now()
    count = _next_session_number(now)
    day_dir = LOG_DIR / now.strftime("%Y") / now.strftime("%m") / now.strftime("%d")
    day_dir.mkdir(parents=True, exist_ok=True)
    log_path = day_dir / f"{now.strftime('%Y%m%d')}_{count}.log"

    root.setLevel(logging.DEBUG)
    handler = logging.FileHandler(str(log_path), encoding="utf-8")
    handler.setLevel(logging.DEBUG)
    handler.setFormatter(logging.Formatter(
        "%(asctime)s | %(levelname)-5s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    ))
    root.addHandler(handler)
    return str(log_path)
