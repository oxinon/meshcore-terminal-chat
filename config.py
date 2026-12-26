"""Settings from the environment / .env file."""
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


def _parse_float_env(name):
    val = os.environ.get(name)
    if val is None or not val.strip():
        return None
    try:
        return float(val)
    except ValueError:
        return None


def _parse_int_env(name):
    val = os.environ.get(name)
    if val is None or not val.strip():
        return None
    try:
        return int(val)
    except ValueError:
        return None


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
        "tcp_port": int(os.environ.get("MESHCORE_TCP_PORT", "").strip() or DEFAULT_TCP_PORT),
        "serial_port": os.environ.get("MESHCORE_SERIAL_PORT", "/dev/ttyUSB0"),
        "baudrate": int(os.environ.get("MESHCORE_BAUDRATE", "115200")),
        "max_channel_scan": int(os.environ.get("MESHCORE_MAX_CHANNEL_SCAN", "0")),  # 0 = all slots
        "rescan_minutes": int(os.environ.get("MESHCORE_RESCAN_MINUTES", "10")),
        "contacts_active_hours": int(os.environ.get("MESHCORE_CONTACTS_ACTIVE_HOURS", "24")),
        "contacts_limit": int(os.environ.get("MESHCORE_CONTACTS_LIMIT", "20")),
        "exclude_channels": {
            c.strip().lstrip("#").lower()
            for c in os.environ.get("MESHCORE_EXCLUDE_CHANNELS", "").split(",") if c.strip()
        },
        "history_days": int(os.environ.get("MESHCORE_HISTORY_DAYS", "").strip() or 90),
        "history_dms": os.environ.get("MESHCORE_HISTORY_DMS", "1").strip().lower() not in ("0", "no", "false", "off"),
        "history_file": os.path.expanduser(os.environ.get("MESHCORE_HISTORY_FILE", "").strip()) or default_path(),
        "status_interval_sec": int(os.environ.get("MESHCORE_STATUS_INTERVAL_SEC", "120")),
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
            "freq": _parse_float_env("MESHCORE_REGION_FREQ"),
            "bw": _parse_float_env("MESHCORE_REGION_BW"),
            "sf": _parse_int_env("MESHCORE_REGION_SF"),
            "cr": _parse_int_env("MESHCORE_REGION_CR"),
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
