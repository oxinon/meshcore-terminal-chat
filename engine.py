"""Connection to the MeshCore node and everything that happens on it."""
import asyncio
import logging
import random
import re
import sys
import threading
import time
from collections import defaultdict, deque

try:
    from meshcore import MeshCore, EventType
except ImportError:
    print("Error: module 'meshcore' is missing. Install with:\n"
          "    pip install -r requirements.txt", file=sys.stderr)
    sys.exit(1)

from config import connection_label
from history import History, channel_id
from logic import CLI_HELP, CLI_MIN_FIRMWARE, SYSTEM_KEY, cli_masked, dm_key, is_dm
from textutil import channel_display_name, clean_text

CONNECT_TIMEOUT_TCP = 10     # seconds; an unreachable IP would otherwise block for minutes
CONNECT_TIMEOUT_SERIAL = 40  # the library tries several DTR settings in turn
HEARTBEAT_SEC = 15           # TCP only: a dead WiFi link produces no event by itself
HEARTBEAT_TIMEOUT = 5
SHORT_SESSION_SEC = 30       # kicked out faster than this = suspicious
DISPLACED_PAUSE_SEC = 60
CONTACTS_REFRESH_SEC = 5     # adverts often come in bursts, fetch contacts at most this often
MESSAGES_PER_CHAT = 300      # kept in memory / loaded from the history

# MeshCore's single, world-shared "Public" channel uses this fixed 16-byte
# key on every node/app - it is NOT derived from the name "Public" in any
# way. This is different from "#hashtag" channels (see action_create_channel),
# whose key IS derived from their own name and is therefore only "private"
# in the sense that you have to know/guess the name - anyone who does can
# decrypt it. Creating a channel named "Public" without using this exact
# key produces a channel that *looks* public in the UI but is actually
# isolated from everyone else's real Public channel, since the keys differ.
PUBLIC_CHANNEL_SECRET_HEX = "8b3387e9c5cdea6ac9e5edbaa115cd72"


def is_timeout(result):
    """The library reports a missing answer as an ERROR event too - tell it
    apart from an actual error answer sent by the node."""
    return (result.type == EventType.ERROR and isinstance(result.payload, dict)
            and "error_code" not in result.payload)


def error_text(result):
    if is_timeout(result):
        return "no answer from the node"
    payload = result.payload if isinstance(result.payload, dict) else {}
    return str(payload.get("code_string") or result.payload)


# MeshEngine — runs in a background thread with its own asyncio loop.
# The curses UI only reads snapshots and sends actions over via
# run_coroutine_threadsafe, so it never blocks.
class MeshEngine:
    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()

        self.loop = None
        self.meshcore = None
        self._stop_evt = None
        self._retry_evt = None
        self._startup_settings_applied = False
        self.channel_slots = cfg["max_channel_scan"] or 40
        self._thread = threading.Thread(target=self._thread_main, daemon=True)

        self.node_connected = False
        self.status_text = "Starting …"
        self.channels = {}          # idx -> name
        self.channel_secrets = {}   # idx -> hex key (16 bytes)
        self.channel_order = []
        self.messages = defaultdict(lambda: deque(maxlen=MESSAGES_PER_CHAT))  # key -> [ {ts,kind,sender,text,meta} ]
        self.contacts = []
        self._contacts_lastmod = 0     # newest change we know of, by the node's clock
        self._contacts_lock = None
        self._contacts_changed = None
        self.device_status = {}
        self.device_info = {}          # firmware, model, WiFi - read once per connection
        self.cli_log = deque(maxlen=200)   # (kind, text), kind: cmd | reply | error; never saved
        self._cli_lock = None
        self.last_result = None
        self.unread = {}               # key -> number of unread messages
        self.unread_mentions = set()   # keys with an unread @mention
        self.mention_count = 0         # mentions received since start
        self.alert_count = 0           # messages worth a bell since start
        self.chat_ids = {}             # channel idx -> id in the history
        self._buffered_until = 0.0     # until then, incoming messages may be old ones
        self.dm_names = {}             # conversation -> last known name
        self.history = History(cfg["history_file"], cfg["history_days"])
        self.history.prune()
        if cfg["history_dms"]:
            for chat_id in self.history.dm_chats():
                self._load_history(chat_id, chat_id)
        if self.history.error:
            self._append_message(SYSTEM_KEY, "sys", None, f"⚠ Message history is off: {self.history.error}")
        self.flood_scope_name = None   # last known device-side default flood scope (None = unscoped)

    # ── Lifecycle ──────────────────────────────────────────────────
    def start(self):
        self._thread.start()

    def stop(self):
        if self.loop and self._stop_evt:
            try:
                self.loop.call_soon_threadsafe(self._stop_evt.set)
            except RuntimeError:
                pass   # loop already closed (engine ended by itself)
        self._thread.join(timeout=5)
        self.history.close()

    def _thread_main(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._main())
        except Exception as e:
            with self.lock:
                self.status_text = f"Fatal error: {e}"
        finally:
            self.loop.close()

    async def _main(self):
        self._stop_evt = asyncio.Event()
        self._retry_evt = asyncio.Event()
        self._cli_lock = asyncio.Lock()
        self._contacts_lock = asyncio.Lock()
        self._contacts_changed = asyncio.Event()

        supervisor = asyncio.create_task(self._supervise())
        stopper = asyncio.create_task(self._stop_evt.wait())
        try:
            await asyncio.wait({supervisor, stopper}, return_when=asyncio.FIRST_COMPLETED)
            if supervisor.done():
                supervisor.result()   # only ends by itself on an unexpected error
        finally:
            # Leave nothing pending behind, otherwise asyncio logs
            # "Task was destroyed but it is pending!" for each leftover.
            supervisor.cancel()
            await asyncio.wait({supervisor}, timeout=4)
            rest = asyncio.all_tasks() - {asyncio.current_task()}
            for task in rest:
                task.cancel()
            if rest:
                await asyncio.wait(rest, timeout=1)

    def submit(self, coro):
        """Schedules a coroutine on the engine loop - safe to call from
        the curses UI thread. Returns a concurrent.futures.Future (only
        actually waited on for reboot)."""
        if self.loop is None:
            return None
        try:
            return asyncio.run_coroutine_threadsafe(coro, self.loop)
        except RuntimeError:
            return None

    def snapshot(self):
        with self.lock:
            return {
                "node_connected": self.node_connected,
                "status_text": self.status_text,
                "channels": dict(self.channels),
                "channel_secrets": dict(self.channel_secrets),
                "channel_order": list(self.channel_order),
                "messages": {k: list(v) for k, v in self.messages.items()},
                "contacts": list(self.contacts),
                "device_status": dict(self.device_status),
                "device_info": dict(self.device_info),
                "cli_log": list(self.cli_log),
                "last_result": dict(self.last_result) if self.last_result else None,
                "flood_scope_name": self.flood_scope_name,
                "unread": dict(self.unread),
                "unread_mentions": set(self.unread_mentions),
                "alert_count": self.alert_count,
                "dm_names": dict(self.dm_names),
            }

    def _chat_id(self, key):
        """Id of a chat in the history, None if it is not to be saved."""
        if is_dm(key):
            return key if self.cfg["history_dms"] else None
        return self.chat_ids.get(key)

    @staticmethod
    def _clean(messages):
        """Saved messages may come from a version that did not clean them."""
        for m in messages:
            m["sender"], m["text"] = clean_text(m["sender"] or "") or None, clean_text(m["text"])
        return messages

    def history_page(self, key, before=None, after=None, limit=200):
        """Saved messages of a chat right before/after a message id."""
        with self.lock:
            chat_id = self._chat_id(key)
        return self._clean(self.history.page(chat_id, before, after, limit)) if chat_id else []

    def search(self, query, limit=200):
        """[(key, message)], newest first, from all chats that are listed."""
        with self.lock:
            chats = {self._chat_id(key): key for key in [*self.channels, *filter(is_dm, self.messages)]}
            chats.pop(None, None)
            unsaved = [(key, m) for key, chat in self.messages.items() for m in chat
                       if m["id"] is None and m["kind"] != "sys" and query.casefold() in m["text"].casefold()]
        saved = [(chats[chat_id], m) for chat_id, m in self.history.search(query, list(chats), limit)]
        self._clean([m for _, m in saved])
        return sorted(saved + unsaved, key=lambda x: x[1]["ts"], reverse=True)[:limit]

    def _load_history(self, key, chat_id):
        """Call with self.lock held (or before the thread is started)."""
        messages, unread, mention = self.history.load(chat_id, MESSAGES_PER_CHAT)
        self._clean(messages)
        self.messages[key] = deque(messages, maxlen=MESSAGES_PER_CHAT)
        for m in messages:
            name = m["sender"] if m["kind"] == "in" else m["meta"].get("to")
            if is_dm(key) and name:
                self.dm_names[key] = name
        self._forget_unread(key)
        if unread:
            self.unread[key] = unread
        if mention:
            self.unread_mentions.add(key)

    def _forget_unread(self, key):
        self.unread.pop(key, None)
        self.unread_mentions.discard(key)

    def mark_read(self, key):
        with self.lock:
            if key in self.unread:
                self._forget_unread(key)
                chat_id = self._chat_id(key)
                if chat_id:
                    self.history.mark_read(chat_id)

    def _append_message(self, key, kind, sender, text, meta=None, ts=None):
        """Chat messages are kept in the history, system notes are not.
        Returns the message; its "id" in the history is None if not saved."""
        msg = {"ts": ts or time.time(), "kind": kind, "sender": clean_text(sender or "") or None,
               "text": clean_text(text), "meta": meta or {}, "id": None}
        with self.lock:
            self.messages[key].append(msg)
            if kind == "in":
                self.unread[key] = self.unread.get(key, 0) + 1
                if msg["meta"].get("mention"):
                    self.unread_mentions.add(key)
                    self.mention_count += 1
                if msg["meta"].get("mention") or (is_dm(key) and self.cfg["dm_bell"]):
                    self.alert_count += 1
            chat_id = self._chat_id(key)
            if chat_id and kind != "sys":
                msg["id"] = self.history.add(chat_id, msg, kind == "in")
        return msg

    def _set_delivery(self, msg, status, note=""):
        """Status of an own message: pending, delivered, unconfirmed or
        failed."""
        with self.lock:   # replaced, not changed: snapshots share the old one
            msg["meta"] = {**msg["meta"], "status": status, "note": note}
            if msg["id"] is not None:
                self.history.set_meta(msg["id"], msg["meta"])

    def _message_time(self, payload):
        """Live messages get the arrival time, because the clocks of other
        nodes are often wrong. Only for messages the node had buffered is
        the sender's time the better guess, if it is plausible."""
        now = time.time()
        sent = payload.get("sender_timestamp") or 0
        if time.monotonic() < self._buffered_until and now - 90 * 86400 < sent < now:
            return sent
        return now

    def _set_status(self, connected, text):
        with self.lock:
            self.node_connected = connected
            self.status_text = text

    @property
    def _commands(self):
        mc = self.meshcore
        if mc is None:
            raise RuntimeError("not connected to the node")
        return mc.commands

    def _set_last_result(self, ok, msg):
        with self.lock:
            self.last_result = {"ok": ok, "msg": msg, "ts": time.time()}

    # ── Connection to the node ──────────────────────────────────────
    # One loop owns the whole connection: connect -> run session -> tear
    # down -> wait -> connect again. The library's own auto-reconnect stays
    # off, because two reconnect mechanisms would get in each other's way.
    async def _open_connection(self):
        if self.cfg["connection"] == "tcp":
            if not self.cfg["tcp_host"]:
                raise RuntimeError("MESHCORE_TCP_HOST is not set")
            attempt = MeshCore.create_tcp(self.cfg["tcp_host"], self.cfg["tcp_port"])
            timeout = CONNECT_TIMEOUT_TCP
            hint = "Is this a WiFi companion firmware?"
        else:
            attempt = MeshCore.create_serial(self.cfg["serial_port"], self.cfg["baudrate"])
            timeout = CONNECT_TIMEOUT_SERIAL
            hint = "Is the USB companion firmware running? Is the port free?"
        try:
            mc = await asyncio.wait_for(attempt, timeout)
        except asyncio.TimeoutError:
            raise RuntimeError(f"no connection within {timeout}s") from None
        if mc is None:
            raise RuntimeError(f"no response from the node. {hint}")
        return mc

    async def _close_connection(self, mc):
        for step in (mc.disconnect, mc.connection_manager.disconnect):
            try:
                await asyncio.wait_for(step(), 1.5)
                return
            except Exception:
                continue   # second step: at least close the transport itself

    async def _pause(self, seconds):
        """Waits before the next connection attempt; 'r' cuts it short."""
        self._retry_evt.clear()
        try:
            await asyncio.wait_for(self._retry_evt.wait(), seconds)
        except asyncio.TimeoutError:
            pass

    async def _supervise(self):
        label = connection_label(self.cfg)
        delay = 3
        kicks = 0
        while True:
            self._set_status(False, f"Connecting to {label} …")
            try:
                mc = await self._open_connection()
            except Exception as e:
                logging.warning("Connection to node failed: %s", e)
                self._set_status(False, f"Connection failed: {e} – retrying in {delay}s")
                await self._pause(delay)
                delay = min(delay * 2, 30)
                continue

            delay = 3
            started = time.monotonic()
            reason = await self._run_connection(mc)
            logging.warning("Connection to node lost: %s", reason)

            # The node serves exactly one network client: a new one makes it
            # close the existing connection. If the other client reconnects
            # automatically as well, both would kick each other out forever.
            if reason == "tcp_disconnect":
                short = time.monotonic() - started < SHORT_SESSION_SEC
                kicks = kicks + 1 if short else 1
            else:
                kicks = 0
            if kicks >= 3:
                self._set_status(False, f"Node keeps closing the connection - probably another network "
                                        f"client is using it. Next try in {DISPLACED_PAUSE_SEC}s (r = now)")
                await self._pause(DISPLACED_PAUSE_SEC)
            else:
                self._set_status(False, "Connection lost – reconnecting …")
                await self._pause(3)

    async def _run_connection(self, mc):
        """Runs one connection until it is lost; returns the reason."""
        lost = asyncio.get_running_loop().create_future()

        def on_disconnected(event):
            if not lost.done():
                lost.set_result((event.payload or {}).get("reason") or "disconnected")

        mc.subscribe(EventType.DISCONNECTED, on_disconnected)
        if not mc.is_connected:
            lost.set_result("disconnected")
        self.meshcore = mc
        self._contacts_changed.clear()
        session = asyncio.create_task(self._session())
        follower = asyncio.create_task(self._follow_contacts())
        try:
            await asyncio.wait({session, lost}, return_when=asyncio.FIRST_COMPLETED)
            if lost.done():
                return lost.result()
            try:
                return session.result()
            except Exception as e:
                logging.exception("Session failed")
                return f"error: {e}"
        finally:
            self.meshcore = None
            session.cancel()
            follower.cancel()
            await asyncio.wait({session, follower}, timeout=1)
            await self._close_connection(mc)

    async def _session(self):
        """Everything that happens on an established connection. Only
        returns (with a reason) when the node stops answering."""
        self._set_status(False, "Connected – loading channels and contacts …")
        await self._push_status()   # device name first, needed for @mentions
        info = await self._commands.send_device_query()
        if info.type != EventType.ERROR and not self.cfg["max_channel_scan"]:
            self.channel_slots = (info.payload or {}).get("max_channels") or self.channel_slots
        await self._read_device_info(info.payload if info.type != EventType.ERROR else {})

        steps = [("Channel scan", self._setup_channels), ("Loading contacts", self._refresh_contacts)]
        if not self._startup_settings_applied:
            steps = [("Region setting", self._apply_region_if_configured),
                     ("Flood scope setup", self._apply_flood_scope_if_configured)] + steps
        for what, step in steps:
            try:
                await step()
            except Exception as e:
                self._append_message(SYSTEM_KEY, "sys", None, f"⚠ {what} failed: {e}")
        self._startup_settings_applied = True

        # Only now fetch messages: the node hands each buffered message out
        # once, and without the channel list they could not be assigned.
        self._subscribe_events()
        self._buffered_until = float("inf")
        while (await self._commands.get_msg()).type not in (EventType.NO_MORE_MSGS, EventType.ERROR):
            pass
        await self.meshcore.start_auto_message_fetching()
        self._buffered_until = time.monotonic() + 1   # events are delivered slightly later
        self._set_status(True, "Connected.")

        interval = self.cfg["status_interval_sec"]
        if self.cfg["connection"] == "tcp":
            interval = min(interval, HEARTBEAT_SEC)
        rescan_sec = self.cfg["rescan_minutes"] * 60
        next_rescan = time.monotonic() + rescan_sec
        while True:
            await asyncio.sleep(interval)
            if not await self._push_status():
                await asyncio.sleep(2)
                if not await self._push_status():
                    return "no_answer"
            if time.monotonic() >= next_rescan:
                next_rescan = time.monotonic() + rescan_sec
                self.history.prune()
                try:
                    await self._setup_channels()
                except Exception as e:
                    self._append_message(SYSTEM_KEY, "sys", None, f"⚠ Channel scan failed: {e}")
                try:   # complete list, in case a change was missed
                    await self._refresh_contacts()
                except Exception as e:
                    logging.warning("Loading contacts failed: %s", e)

    def _subscribe_events(self):
        self.meshcore.subscribe(EventType.CHANNEL_MSG_RECV, self._on_channel_msg)
        self.meshcore.subscribe(EventType.CONTACT_MSG_RECV, self._on_contact_msg)
        for event_type in (EventType.NEW_CONTACT, EventType.ADVERTISEMENT, EventType.PATH_UPDATE):
            self.meshcore.subscribe(event_type, self._on_contact_change)
        self.meshcore.subscribe(EventType.CONTACT_DELETED, self._on_contact_deleted)

    @staticmethod
    def _extract_signal(payload):
        meta = {}
        if payload.get("SNR") is not None:
            meta["snr"] = payload["SNR"]
        if payload.get("RSSI") is not None:
            meta["rssi"] = payload["RSSI"]
        if payload.get("path_len") is not None:
            meta["path_len"] = payload["path_len"]
        return meta

    def _mention_names(self):
        """Names that count as "you" being addressed in a channel message:
        your device's current name plus any MESHCORE_MENTION_NAMES
        aliases. Re-read live each time since the device name can change
        at runtime (settings view 'n')."""
        names = set(self.cfg.get("mention_names") or ())
        dev_name = (self.device_status or {}).get("name")
        if dev_name and dev_name.strip():
            names.add(dev_name.strip())
        return {n for n in names if n}

    def _is_mention(self, text):
        """MeshCore's protocol has no structured '@mention' concept - a
        channel message is just text ("sender: message"), so this is a
        plain, client-side whole-word, case-insensitive name search, with
        or without a leading '@'. Good enough to stop scrolling past your
        own name in a busy channel. The sender's name does not count,
        otherwise every message from "Joe Base" would mention "Joe"."""
        _, separator, body = (text or "").partition(": ")
        if separator:
            text = body
        if not text:
            return False
        for name in self._mention_names():
            try:
                if re.search(r'(?<!\w)@?' + re.escape(name) + r'(?!\w)', text, re.IGNORECASE):
                    return True
            except re.error:
                continue
        return False

    async def _on_channel_msg(self, event):
        payload = event.payload or {}
        idx = payload.get("channel_idx")
        text = payload.get("text", "")
        if idx in self.channels:
            meta = self._extract_signal(payload)
            if self._is_mention(text):
                meta["mention"] = True
            self._append_message(idx, "in", None, text, meta, ts=self._message_time(payload))

    async def _on_contact_msg(self, event):
        payload = event.payload or {}
        prefix = payload.get("pubkey_prefix") or ""
        mc = self.meshcore
        contact = mc.get_contact_by_key_prefix(prefix) if mc and prefix else None
        if contact:
            key = dm_key(contact.get("public_key"))
        else:   # possibly a removed contact we already have a conversation with
            key = dm_key(prefix)
            if prefix:
                key = next((k for k in list(self.messages) if is_dm(k) and k.startswith(key)), key)
        name = (contact or {}).get("adv_name") or self.dm_names.get(key) or prefix or "unknown"
        text = payload.get("text", "")
        meta = self._extract_signal(payload)
        with self.lock:
            self.dm_names[key] = clean_text(name)
        self._append_message(key, "in", name, text, meta, ts=self._message_time(payload))

    async def _on_contact_change(self, event):
        self._contacts_changed.set()

    async def _on_contact_deleted(self, event):
        """The node dropped a contact by itself to make room for a new one."""
        self._forget_contact((event.payload or {}).get("pubkey"))

    # ── Channels / contacts / status ─────────────────────────────────
    async def _apply_region_if_configured(self):
        r = self.cfg.get("region") or {}
        freq, bw, sf, cr = r.get("freq"), r.get("bw"), r.get("sf"), r.get("cr")
        if freq is None and bw is None and sf is None and cr is None:
            return  # nothing configured - node's existing radio setting stays untouched
        if None in (freq, bw, sf, cr):
            self._append_message(SYSTEM_KEY, "sys", None,
                                  "⚠ MESHCORE_REGION_* is only partially set - FREQ/BW/SF/CR must "
                                  "all four be specified. Skipped, radio setting unchanged.")
            return
        result = await self._commands.set_radio(freq, bw, sf, cr)
        if result.type == EventType.ERROR:
            raise RuntimeError(str(result.payload))
        label = f" ({r['name']})" if r.get("name") else ""
        self._append_message(SYSTEM_KEY, "sys", None,
                              f"ℹ Region{label} applied: {freq}MHz / {bw}kHz / SF{sf} / CR{cr}")
        try:
            await self._commands.send_appstart()
        except Exception:
            pass

    # ── Flood scope ("region scope") ─────────────────────────────────
    # Without a matching scope, repeaters with scope filtering enabled
    # silently drop your flood traffic (adverts, unscoped DMs/logins,
    # channels without their own scope) instead of repeating it - see
    # https://hansemesh.de/anleitungen/scopes-einrichten/. This sets the
    # device-wide *default* scope via the companion protocol's
    # SET_DEFAULT_FLOOD_SCOPE command (meshcore-py: set_default_flood_scope());
    # it's the same setting as the MeshCore app's Experimental Settings ->
    # "Default Region Scope". Per-channel scope overrides are an app-only
    # concept for now - the companion protocol has no per-channel scope
    # command, so that part is out of scope here (pun intended).
    async def _refresh_flood_scope(self):
        if not hasattr(self._commands, "get_default_flood_scope"):
            return  # older meshcore library - silently skip, nothing to show
        result = await self._commands.get_default_flood_scope()
        if result.type == EventType.ERROR:
            return
        payload = result.payload or {}
        with self.lock:
            self.flood_scope_name = payload.get("scope_name") or None

    async def _set_default_flood_scope(self, scope):
        if not hasattr(self._commands, "set_default_flood_scope"):
            raise RuntimeError(
                "installed 'meshcore' library is too old for flood scopes "
                "(needs set_default_flood_scope() - run: pip install -U meshcore)")
        result = await self._commands.set_default_flood_scope(scope)
        if result.type == EventType.ERROR:
            raise RuntimeError(str(result.payload))
        await self._refresh_flood_scope()

    async def _apply_flood_scope_if_configured(self):
        scope = self.cfg.get("flood_scope")
        if not scope:
            # Nothing to apply, but still show whatever the device already
            # has configured (e.g. set previously via the app).
            try:
                await self._refresh_flood_scope()
            except Exception:
                pass
            return
        await self._set_default_flood_scope(scope)
        label = self.flood_scope_name or scope
        self._append_message(SYSTEM_KEY, "sys", None, f"ℹ Flood scope set to \u201e{label}\u201c.")

    async def action_set_flood_scope(self, scope_str):
        scope = scope_str.strip() or None
        try:
            await self._set_default_flood_scope(scope)
            label = self.flood_scope_name or "unscoped (classic flood)"
            self._set_last_result(True, f"Flood scope set to \u201e{label}\u201c.")
        except Exception as e:
            self._set_last_result(False, f"Setting flood scope failed: {e}")

    async def _setup_channels(self):
        channels = {}
        secrets = {}
        for idx in range(self.channel_slots):
            result = await self._commands.get_channel(idx)
            if is_timeout(result):   # keep the known list instead of a truncated one
                raise RuntimeError("the node did not answer")
            if result.type == EventType.ERROR:
                break
            payload = result.payload or {}
            name = payload.get("channel_name", "").strip()
            if name:
                channels[idx] = name
                secret = payload.get("channel_secret")
                if secret:
                    secrets[idx] = secret.hex()
        filtered = {
            idx: name for idx, name in channels.items()
            if name.lstrip("#").strip().lower() not in self.cfg["exclude_channels"]
        }
        with self.lock:
            self.channels = {idx: clean_text(name) for idx, name in filtered.items()}
            for idx in set(self.chat_ids) - set(filtered):   # channel is gone
                del self.chat_ids[idx]
                self.messages.pop(idx, None)
                self._forget_unread(idx)
            for idx, name in filtered.items():
                chat_id = channel_id(name, secrets.get(idx))
                if self.chat_ids.get(idx) != chat_id:        # new, or slot reused
                    self.chat_ids[idx] = chat_id
                    self._load_history(idx, chat_id)
            self.channel_order = sorted(filtered.keys())
            self.channel_secrets = {idx: secrets[idx] for idx in filtered if idx in secrets}

    async def _refresh_contacts(self, only_changes=False):
        """Returns False if the node did not deliver the contacts."""
        async with self._contacts_lock:   # the node handles one listing at a time
            # One second of overlap: another contact may have changed within
            # the same second, right after the last fetch.
            since = max(0, self._contacts_lastmod - 1) if only_changes else 0
            mc = self.meshcore
            result = await self._commands.get_contacts(lastmod=since)
            if result.type == EventType.ERROR:
                return False
            lastmod = result.attributes.get("lastmod") or 0
            if since:
                self._contacts_lastmod = max(self._contacts_lastmod, lastmod)   # 0 = no changes
            else:
                self._contacts_lastmod = lastmod
                for key in set(mc.contacts) - set(result.payload):   # the library never removes any
                    del mc.contacts[key]
            with self.lock:
                self.contacts = [{**c, "adv_name": clean_text(c.get("adv_name") or "")}
                                 for c in mc.contacts.values()]
                self.device_status["contacts_count"] = len(self.contacts)
                self._update_conversations()
            return True

    def _update_conversations(self):
        """Applies the contact list to the conversations: current names, and
        unknown senders who have become known. Call with self.lock held."""
        for c in self.contacts:
            key = dm_key(c["public_key"])
            short = dm_key(c["public_key"][:12])
            if short in self.messages:
                merged = sorted([*self.messages.pop(short), *self.messages[key]], key=lambda m: m["ts"])
                self.messages[key] = deque(merged, maxlen=MESSAGES_PER_CHAT)
                self.dm_names.pop(short, None)
                unread = self.unread.pop(short, 0)
                if unread:
                    self.unread[key] = self.unread.get(key, 0) + unread
                self.history.rename_chat(short, key)
            if key in self.messages and c["adv_name"]:
                self.dm_names[key] = c["adv_name"]

    async def _follow_contacts(self):
        """Keeps the contacts up to date while adverts come in."""
        while True:
            await self._contacts_changed.wait()
            self._contacts_changed.clear()
            try:
                ok = await self._refresh_contacts(only_changes=True)
            except Exception as e:
                logging.warning("Updating contacts failed: %s", e)
                ok = False
            if not ok:
                self._contacts_changed.set()   # try again after the pause
            await asyncio.sleep(CONTACTS_REFRESH_SEC)

    def _forget_contact(self, public_key):
        if self.meshcore:
            self.meshcore.contacts.pop(public_key, None)
        with self.lock:
            self.contacts = [c for c in self.contacts if c.get("public_key") != public_key]
            self.device_status["contacts_count"] = len(self.contacts)

    async def _push_status(self):
        """Refreshes the device status. Doubles as the heartbeat: returns
        False if the node did not answer."""
        mc = self.meshcore
        if not mc:
            return False
        info = mc.self_info or {}
        battery = (self.device_status or {}).get("battery")
        answered = False
        try:
            bat = await asyncio.wait_for(mc.commands.get_bat(), HEARTBEAT_TIMEOUT)
            answered = not is_timeout(bat)
            if bat.type != EventType.ERROR:
                level = (bat.payload or {}).get("level")
                if level is not None:
                    voltage = round(level / 1000, 2)
                    percent = max(0, min(100, round((voltage - 3.3) / (4.2 - 3.3) * 100))) if voltage > 0 else None
                    battery = {"voltage": voltage, "percent": percent}
        except Exception:
            pass
        with self.lock:
            self.device_status = {
                "name": clean_text(info.get("name") or "") or None,
                "battery": battery,
                "radio": {
                    "freq": info.get("radio_freq"), "bw": info.get("radio_bw"),
                    "sf": info.get("radio_sf"), "cr": info.get("radio_cr"),
                },
                "tx_power": info.get("tx_power"),
                "max_tx_power": info.get("max_tx_power"),
                "contacts_count": len(mc.contacts or {}),
            }
        return answered

    async def _read_device_info(self, query):
        info = {"firmware": query.get("ver"), "build": query.get("fw_build"), "model": query.get("model")}
        if (query.get("fw ver") or 0) >= CLI_MIN_FIRMWARE:
            for field in ("status", "ssid", "ip"):
                ok, reply = await self._run_cli(f"get wifi.{field}")
                if not ok or not reply.startswith(">"):
                    break   # firmware without WiFi
                info[f"wifi_{field}"] = reply[1:].strip()
        with self.lock:
            self.device_info = info

    async def _run_cli(self, command):
        """Returns (ok, reply). One at a time, as replies carry no id."""
        async with self._cli_lock:
            result = await self._commands.run_cli_command(command)
        if result.type != EventType.ERROR:
            text = (result.payload or {}).get("text", "")
            return True, "".join(ch if ch.isprintable() or ch == "\n" else " " for ch in text).strip()
        if is_timeout(result):
            return False, "no answer from the node"
        return False, "not supported by this firmware (needs 1.18 or later)"

    # ── Actions (called from the UI via submit()) ──────────────
    def _cli_note(self, kind, text):
        with self.lock:
            self.cli_log.extend((kind, line) for line in text.split("\n"))

    async def action_cli(self, command):
        command = command.strip()
        self._cli_note("cmd", cli_masked(command))
        if command.lower() == "help":
            self._cli_note("reply", CLI_HELP)
            return
        try:
            ok, reply = await self._run_cli(command)
        except Exception as e:
            ok, reply = False, str(e)
        if not ok and command in ("reboot", "poweroff", "shutdown") and reply.startswith("no answer"):
            ok, reply = True, "sent"   # the node is gone before it could answer
        self._cli_note("reply" if ok else "error", reply or "(empty answer)")
        if ok and command.startswith("set "):
            try:   # name, radio and TX power may have changed
                await self._commands.send_appstart()
                await self._push_status()
            except Exception:
                pass

    async def action_send_channel(self, idx, text):
        # Note: channel/group messages are plain flood broadcasts - there is
        # no per-recipient ACK for them (nobody in particular to ACK back),
        # so unlike DMs below there's no delivery confirmation to show here,
        # only a failure. Use action_send_trace() / the 'T' hotkey to see how
        # many repeaters are currently relaying for you.
        sent = self._append_message(idx, "out", "Me", text)
        try:
            result = await self._commands.send_chan_msg(idx, text)
        except Exception as e:
            self._set_delivery(sent, "failed", f"not sent: {e}")
            return
        if result.type == EventType.ERROR:
            self._set_delivery(sent, "failed", f"send failed: {error_text(result)}")

    async def action_resend(self, key, msg, contact=None):
        """Sends an own message once more. It moves to the end of the chat
        instead of appearing twice."""
        with self.lock:
            chat = self.messages.get(key, ())
            if not any(m is msg for m in chat):
                return   # already sent again
            self.messages[key] = deque((m for m in chat if m is not msg), maxlen=MESSAGES_PER_CHAT)
            if msg["id"] is not None:
                self.history.delete_message(msg["id"])
        if is_dm(key):
            await self.action_send_dm(contact, msg["text"])
        else:
            await self.action_send_channel(key, msg["text"])

    async def action_send_dm(self, recipient, text):
        target_name = recipient.get("adv_name") or "?"
        public_key = recipient.get("public_key") or ""
        key = dm_key(public_key)
        with self.lock:
            self.dm_names[key] = target_name
        sent = self._append_message(key, "out", "Me", text, {"to": target_name, "status": "pending"})
        try:
            mc = self.meshcore
            commands = self._commands
            # Prefer the library's own entry, its route is kept up to date
            contact = mc.get_contact_by_key_prefix(public_key) or recipient
            result = await commands.send_msg(contact, text)
        except Exception as e:
            self._set_delivery(sent, "failed", f"not sent: {e}")
            return
        if result.type == EventType.ERROR:
            self._set_delivery(sent, "failed", f"send failed: {error_text(result)}")
            return
        # Direct messages DO get an ACK from the recipient (unlike channel
        # messages) - wait for it in the background, same idea as the
        # double-checkmark the phone app shows. Runs as its own task so the
        # UI/engine keep working while we wait (can take a few seconds,
        # especially over flood).
        asyncio.create_task(self._await_dm_ack(mc, sent, contact, result.payload or {}))

    async def _await_dm_ack(self, mc, sent, contact, sent_payload):
        expected_ack = sent_payload.get("expected_ack")
        suggested_timeout = sent_payload.get("suggested_timeout")
        timeout = (suggested_timeout / 1000 * 1.2) if suggested_timeout else 8.0
        ack_event = None
        try:
            if expected_ack:
                ack_event = await mc.wait_for_event(
                    EventType.ACK, attribute_filters={"code": expected_ack.hex()}, timeout=timeout)
        except Exception as e:
            logging.warning("Waiting for the delivery confirmation failed: %s", e)
        if ack_event is None:
            self._set_delivery(sent, "unconfirmed", "no confirmation")
            return

        trip_ms = (ack_event.payload or {}).get("trip_time")
        # out_path_len on the contact reflects the currently known route to
        # them (updated once a route is confirmed working) - 0 = direct
        # neighbor, -1/255 = still flood/unknown. It's the closest
        # equivalent meshcore_py exposes to "how many repeaters relayed
        # this" for a direct message; for an exact per-message hop list use
        # action_send_trace() instead.
        hops = contact.get("out_path_len")
        if hops == 0:
            route = "direct"
        elif hops in (-1, 255, None):
            route = "flood"
        else:
            route = f"{hops} repeater(s)"
        self._set_delivery(sent, "delivered", route + (f", {trip_ms}ms" if trip_ms is not None else ""))

    async def action_send_trace(self):
        """Sends a MeshCore trace packet and reports which/how many
        repeaters relayed it - the closest equivalent to a delivery
        confirmation for channel/broadcast messages, which have no
        per-message ACK. Also useful to sanity-check DM hop counts."""
        if not self.meshcore:
            self._set_last_result(False, "Trace failed: not connected to the node.")
            return
        try:
            tag = random.randint(1, 0xFFFFFFFF)
            result = await self._commands.send_trace(tag=tag)
            if result.type == EventType.ERROR:
                raise RuntimeError(str(result.payload))
            payload = result.payload or {}
            suggested_timeout = payload.get("suggested_timeout")
            timeout = (suggested_timeout / 1000 * 1.5) if suggested_timeout else 12.0
            self._append_message(SYSTEM_KEY, "sys", None, "ℹ Trace sent - waiting for repeaters to answer …")
            trace_event = await self.meshcore.wait_for_event(
                EventType.TRACE_DATA, attribute_filters={"tag": tag}, timeout=timeout)
            if trace_event is None:
                self._append_message(SYSTEM_KEY, "sys", None, "⚠ Trace: no repeater answered (timeout).")
                return
            path = (trace_event.payload or {}).get("path") or []
            repeaters = [p for p in path if "hash" in p]
            if not repeaters:
                self._append_message(SYSTEM_KEY, "sys", None,
                                      "ℹ Trace: 0 repeaters relayed it (none in range, or all direct).")
                return
            detail = ", ".join(f"{p['hash']} (SNR {p['snr']})" for p in repeaters)
            self._append_message(SYSTEM_KEY, "sys", None,
                                  f"✓ Trace: {len(repeaters)} repeater(s) relayed it - {detail}")
        except Exception as e:
            self._append_message(SYSTEM_KEY, "sys", None, f"⚠ Trace failed: {e}")

    async def action_rescan(self):
        if not self.meshcore:
            self._retry_evt.set()
            return
        try:
            await self._setup_channels()
            self._set_last_result(True, f"{len(self.channel_order)} mesh channels found.")
        except Exception as e:
            self._set_last_result(False, f"Channel scan failed: {e}")

    async def _find_free_channel_slot(self):
        """Looks for the first unused channel slot (empty name) on the
        node. Returns None if all scanned slots are taken (ERROR = node
        supports no further slots)."""
        for idx in range(self.channel_slots):
            result = await self._commands.get_channel(idx)
            if result.type == EventType.ERROR:
                return None
            name = (result.payload or {}).get("channel_name", "").strip()
            if not name:
                return idx
        return None

    async def _slot_is_free(self, idx):
        """True/False whether channel slot idx is currently empty on the
        node, or None if idx is out of range for it."""
        result = await self._commands.get_channel(idx)
        if result.type == EventType.ERROR:
            return None
        name = (result.payload or {}).get("channel_name", "").strip()
        return not name

    async def _resolve_slot(self, slot):
        """Shared by action_create_channel() and action_add_public_channel()
        so both behave identically: slot=None auto-picks the first free
        slot; an explicit slot is validated to actually be free first (a
        stale local channel list shouldn't silently overwrite something).
        Returns (idx, None) on success or (None, error_message) on failure.
        """
        if slot is None:
            idx = await self._find_free_channel_slot()
            if idx is None:
                return None, ("No free channel slot left on the node "
                               "(or MESHCORE_MAX_CHANNEL_SCAN too low).")
            return idx, None
        free = await self._slot_is_free(slot)
        if free is None:
            return None, f"Slot {slot} doesn't exist on this node."
        if not free:
            return None, f"Slot {slot} is already in use - delete it first or pick a different slot."
        return slot, None

    @staticmethod
    def _parse_slot_text(slot_text):
        """Returns (slot_int_or_None, error_message_or_None)."""
        if slot_text is None or not slot_text.strip():
            return None, None
        try:
            return int(slot_text.strip()), None
        except ValueError:
            return None, f"Invalid slot \u201e{slot_text}\u201c - must be a number."

    async def action_create_channel(self, name, secret_hex=None, slot_text=None):
        name = name.strip()
        if not name:
            self._set_last_result(False, "Channel name must not be empty.")
            return

        slot, err = self._parse_slot_text(slot_text)
        if err:
            self._set_last_result(False, err)
            return

        secret = None
        if secret_hex:
            cleaned = secret_hex.strip().replace(" ", "").replace("-", "")
            try:
                secret = bytes.fromhex(cleaned)
            except ValueError:
                self._set_last_result(False, "Invalid key - must consist of hex characters (0-9, a-f).")
                return
            if len(secret) != 16:
                self._set_last_result(False,
                                       f"Key must be exactly 32 hex characters (16 bytes) long "
                                       f"(was {len(cleaned)}).")
                return

        try:
            idx, err = await self._resolve_slot(slot)
            if err:
                self._set_last_result(False, err)
                return

            if secret is not None and name.startswith("#"):
                self._append_message(
                    SYSTEM_KEY, "sys", None,
                    "ℹ Note: channel names starting with '#' always use the key "
                    "automatically derived from the name - the custom key you entered "
                    "is ignored by the node. To use a custom key, create the channel "
                    "without a leading '#'.")
            if name.lstrip("#").strip().lower() == "public":
                self._append_message(
                    SYSTEM_KEY, "sys", None,
                    "ℹ Note: this creates a '#hashtag'-style channel keyed from the "
                    "name \u201ePublic\u201c, not MeshCore's actual shared Public channel - "
                    "it won't be able to talk to other people's real #Public. Use the "
                    "'P' hotkey instead for the real one.")

            result = await self._commands.set_channel(idx, name, secret)
            if result.type == EventType.ERROR:
                raise RuntimeError(str(result.payload))
            await self._setup_channels()
            kind = "with custom key" if secret is not None and not name.startswith("#") \
                else "with auto-derived key"
            self._set_last_result(True, f"Channel \u201e{name}\u201c created ({kind}, slot {idx}).")
        except Exception as e:
            self._set_last_result(False, f"Creating channel failed: {e}")

    async def action_add_public_channel(self, name=None, slot_text=None):
        """The 'P' hotkey: creates an unencrypted-by-convention MeshCore
        "public" channel.
        - If the name IS (ignoring case/leading '#') "Public", this is
          MeshCore's single canonical, world-shared default Public channel
          and always uses the fixed well-known key (PUBLIC_CHANNEL_SECRET_HEX)
          - there should only ever be one of these, hence the duplicate
          check below.
        - Any OTHER name is a distinct "topic" public channel instead (what
          MeshCore calls a "hashtag channel", e.g. #test, #hamburg on the
          public mesh) - its key is derived from that name, same as leaving
          the key blank in action_create_channel(). These are also public/
          unencrypted by convention, but each name is its own channel and
          doesn't collide with the canonical one or with each other.
        """
        name = (name or "Public").strip() or "Public"
        is_canonical = name.lstrip("#").strip().lower() == "public"

        slot, err = self._parse_slot_text(slot_text)
        if err:
            self._set_last_result(False, err)
            return

        if is_canonical:
            with self.lock:
                existing = {idx: chan_name for idx, chan_name in self.channels.items()
                            if self.channel_secrets.get(idx, "").lower() == PUBLIC_CHANNEL_SECRET_HEX.lower()}
            if existing:
                idx, chan_name = next(iter(existing.items()))
                self._set_last_result(
                    False, f"The Public channel already exists as \u201e{channel_display_name(chan_name)}\u201c "
                           f"(slot {idx}) - same key, no need to add it twice. Delete it first if you "
                           f"want to rename or move it.")
                return
            secret = bytes.fromhex(PUBLIC_CHANNEL_SECRET_HEX)
        else:
            secret = None  # auto-derived from the name - same as any other public/hashtag channel

        try:
            idx, err = await self._resolve_slot(slot)
            if err:
                self._set_last_result(False, err)
                return
            result = await self._commands.set_channel(idx, name, secret)
            if result.type == EventType.ERROR:
                raise RuntimeError(str(result.payload))
            await self._setup_channels()
            label = "Public channel" if is_canonical else f"Public channel \u201e{name}\u201c"
            self._set_last_result(True, f"{label} added (slot {idx}).")
        except Exception as e:
            self._set_last_result(False, f"Adding channel failed: {e}")

    async def action_delete_channel(self, idx):
        try:
            result = await self._commands.set_channel(idx, "")
            if result.type == EventType.ERROR:
                raise RuntimeError(str(result.payload))
            with self.lock:
                self.messages.pop(idx, None)
                self._forget_unread(idx)
                chat_id = self.chat_ids.pop(idx, None)
            if chat_id:
                self.history.delete_chat(chat_id)
            await self._setup_channels()
            msg = f"Channel (slot {idx}) deleted."
            self._set_last_result(True, msg)
            return True, msg
        except Exception as e:
            msg = str(e)
            self._set_last_result(False, msg)
            return False, msg

    async def action_delete_conversation(self, key):
        """Deletes the messages on this computer, the contact stays."""
        with self.lock:
            self.messages.pop(key, None)
            self.dm_names.pop(key, None)
            self._forget_unread(key)
        self.history.delete_chat(key)
        msg = "Conversation deleted."
        self._set_last_result(True, msg)
        return True, msg

    async def action_refresh_contacts(self):
        try:
            if not await self._refresh_contacts():
                raise RuntimeError("the node did not answer")
            self._set_last_result(True, f"{len(self.contacts)} contacts loaded.")
        except Exception as e:
            self._set_last_result(False, f"Loading contacts failed: {e}")

    async def action_delete_contact(self, contact):
        name = contact.get("adv_name") or "?"
        try:
            result = await self._commands.remove_contact(contact)
            if result.type == EventType.ERROR:
                raise RuntimeError(str(result.payload))
            self._forget_contact(contact.get("public_key"))
            msg = f"Contact \u201e{name}\u201c deleted."
            self._set_last_result(True, msg)
            return True, msg
        except Exception as e:
            msg = str(e)
            self._set_last_result(False, msg)
            return False, msg

    async def action_set_name(self, name):
        name = name.strip()[:32]
        if not name:
            self._set_last_result(False, "Device name must not be empty.")
            return
        try:
            result = await self._commands.set_name(name)
            if result.type == EventType.ERROR:
                raise RuntimeError(str(result.payload))
            self._set_last_result(True, f"Device name changed to \u201e{name}\u201c.")
            await self._commands.send_appstart()
            await self._push_status()
        except Exception as e:
            self._set_last_result(False, str(e))

    async def action_set_tx_power(self, value_str):
        try:
            value = int(value_str)
        except ValueError:
            self._set_last_result(False, "Invalid TX power value.")
            return
        max_tx = (self.device_status or {}).get("max_tx_power")
        if max_tx is not None and not (0 <= value <= max_tx):
            self._set_last_result(False, f"TX power must be between 0 and {max_tx} dBm.")
            return
        try:
            result = await self._commands.set_tx_power(value)
            if result.type == EventType.ERROR:
                raise RuntimeError(str(result.payload))
            self._set_last_result(True, f"TX power set to {value} dBm.")
            await self._commands.send_appstart()
            await self._push_status()
        except Exception as e:
            self._set_last_result(False, str(e))

    async def action_reboot(self):
        try:
            await self._commands.reboot()
            msg = ("Reboot command sent. Connection will be rebuilt automatically "
                   "(can take up to about a minute).")
            self._set_last_result(True, msg)
            return True, msg
        except Exception as e:
            self._set_last_result(False, str(e))
            return False, str(e)

    async def action_send_advert(self, flood):
        try:
            result = await self._commands.send_advert(flood=flood)
            if result.type == EventType.ERROR:
                raise RuntimeError(str(result.payload))
            kind = "Flood advert (network-wide)" if flood else "Advert (zero-hop)"
            self._set_last_result(True, f"{kind} sent.")
        except Exception as e:
            self._set_last_result(False, f"Advert failed: {e}")
