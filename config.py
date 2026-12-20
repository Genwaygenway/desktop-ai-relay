"""Unified configuration loader for desktop-ds relay.

Resolution order (highest precedence first):
1. Environment variables (DS_DESKTOP_*)
2. Local JSON config file (DS_DESKTOP_CONFIG or ./config.json, gitignored)
3. Clean standalone defaults (no personal paths or private hostnames)
"""

import json
import os
from pathlib import Path

BASE = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE / "config.json"


def _expand(raw, *, home=None):
    text = str(raw)
    if text.startswith("~/"):
        base_home = Path(home) if home is not None else Path.home()
        return base_home / text[2:]
    return Path(text)


def load_raw(config_path=None):
    path = Path(config_path) if config_path else Path(os.getenv("DS_DESKTOP_CONFIG") or DEFAULT_CONFIG_PATH)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def studio_dir(config=None, *, home=None):
    env = os.getenv("DS_DESKTOP_STUDIO_DIR")
    if env:
        return _expand(env, home=home)
    cfg = load_raw() if config is None else config
    raw = cfg.get("studio_dir")
    if raw:
        return _expand(raw, home=home)
    return BASE / "state" / "standalone-studio"


def quota_log_dir(config=None, *, home=None):
    env = os.getenv("DS_DESKTOP_QUOTA_LOG_DIR")
    if env:
        return _expand(env, home=home)
    cfg = load_raw() if config is None else config
    raw = cfg.get("quota_log_dir")
    if raw:
        return _expand(raw, home=home)
    return BASE / "state" / "quota-log"


def remote_host(config=None):
    env = os.getenv("DS_DESKTOP_REMOTE_HOST")
    if env is not None:
        return env.strip()
    cfg = load_raw() if config is None else config
    return str(cfg.get("remote_host") or "").strip()


def remote_script(config=None):
    env = os.getenv("DS_DESKTOP_REMOTE_SCRIPT")
    if env:
        return env.strip()
    cfg = load_raw() if config is None else config
    return str(cfg.get("remote_script") or r"%USERPROFILE%\.t3\ds-desktop\win_bridge.mjs").strip()


def remote_breaker_sec(config=None):
    env = os.getenv("DS_DESKTOP_REMOTE_BREAKER_SEC")
    if env:
        try:
            return max(1.0, float(env))
        except ValueError:
            pass
    cfg = load_raw() if config is None else config
    try:
        return max(1.0, float(cfg.get("remote_breaker_sec", 15)))
    except (TypeError, ValueError):
        return 15.0


def provider_id(config=None):
    env = os.getenv("DS_DESKTOP_PROVIDER_ID")
    if env:
        return env.strip()
    cfg = load_raw() if config is None else config
    return str(cfg.get("provider_id") or "pi_desktop_ds_relay").strip()


def display_name(config=None):
    env = os.getenv("DS_DESKTOP_DISPLAY_NAME")
    if env:
        return env.strip()
    cfg = load_raw() if config is None else config
    return str(cfg.get("display_name") or "Desktop DS Relay").strip()


def stale_pressed_hours(config=None):
    env = os.getenv("DS_DESKTOP_STALE_PRESSED_HOURS")
    if env:
        try:
            return max(0.25, float(env))
        except ValueError:
            pass
    cfg = load_raw() if config is None else config
    try:
        return max(0.25, float(cfg.get("stale_pressed_hours", 2.0)))
    except (TypeError, ValueError):
        return 2.0
