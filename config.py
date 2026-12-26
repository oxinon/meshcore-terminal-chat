"""Settings from the environment / .env file."""
import math
import os
import sys

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from history import default_path

DEFAULT_TCP_PORT = 5000      # fixed in the MeshCore WiFi companion firmware


def die(msg):
    print(f"Error: {msg}", file=sys.stderr)
    sys.exit(1)


def _number(name, default, minimum=None, maximum=None, kind=int):
    """A number from the environment, `default` if it is unset or empty.
    Stops with a clear message if the value makes no sense."""
    text = os.environ.get(name, "").strip()
    if not text:
        return default
    what = "a whole number" if kind is int else "a number (with a point, e.g. 869.618)"
    try:
        value = kind(text)
        if not math.isfinite(value):
            raise ValueError
    except ValueError:
        die(f"{name} must be {what}, not '{text}'.")
    if minimum is not None and value < minimum:
        die(f"{name} must be at least {minimum}, not {text}.")
    if maximum is not None and value > maximum:
        die(f"{name} must be at most {maximum}, not {text}.")
    return value


def load_config():
    tcp_host = os.environ.get("MESHCORE_TCP_HOST", "").strip()
    connection = os.environ.get("MESHCORE_CONNECTION", "").strip().lower()
    if not connection:
        connection = "tcp" if tcp_host else "serial"
    if connection not in ("tcp", "serial"):
        die(f"MESHCORE_CONNECTION must be 'tcp' or 'serial', not '{connection}'.")
    return {
        "connection": connection,
        "tcp_host": tcp_host,
        "tcp_port": _number("MESHCORE_TCP_PORT", DEFAULT_TCP_PORT, 1, 65535),
        "serial_port": os.environ.get("MESHCORE_SERIAL_PORT", "/dev/ttyUSB0"),
        "baudrate": _number("MESHCORE_BAUDRATE", 115200, 1),
        "max_channel_scan": _number("MESHCORE_MAX_CHANNEL_SCAN", 0, 0),  # 0 = all slots
        "rescan_minutes": _number("MESHCORE_RESCAN_MINUTES", 10, 1),
        "contacts_active_hours": _number("MESHCORE_CONTACTS_ACTIVE_HOURS", 24, 1),
        "contacts_limit": _number("MESHCORE_CONTACTS_LIMIT", 20, 1),
        "exclude_channels": {
            c.strip().lstrip("#").lower()
            for c in os.environ.get("MESHCORE_EXCLUDE_CHANNELS", "").split(",") if c.strip()
        },
        "history_days": _number("MESHCORE_HISTORY_DAYS", 90, 0),
        "history_dms": os.environ.get("MESHCORE_HISTORY_DMS", "1").strip().lower() not in ("0", "no", "false", "off"),
        "history_file": os.path.expanduser(os.environ.get("MESHCORE_HISTORY_FILE", "").strip()) or default_path(),
        "dm_bell": os.environ.get("MESHCORE_DM_BELL", "1").strip().lower() not in ("0", "no", "false", "off"),
        "status_interval_sec": _number("MESHCORE_STATUS_INTERVAL_SEC", 120, 1),
        # Extra names/nicknames that count as "you" in channel messages, on
        # top of the device's own name (always checked automatically).
        # Comma-separated, e.g. if people call you something other than
        # your exact device name. Matched whole-word, case-insensitive,
        # with or without a leading '@'.
        "mention_names": {
            n.strip() for n in os.environ.get("MESHCORE_MENTION_NAMES", "").split(",") if n.strip()
        },
        # Purely informational label + optional, EXPLICIT radio parameters.
        # meshcore has no "set region" command that takes a name like
        # "EU868" - the app presets just call set_radio(freq,bw,sf,cr)
        # with concrete numbers under the hood. So deliberately no
        # preset guessing here: only applied when all four values are
        # explicitly set.
        "region": {
            "name": os.environ.get("MESHCORE_REGION_NAME") or None,
            "freq": _number("MESHCORE_REGION_FREQ", None, kind=float),
            "bw": _number("MESHCORE_REGION_BW", None, kind=float),
            "sf": _number("MESHCORE_REGION_SF", None),
            "cr": _number("MESHCORE_REGION_CR", None),
        },
        # Optional flood scope applied once at startup (device-wide
        # "default flood scope", same concept as the MeshCore app's
        # Experimental Settings -> "Default Region Scope"). Without a
        # matching scope, repeaters that have scope filtering enabled
        # won't rebroadcast your messages at all. Empty/unset = classic
        # unscoped flood (the previous, pre-scopes behavior). A plain
        # region name is fine, e.g. "hansemesh" or "de-hh" - the leading
        # "#" is added automatically if you leave it off.
        "flood_scope": os.environ.get("MESHCORE_FLOOD_SCOPE", "").strip() or None,
    }


def connection_label(cfg):
    if cfg["connection"] == "tcp":
        return f"{cfg['tcp_host']}:{cfg['tcp_port']}"
    return cfg["serial_port"]
