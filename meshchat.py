#!/usr/bin/env python3
"""
meshchat — MeshCore Terminal Chat

Standalone successor to bridge.py: connects directly to a MeshCore
companion node (e.g. Heltec V4) - over the network (WiFi, TCP) or USB
serial - and IS the chat client itself — no webchat server, no Docker stack required.
Curses interface in the style of hmradio.py & friends: fixed hotkeys
for navigation, a separate insert mode for typing messages (so that
letters typed while composing don't collide with hotkeys).

Carried over from the bridge: automatic channel discovery, channel
chat, direct messages, contact list, device status (battery/radio/TX
power), device settings (name/TX power/reboot), automatic reconnect.
NOT carried over: location map (not useful in a terminal).

@mention detection: incoming channel messages that contain your device
name (or an alias from MESHCORE_MENTION_NAMES) are highlighted, marked
with a 🔔 in the channel list/header, and trigger a terminal bell -
client-side only, MeshCore's protocol has no built-in mention concept.

History is kept in a local, unencrypted SQLite file that only your user
can read (see history.py and MESHCORE_HISTORY_* in .env).

Files: config.py (settings), engine.py (connection and actions), ui.py
(screen and keys), chatview.py (message list), logic.py (rules shared by both), history.py (saved
messages), textutil.py (text width and editing).

Controls — normal mode (chat view):
    Up / Down    Select channel or conversation
    PgUp/PgDn    Scroll, also through older saved messages; End = latest
    /            Search all chats
    Enter / i    Compose a message (insert mode)
    m            Write a direct message to a contact
    N            Create a new channel (name, then optionally a custom key, then slot)
    P            Add a public channel (name 'Public' = the canonical one, any other name = a new topic channel)
    R            Resend the latest message marked with ⚠ in this chat
    T            Send a trace (see which/how many repeaters answer)
    K            Show the selected channel's key (to share it)
    D            Delete the selected channel or conversation (with confirmation)
    c            Toggle contacts view
    g            Toggle device status/settings view
    :            Command line of the node (firmware 1.18+)
    r            Rescan channels (while disconnected: retry right away)
    q            Quit

Additionally in the contacts view:
    Enter        Write a direct message to the selected contact
    D            Delete the selected contact (with confirmation)
    a            Toggle between recently active and all contacts
    r            Refresh contact list

Additionally in the settings view:
    n            Change device name
    t            Set TX power
    a            Send advert (zero-hop, direct neighbors only)
    A            Send flood advert (network-wide)
    s            Set the device's default flood scope (region, for repeaters)
    r            Reboot device (with confirmation)

Insert mode:
    Enter        Send / confirm
    Left/Right, Home/End, Backspace/Del, Ctrl-U, Ctrl-W    Edit the text
    Up/Down      Choose the recipient of a direct message (type to search)
    Esc          Cancel
"""
import argparse
import curses
import logging
import logging.handlers
import os
import sys

from config import DEFAULT_TCP_PORT, load_config
from engine import MeshEngine
from ui import run_tui


def configure_logging():
    """meshcore (and potentially other libraries) log straight to stderr
    by default — e.g. meshcore/__init__.py calls
    `logging.basicConfig(level=logging.INFO)` on import. While curses is
    managing the screen, any direct terminal output from outside curses
    wrecks its internal redraw state (missing box borders, screen
    garbage). So we strip ALL handlers here and log to a file instead —
    the log stays readable, it just no longer lands in the middle of the
    UI."""
    log_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "meshchat.log")
    file_handler = logging.handlers.RotatingFileHandler(
        log_path, maxBytes=1_000_000, backupCount=1, encoding="utf-8")
    file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in list(root.handlers):
        root.removeHandler(h)
    root.addHandler(file_handler)

    # If some module attached its own handler directly to its named
    # logger (instead of going through the root logger), cut that too —
    # everything else then flows through root via propagation.
    for name in ("meshcore", "asyncio"):
        lg = logging.getLogger(name)
        lg.handlers = []
        lg.propagate = True

    return log_path


def parse_args():
    parser = argparse.ArgumentParser(description="MeshCore terminal chat")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--host", help="connect over the network to this IP/hostname")
    group.add_argument("--serial", metavar="PORT", help="connect over USB, e.g. /dev/ttyACM0")
    parser.add_argument("--port", type=int, help=f"TCP port (default {DEFAULT_TCP_PORT})")
    return parser.parse_args()


def main():
    args = parse_args()
    if args.host:
        os.environ.update(MESHCORE_CONNECTION="tcp", MESHCORE_TCP_HOST=args.host)
    if args.serial:
        os.environ.update(MESHCORE_CONNECTION="serial", MESHCORE_SERIAL_PORT=args.serial)
    if args.port:
        os.environ["MESHCORE_TCP_PORT"] = str(args.port)
    cfg = load_config()
    log_path = configure_logging()
    print(f"meshchat starting … (logs: {log_path})")
    engine = MeshEngine(cfg)
    engine.start()
    try:
        curses.wrapper(run_tui, engine)
    except KeyboardInterrupt:
        pass
    finally:
        engine.stop()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
