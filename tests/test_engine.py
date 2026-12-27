"""Tests against a simulated node on localhost - no hardware needed.

    .venv/bin/python -m unittest discover -s tests -v
"""
import asyncio
import contextlib
import io
import logging
import os
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import chatview  # noqa: E402
import config  # noqa: E402
import engine  # noqa: E402
import history  # noqa: E402
import logic  # noqa: E402
import textutil  # noqa: E402


class FakeNode:
    """Speaks just enough of the companion protocol; serves one client at a
    time and drops the old one for a new one, like the firmware does."""

    def __init__(self):
        self.connections = 0
        self.mute = set()          # command codes that get no answer
        self.sent = []
        self.version = 14          # protocol version, 14 = firmware 1.18
        self.channels = {0: b"Public", 30: b"far"}
        self.contacts = []         # (name, type, last_advert), None = removed
        self.contact_requests = []   # "changed since" of each request
        self.no_ack = False        # recipients do not confirm direct messages
        self.queue = [b"\x08" + bytes([0, 2, 0]) + bytes(4) + b"Alice: m%d" % i for i in range(3)]
        self.writer = None
        self.loop = asyncio.new_event_loop()
        ready = threading.Event()

        async def serve():
            self.server = await asyncio.start_server(self.client, "127.0.0.1", 0)
            self.port = self.server.sockets[0].getsockname()[1]
            ready.set()

        async def finish():
            # Left pending, open connections would be reported as "Task was destroyed" whenever the garbage
            # collector finds them, possibly in the middle of another test.
            self.server.close()
            tasks = asyncio.all_tasks() - {asyncio.current_task()}
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        def run():
            self.loop.create_task(serve())
            self.loop.run_forever()
            self.loop.run_until_complete(finish())
            self.loop.close()

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()
        ready.wait(5)

    @staticmethod
    def pubkey(i):
        return bytes([0xA0 + i]) * 32

    def answer(self, d):
        c = d[0]
        if c == 1:
            return [bytes([5, 1, 20, 22]) + bytes(32) + bytes(12) + (869618).to_bytes(4, "little")
                    + (62500).to_bytes(4, "little") + bytes([7, 5]) + b"Test"]
        if c == 22:
            return [bytes([13, self.version, 175, 40]) + bytes(4) + b"03-Dec-2026\0" + b"Fake".ljust(40, b"\0")
                    + b"v1.19.0".ljust(20, b"\0") + bytes(2)]
        if c == 66:
            if self.version < 14:
                return [bytes([1, 1])]
            command = d[1:].decode()
            self.sent.append(command)
            if command == "reboot":
                return []
            reply = {"get wifi.status": "> connected", "get wifi.ssid": "> Heim", "get wifi.ip": "> 10.0.0.9",
                     "ver": "v1.19.0"}.get(command, "OK" if command.startswith("set ") else "Unknown command")
            return [bytes([29]) + reply.encode()]
        if c == 20:
            return [bytes([12]) + (3982).to_bytes(2, "little")]
        if c == 31:
            if d[1] >= 40:
                return [bytes([1, 2])]
            name = self.channels.get(d[1], b"")
            return [bytes([18, d[1]]) + name.ljust(32, b"\0") + bytes(16)]
        if c == 32:
            self.channels[d[1]] = d[2:34].rstrip(b"\0")
            return [bytes([0])]
        if c == 4:
            since = int.from_bytes(d[1:5], "little")
            self.contact_requests.append(since)
            listed = [(i, c) for i, c in enumerate(self.contacts) if c and int(c[2]) > since]
            newest = max([int(c[2]) for _, c in listed], default=0)
            frames = [bytes([3]) + self.pubkey(i) + bytes([kind, 0, 255]) + bytes(64)
                      + name.encode().ljust(32, b"\0") + int(seen).to_bytes(4, "little") + bytes(8)
                      + int(seen).to_bytes(4, "little")
                      for i, (name, kind, seen) in listed]
            return [bytes([2]) + len(frames).to_bytes(4, "little")] + frames + [bytes([4]) + newest.to_bytes(4, "little")]
        if c == 15:   # remove contact
            self.contacts[d[1] - 0xA0] = None
            return [bytes([0])]
        if c == 2:
            self.sent.append((d[7:13], d[13:]))
            ack = bytes([0x82]) + b"ACK!" + bytes(4)      # takes a moment over the air
            if not self.no_ack:
                self.loop.call_later(0.2, lambda: self.writer.write(b">" + len(ack).to_bytes(2, "little") + ack))
            return [bytes([6, 1]) + b"ACK!" + (500).to_bytes(4, "little")]
        if c == 10:
            return [self.queue.pop(0) if self.queue else bytes([10])]
        if c == 3:
            self.sent.append(d[7:])
            return [bytes([0])]
        return [bytes([1, 1])]

    async def client(self, reader, writer):
        self.connections += 1
        if self.writer:
            self.writer.close()
        self.writer = writer
        try:
            while True:
                head = await reader.readexactly(3)
                data = await reader.readexactly(int.from_bytes(head[1:], "little"))
                if data[0] in self.mute or "all" in self.mute:
                    continue
                for frame in self.answer(data):
                    writer.write(b">" + len(frame).to_bytes(2, "little") + frame)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass

    def dm(self, i, text, sent=0):
        """A direct message from contact i, as handed out by get_msg."""
        return bytes([7]) + self.pubkey(i)[:6] + bytes([0, 0]) + sent.to_bytes(4, "little") + text.encode()

    def push(self, code, i):
        """Unasked notification about contact i, e.g. 0x80 = advert received."""
        frame = bytes([code]) + self.pubkey(i)
        self.loop.call_soon_threadsafe(self.writer.write, b">" + len(frame).to_bytes(2, "little") + frame)

    def kick(self):
        self.loop.call_soon_threadsafe(self.writer.close)

    def close(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(2)


def wait_until(check, timeout):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.05)
    return False


class EngineTest(unittest.TestCase):
    def setUp(self):
        for key in [k for k in os.environ if k.startswith("MESHCORE_")]:
            del os.environ[key]
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = os.path.join(folder.name, "sub", "history.db")
        os.environ["MESHCORE_HISTORY_FILE"] = self.db
        self.node = FakeNode()
        self.addCleanup(self.node.close)
        self.addCleanup(setattr, engine, "HEARTBEAT_SEC", engine.HEARTBEAT_SEC)
        self.addCleanup(setattr, engine, "HEARTBEAT_TIMEOUT", engine.HEARTBEAT_TIMEOUT)

    def engine(self, port=None, host="127.0.0.1"):
        os.environ.update(MESHCORE_TCP_HOST=host, MESHCORE_TCP_PORT=str(port or self.node.port))
        e = engine.MeshEngine(config.load_config())
        e.start()
        self.addCleanup(e.stop)
        return e

    def connected(self, e, timeout=12):
        self.assertTrue(wait_until(lambda: e.node_connected, timeout), e.status_text)

    def test_start_buffered_messages_and_all_slots(self):
        e = self.engine()
        self.connected(e)
        self.assertEqual(e.channels, {0: "Public", 30: "far"})
        self.assertTrue(wait_until(lambda: len(e.messages[0]) == 3, 2), e.messages)
        e.submit(e.action_send_channel(0, "hallo")).result(5)
        self.assertEqual(self.node.sent[-1], b"hallo")

    def test_detects_silent_node_and_recovers(self):
        engine.HEARTBEAT_SEC, engine.HEARTBEAT_TIMEOUT = 0.5, 0.5
        e = self.engine()
        self.connected(e)
        self.node.mute.add("all")
        self.assertTrue(wait_until(lambda: not e.node_connected, 6))
        e.submit(e.action_send_channel(0, "weg")).result(5)
        self.assertEqual((e.messages[0][-1]["text"], e.messages[0][-1]["meta"]["status"]), ("weg", "failed"))
        self.assertIn("not sent", e.messages[0][-1]["meta"]["note"])
        self.node.mute.clear()
        self.connected(e, 15)

    def test_stops_fighting_with_other_client(self):
        e = self.engine()
        for _ in range(3):
            self.connected(e)
            self.node.kick()
            self.assertTrue(wait_until(lambda: not e.node_connected, 3))
        self.assertTrue(wait_until(lambda: "another network" in e.status_text, 2), e.status_text)
        count = self.node.connections
        time.sleep(4)
        self.assertEqual(self.node.connections, count)
        e.submit(e.action_rescan())          # 'r' = retry now
        self.connected(e)

    def test_channel_timeout_keeps_known_channels(self):
        e = self.engine()
        self.connected(e)
        self.node.mute.add(31)
        e.submit(e.action_rescan()).result(20)
        self.assertFalse(e.last_result["ok"])
        self.assertEqual(e.channels, {0: "Public", 30: "far"})

    def test_clean_stop_in_every_state(self):
        errors = []
        handler = logging.Handler()
        handler.emit = lambda rec: errors.append(rec.getMessage())
        logging.getLogger("asyncio").addHandler(handler)
        self.addCleanup(logging.getLogger("asyncio").removeHandler, handler)
        muted = FakeNode()
        muted.mute.add("all")
        self.addCleanup(muted.close)
        for port, delay in ((self.node.port, 0.01), (self.node.port, 1.5), (muted.port, 0.5), (1, 0.5)):
            e = self.engine(port)
            time.sleep(delay)
            begin = time.monotonic()
            e.stop()
            self.assertFalse(e._thread.is_alive())
            self.assertLess(time.monotonic() - begin, 5)
        import gc
        gc.collect()
        self.assertEqual(errors, [])


    def test_device_info_and_cli(self):
        e = self.engine()
        self.connected(e)
        self.assertEqual(e.device_info, {"firmware": "v1.19.0", "build": "03-Dec-2026", "model": "Fake",
                                         "wifi_status": "connected", "wifi_ssid": "Heim", "wifi_ip": "10.0.0.9"})
        for command in ("ver", "set wifi.pwd sehr geheim", "reboot", "help"):
            e.submit(e.action_cli(command)).result(20)
        self.assertEqual(list(e.cli_log)[:6], [
            ("cmd", "ver"), ("reply", "v1.19.0"), ("cmd", "set wifi.pwd ****"), ("reply", "OK"),
            ("cmd", "reboot"), ("reply", "sent")])
        self.assertIn("set wifi.pwd sehr geheim", self.node.sent)
        self.assertNotIn("help", self.node.sent)
        e.stop()
        with open(self.db, "rb") as f:
            self.assertFalse(b"wifi" in f.read())

    def test_old_firmware_without_cli(self):
        self.node.version = 13
        e = self.engine()
        self.connected(e)
        self.assertNotIn("wifi_status", e.device_info)
        e.submit(e.action_cli("ver")).result(5)
        self.assertEqual(e.cli_log[-1][0], "error")
        self.assertIn("1.18", e.cli_log[-1][1])

    def test_history_survives_restart(self):
        self.node.contacts = [("Bob", 1, time.time())]
        sent_at = int(time.time()) - 7200
        self.node.queue = [b"\x08" + bytes([0, 2, 0]) + sent_at.to_bytes(4, "little") + b"Alice: hi Test",
                           b"\x08" + bytes([0, 2, 0]) + (5).to_bytes(4, "little") + b"Eve: bad clock"]
        e = self.engine()
        self.connected(e)
        self.assertTrue(wait_until(lambda: e.unread.get(0) == 2, 2))
        self.assertEqual(e.messages[0][0]["ts"], sent_at)
        self.assertAlmostEqual(e.messages[0][1]["ts"], time.time(), delta=5)
        self.assertEqual((e.unread_mentions, e.mention_count), ({0}, 1))
        e.submit(e.action_send_dm(e.contacts[0], "geheim")).result(5)
        self.assertEqual(self.node.sent[-1], (self.node.pubkey(0)[:6], b"geheim"))
        bob = logic.dm_key(self.node.pubkey(0).hex())
        self.assertTrue(wait_until(lambda: e.messages[bob][-1]["meta"]["status"] == "delivered", 3), e.messages[bob])
        e.stop()
        self.assertEqual(stat.S_IMODE(os.stat(self.db).st_mode), 0o600)

        e = self.engine()
        self.assertEqual(e.messages[bob][0]["text"], "geheim")   # available before connecting
        self.assertEqual(e.messages[bob][0]["meta"], {"to": "Bob", "status": "delivered", "note": "flood, 0ms"})
        self.assertEqual(e.snapshot()["dm_names"], {bob: "Bob"})
        self.connected(e)
        self.assertEqual([m["text"] for m in e.messages[0]], ["Alice: hi Test", "Eve: bad clock"])
        self.assertEqual((e.unread, e.unread_mentions, e.mention_count), ({0: 2}, {0}, 0))
        e.mark_read(0)
        e.stop()

        e = self.engine()
        self.connected(e)
        self.assertEqual(e.unread, {})
        self.assertTrue(e.submit(e.action_delete_channel(0)).result(5)[0])
        e.stop()
        with open(self.db, "rb") as f:
            data = f.read()
        self.assertFalse(b"bad clock" in data, "deleted messages are still in the file")
        self.assertIn(b"geheim", data)

    def test_contacts_follow_adverts(self):
        self.addCleanup(setattr, engine, "CONTACTS_REFRESH_SEC", engine.CONTACTS_REFRESH_SEC)
        engine.CONTACTS_REFRESH_SEC = 0.5
        now = int(time.time())
        seen = lambda: {c["adv_name"]: c["last_advert"] for c in e.contacts}
        self.node.contacts = [("Bob", 1, now - 5000), ("Eve", 1, now - 4000), ("Old", 1, now - 9000)]
        e = self.engine()
        self.connected(e)
        self.node.contacts[0] = ("Bob", 1, now - 10)
        self.node.contacts.append(("New", 1, now - 10))
        for _ in range(20):
            self.node.push(0x80, 0)
        self.assertTrue(wait_until(lambda: seen() == {"Bob": now - 10, "Eve": now - 4000, "Old": now - 9000,
                                                      "New": now - 10}, 3), seen())
        time.sleep(1.2)
        self.assertLessEqual(len(self.node.contact_requests), 3)   # a burst is no flood of requests
        self.assertEqual(self.node.contact_requests[:2], [0, now - 4001])   # then only changes

        # Removed contacts must not come back with the next update
        bob = next(c for c in e.contacts if c["adv_name"] == "Bob")
        self.assertTrue(e.submit(e.action_delete_contact(bob)).result(5)[0])
        self.node.contacts[2] = None
        self.node.push(0x8F, 2)        # dropped by the node itself
        self.node.contacts[1] = ("Eve", 1, now)
        self.node.push(0x80, 1)
        self.assertTrue(wait_until(lambda: seen() == {"Eve": now, "New": now - 10}, 3), seen())
        self.node.contacts[3] = None   # removed by another app, without any notification
        e.submit(e.action_refresh_contacts()).result(5)
        self.assertEqual(seen(), {"Eve": now})
        self.assertEqual(e.device_status["contacts_count"], 1)

    def test_one_conversation_per_contact(self):
        now = int(time.time())
        self.node.contacts = [("Anna", 1, now), ("Bob", 1, now)]
        self.node.queue = [self.node.dm(0, "from Anna"), self.node.dm(1, "from Bob"), self.node.dm(2, "from ?")]
        anna, bob, carl = (logic.dm_key(self.node.pubkey(i).hex()) for i in range(3))
        texts = lambda: {k: [m["text"] for m in v if m["kind"] != "sys"]
                         for k, v in e.snapshot()["messages"].items() if logic.is_dm(k)}
        e = self.engine()
        self.connected(e)
        self.assertTrue(wait_until(lambda: len(texts()) == 3, 2), texts())
        unknown = carl[:3 + 12]
        self.assertEqual(texts(), {anna: ["from Anna"], bob: ["from Bob"], unknown: ["from ?"]})
        self.assertEqual(e.unread, {anna: 1, bob: 1, unknown: 1})
        e.submit(e.action_send_dm(e.contacts[1], "to Bob")).result(5)
        self.assertEqual(texts()[bob], ["from Bob", "to Bob"])

        # The unknown sender becomes known, Bob gets renamed
        self.node.contacts = [("Anna", 1, now), ("Bobby", 1, now + 1), ("Carl", 1, now + 1)]
        self.node.push(0x80, 2)
        self.assertTrue(wait_until(lambda: carl in texts(), 7), texts())
        self.assertEqual((texts()[carl], unknown in texts(), e.unread[carl]), (["from ?"], False, 1))
        self.assertEqual(e.snapshot()["dm_names"], {anna: "Anna", bob: "Bobby", carl: "Carl"})

        self.assertTrue(e.submit(e.action_delete_conversation(anna)).result(5)[0])
        e.stop()
        e = self.engine(port=1)      # not connected: everything comes from the file
        self.assertEqual(texts(), {bob: ["from Bob", "to Bob"], carl: ["from ?"]})
        self.assertEqual(e.unread, {bob: 1, carl: 1})

    def test_delivery_status(self):
        self.node.contacts = [("Bob", 1, time.time())]
        bob = logic.dm_key(self.node.pubkey(0).hex())
        e = self.engine()
        self.connected(e)
        status = lambda key: [m["meta"].get("status") for m in e.messages[key] if m["kind"] == "out"]
        contact = e.contacts[0]
        self.node.no_ack = True
        e.submit(e.action_send_dm(contact, "one")).result(5)
        self.assertEqual(status(bob), ["pending"])
        self.assertTrue(wait_until(lambda: status(bob) == ["unconfirmed"], 3), status(bob))
        e.submit(e.action_send_channel(0, "fine")).result(5)
        e.submit(e.action_send_dm(contact, "two")).result(5)
        e.stop()                          # closed before a confirmation came
        self.assertIsNone(e.meshcore)
        asyncio.run(e.action_send_channel(0, "lost"))
        asyncio.run(e.action_send_dm(contact, "three"))
        self.assertEqual(status(0), [None, "failed"])
        self.assertIn("not connected", e.messages[0][-1]["meta"]["note"])
        self.assertEqual(status(bob), ["unconfirmed", "pending", "failed"])

        e = self.engine(port=1)
        self.assertEqual(status(bob), ["unconfirmed", "unconfirmed"])
        e.stop()

        # Sending again moves the message to the end, also in the file
        self.node.no_ack = False
        e = self.engine()
        self.connected(e)
        old = e.messages[bob][0]
        for _ in range(2):   # the second time it is already gone
            e.submit(e.action_resend(bob, old, e.contacts[0])).result(5)
        self.assertTrue(wait_until(lambda: status(bob) == ["unconfirmed", "delivered"], 3), status(bob))
        self.assertEqual([m["text"] for m in e.messages[bob]], ["two", "one"])
        e.stop()
        self.assertEqual([m["text"] for m in self.engine(port=1).messages[bob]], ["two", "one"])

    def test_search_and_paging(self):
        e = engine.MeshEngine(config.load_config())    # not started
        self.addCleanup(e.history.close)
        e.channels, e.chat_ids = {0: "Public"}, {0: "ch:x"}
        with mock.patch.object(e.history, "prune"):
            for i in range(700):
                e._append_message(0, "in", None, f"Eve: m{i}")
        e._append_message("dm:a", "out", "Me", "GRÜSSE an 100%")
        e._append_message("dm:a", "sys", None, "grüsse")
        e.history.add("ch:deleted", {**e.messages[0][0], "text": "grüsse"}, False)
        self.assertEqual([(k, m["text"]) for k, m in e.search("grüsse")], [("dm:a", "GRÜSSE an 100%")])
        self.assertEqual(e.search("%x"), [])
        self.assertEqual([m["text"] for _, m in e.search("m69", 3)], ["Eve: m699", "Eve: m698", "Eve: m697"])
        live = list(e.messages[0])
        self.assertEqual([m["text"] for m in e.history_page(0, before=live[0]["id"], limit=2)], ["Eve: m398", "Eve: m399"])
        self.assertEqual([m["text"] for m in e.history_page(0, after=live[0]["id"], limit=2)], ["Eve: m401", "Eve: m402"])

        # Scroll all the way up and down again: every message, none twice
        def seen(pane, delta):
            result = []
            for _ in range(400):
                lines = [x[0].split("Eve: ")[1] for x in pane.layout(list(e.messages[0]), 80, 10)]
                result += [x for x in lines if x not in result]
                pane.scroll(delta)
            return lines, result
        pane = chatview.ChatPane(e)
        pane.open(0)
        lines, result = seen(pane, -5)
        self.assertEqual((lines[0], len(result)), ("m0", 700))
        lines, result = seen(pane, 5)
        self.assertEqual((lines[-1], result), ("m699", [f"m{i}" for i in range(700)]))
        self.assertTrue(pane.at_end and pane.archive is None)

        # Jump to a search result far back, and to one that is still in memory
        for text in ("m100", "m650", "m0", "m699"):
            hit = next(m for _, m in e.search(text) if m["text"] == "Eve: " + text)
            pane.jump(0, hit)
            lines = pane.layout(list(e.messages[0]), 80, 10)
            self.assertEqual([x[0].split("Eve: ")[1] for x in lines if x[1] == "found"], [text])
            self.assertEqual(len(lines), 10)

        # Messages that are not saved are found as well
        os.environ["MESHCORE_HISTORY_DAYS"] = "0"
        e = engine.MeshEngine(config.load_config())
        e._append_message("dm:a", "in", "Anna", "Hallo")
        self.assertEqual([k for k, _ in e.search("hallo")], ["dm:a"])

    def test_bell(self):
        for setting, expected in (("1", 2), ("0", 1)):
            os.environ["MESHCORE_DM_BELL"] = setting
            e = engine.MeshEngine(config.load_config())    # not started
            self.addCleanup(e.history.close)
            e._append_message("dm:a", "in", "Anna", "hi")
            e._append_message("dm:a", "out", "Me", "hi")
            e._append_message(0, "in", None, "Eve: hi")
            e._append_message(0, "in", None, "Eve: hi Me", {"mention": True})
            self.assertEqual(e.alert_count, expected)

    def test_mention_ignores_sender_name(self):
        os.environ["MESHCORE_MENTION_NAMES"] = "Joe"
        e = engine.MeshEngine(config.load_config())    # not started
        self.addCleanup(e.history.close)
        for text in ("Joe Base: good morning", "Joe: hi", "Joe Base: ", "Eve: Joel is here"):
            self.assertFalse(e._is_mention(text), text)
        for text in ("Eve: hi joe", "Joe Base: @Joe test", "Eve: note: Joe!", "no sender, Joe"):
            self.assertTrue(e._is_mention(text), text)

    def test_control_characters_from_the_mesh(self):
        self.node.contacts = [("Bo\x1b[31mb\n", 1, time.time())]
        self.node.channels[0] = b"Pub\nlic"
        self.node.queue = [b"\x08" + bytes([0, 2, 0]) + bytes(4) + b"Alice: a\0b\nc"]
        raw = {"ts": time.time(), "kind": "in", "sender": "E\0ve", "text": "old\0one", "meta": {}}
        old = history.History(self.db, 90)     # saved before messages were cleaned
        old.add("DM", raw, True)
        old.add(history.channel_id("Pub\nlic", "00" * 16), {**raw, "sender": None}, True)
        old.close()
        e = self.engine()
        self.assertEqual([(m["sender"], m["text"]) for m in e.messages["dm:unknown"]], [("E ve", "old one")])
        self.connected(e)
        self.assertTrue(wait_until(lambda: len(e.messages[0]) == 2, 2), e.messages)
        self.assertEqual([m["text"] for m in e.messages[0]], ["old one", "Alice: a b c"])
        self.assertEqual(e.channels[0], "Pub lic")
        self.assertEqual(e.contacts[0]["adv_name"], "Bo [31mb")

    def test_history_without_dms_and_off(self):
        self.node.contacts = [("Bob", 1, time.time())]
        os.environ["MESHCORE_HISTORY_DMS"] = "0"
        e = self.engine()
        self.connected(e)
        e.submit(e.action_send_dm(e.contacts[0], "geheim")).result(5)
        e.submit(e.action_send_channel(0, "offen")).result(5)
        e.stop()
        with open(self.db, "rb") as f:
            data = f.read()
        self.assertNotIn(b"geheim", data)
        self.assertIn(b"offen", data)
        os.remove(self.db)
        os.environ["MESHCORE_HISTORY_DAYS"] = "0"
        self.connected(self.engine())
        self.assertFalse(os.path.exists(self.db))

    def test_broken_history_does_not_stop_the_chat(self):
        os.makedirs(os.path.dirname(self.db))
        with open(self.db, "w") as f:
            f.write("this is not a database" * 100)
        e = self.engine()
        self.connected(e)
        self.assertIn("history is off", e.messages["SYSTEM"][0]["text"])
        self.assertTrue(wait_until(lambda: len(e.messages[0]) == 3, 2))


class HelperTest(unittest.TestCase):
    def test_history_prune_and_slot_reuse(self):
        with tempfile.TemporaryDirectory() as folder:
            h = history.History(os.path.join(folder, "h.db"), 90)
            msg = {"ts": 1.0, "kind": "in", "sender": None, "text": "x", "meta": {}}
            h.add("a", msg, True)
            h.add("b", msg, False)
            h._db.execute("UPDATE messages SET saved_at = ? WHERE chat = 'a'", (time.time() - 91 * 86400,))
            h.prune()
            self.assertEqual((h.load("a", 9)[0], h.load("b", 9)), ([], ([{**msg, "id": 2}], 0, False)))
            h.close()
        self.assertNotEqual(history.channel_id("a", "00"), history.channel_id("a", "01"))

    def test_wrong_settings_give_a_clear_message(self):
        def load(**settings):
            with mock.patch.dict(os.environ, {f"MESHCORE_{k}": v for k, v in settings.items()}, clear=True):
                return config.load_config()
        for name, value in (("RESCAN_MINUTES", "ten"), ("RESCAN_MINUTES", "0"), ("TCP_PORT", "70000"),
                            ("STATUS_INTERVAL_SEC", "0"), ("HISTORY_DAYS", "-1"), ("CONTACTS_LIMIT", "2.5"),
                            ("REGION_FREQ", "869,618"), ("REGION_BW", "nan"), ("REGION_SF", "x")):
            err = io.StringIO()
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as stopped:
                load(**{name: value})
            self.assertEqual(stopped.exception.code, 1)
            self.assertIn(f"Error: MESHCORE_{name} must be", err.getvalue())
            self.assertIn(value, err.getvalue())
        cfg = load(RESCAN_MINUTES=" ", BAUDRATE="", HISTORY_DAYS="0", REGION_FREQ=" 869.618 ")
        self.assertEqual((cfg["rescan_minutes"], cfg["baudrate"], cfg["history_days"], cfg["tcp_port"]),
                         (10, 115200, 0, 5000))
        self.assertEqual((cfg["region"]["freq"], cfg["region"]["sf"]), (869.618, None))

    def test_clean_text(self):
        self.assertEqual(textutil.clean_text("a\r\nb\tc\0d\x1b[2J\u2028e\n"), "a b c d [2J e")
        self.assertEqual(textutil.clean_text("abc\u202edef"), "abcdef")
        for text in ("Grüße 👍🏽 ❤️", "👨\u200d👩\u200d👧", "日本語", "🏴\U000e0067\U000e0062\U000e007f"):
            self.assertEqual(textutil.clean_text(text), text)

    def test_history_splits_old_common_dm_chat(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "h.db")
            backup = path + ".before-dm-split"
            bob, carl = "b0" * 32, "c0" * 6
            def msg(kind, sender, text, **meta):
                return {"ts": 1.0, "kind": kind, "sender": sender, "text": text, "meta": meta}
            h = history.History(path, 90)
            h.add("ch:1", msg("in", None, "channel"), False)
            h.close()
            self.assertFalse(os.path.exists(backup))     # nothing to convert, no copy
            h = history.History(path, 90)
            h.add("DM", msg("in", "Bob", "one", peer=bob), True)
            h.add("DM", msg("out", "Me", "two", peer=bob), False)
            h.add("DM", msg("in", carl, "three"), False)
            h.close()
            for _ in range(2):   # the second start must not change anything
                h = history.History(path, 90)
                h.prune()
                self.assertEqual(sorted(h.dm_chats()), ["dm:" + bob, "dm:" + carl])
                messages, unread, _ = h.load("dm:" + bob, 9)
                self.assertEqual(([m["text"] for m in messages], unread), (["one", "two"], 1))
                self.assertEqual(len(h.load("ch:1", 9)[0]), 1)
                h.close()
            self.assertEqual(stat.S_IMODE(os.stat(backup).st_mode), 0o600)
            with contextlib.closing(sqlite3.connect(backup)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM messages WHERE chat = 'DM'").fetchone(), (3,))
            os.utime(backup, (1, 1))
            h = history.History(path, 90)
            h.prune()
            h.close()
            self.assertFalse(os.path.exists(backup))

    def test_chat_rows(self):
        messages = {1: [{"ts": 9}], "dm:a": [{"ts": 1}], "dm:b": [{"ts": 2}], "dm:empty": []}
        everything = [0, 1, "dm:b", "dm:a", "SYSTEM"]
        self.assertEqual(logic.chat_rows([0, 1], messages, None, 0), (everything, 0))
        self.assertEqual(logic.chat_rows([0, 1], messages, "dm:a", 0), (everything, 3))
        self.assertEqual(logic.chat_rows([0, 1], messages, 7, 99), (everything, 4))          # channel is gone
        self.assertEqual(logic.chat_rows([0], messages, "dm:new", 0)[0][1], "dm:new")        # nothing written yet
        full = {"dm:abcdef": [{"ts": 1}]}
        self.assertEqual(logic.chat_rows([0], full, "dm:abc", 0), ([0, "dm:abcdef", "SYSTEM"], 1))

    def test_calm_scrolling(self):
        def msg(i, kind="in"):
            return {"ts": time.time(), "kind": kind, "sender": None, "text": f"m{i}", "meta": {}, "id": None}
        pane = chatview.ChatPane(mock.Mock(history_page=lambda *a, **k: []))
        messages = [msg(i) for i in range(30)]
        show = lambda: [x[0].split()[-1] for x in pane.layout(messages, 40, 5)]
        kinds = lambda: [x[1] for x in pane.layout(messages, 40, 5)]
        pane.open(0)
        self.assertTrue(pane.see(messages, 2))
        self.assertEqual(pane.layout(messages, 40, 5)[2][:2], ("── new ──", "new"))    # before the 2 new ones
        messages.append(msg(30))
        self.assertTrue(pane.see(messages, 1))        # the end is in view: no new line for each message
        self.assertEqual((show()[-1], kinds().count("new")), ("m30", 1))

        pane.scroll(-5)
        before = show()
        messages.append(msg(31))
        self.assertFalse(pane.see(messages, 1))       # stays unread, view does not move
        self.assertEqual(show(), before)
        del messages[:3]                              # the oldest ones are dropped
        self.assertEqual(show(), before)
        pane.scroll(-500)
        self.assertEqual(show()[0], "m3")
        del messages[:3]                              # the top one itself is gone
        self.assertEqual(show()[0], "m6")
        for _ in range(9):
            pane.scroll(5)
        self.assertEqual((show()[-1], pane.at_end), ("m31", True))
        self.assertEqual(kinds(), ["in", "in", "in", "new", "in"])
        self.assertTrue(pane.see(messages, 1))
        pane.open(1)
        self.assertIsNone(pane.divider)
        messages.clear()
        pane.scroll(-5)
        self.assertEqual(show(), [])
        pane.scroll(-5)

    def test_edit_line(self):
        import curses
        self.assertEqual(textutil.edit_line("hllo", 1, "a"), ("hallo", 2))
        self.assertEqual(textutil.edit_line("hallo", 2, "\x7f"), ("hllo", 1))
        self.assertEqual(textutil.edit_line("hallo", 0, "\x7f"), ("hallo", 0))
        self.assertEqual(textutil.edit_line("hallo", 0, curses.KEY_DC), ("allo", 0))
        self.assertEqual(textutil.edit_line("a👍🏽", 3, curses.KEY_LEFT)[0], "a👍🏽")
        self.assertEqual(textutil.edit_line("ein zwei", 8, "\x17"), ("ein ", 4))
        self.assertIsNone(textutil.edit_line("x", 0, curses.KEY_RESIZE))
        self.assertEqual(textutil.visible_input("0123456789", 10, 5), ("6789", 4))
        self.assertEqual(textutil.visible_input("0123456789", 0, 5), ("01234", 0))

    def test_cli_warning(self):
        for command in ("reboot", " PowerOff ", "shutdown", "set  wifi.enabled 0", "set radio 1,2,3,4", "set freq 868"):
            self.assertTrue(logic.cli_warning(command), command)
        for command in ("ver", "get wifi.pwd", "set name reboot", "set radio.rxgain on"):
            self.assertIsNone(logic.cli_warning(command), command)

    def test_dm_candidates(self):
        def c(name, kind, seen):
            return {"adv_name": name, "type": kind, "last_advert": seen, "public_key": name}
        contacts = [c("Anna", 1, 5), c("Hanna", 1, 9), c("Relay", 2, 10), c("Bob", 1, 1)]
        names = lambda q, dms={}: [x["adv_name"] for x in logic.dm_candidates(contacts, dms, q)]
        self.assertEqual(names(""), ["Hanna", "Anna", "Bob"])
        self.assertEqual(names("an"), ["Anna", "Hanna"])
        self.assertEqual(names("", {"dm:Bob": [{"ts": 1}]}), ["Bob", "Hanna", "Anna"])

    def test_follow_selection(self):
        a, b, c = ({"public_key": k} for k in "abc")
        self.assertEqual(logic.follow_selection([b, a, c], "a", 0), 1)
        self.assertEqual(logic.follow_selection([b, c], "a", 5), 1)    # gone: nearest row
        self.assertEqual(logic.follow_selection([a, b], None, 1), 1)
        self.assertEqual(logic.follow_selection([], "a", 3), 0)

    def test_route_label(self):
        self.assertEqual([logic.route_label(h) for h in (-1, 255, None, 0, 2)],
                         ["route unknown"] * 3 + ["direct", "2 hop(s)"])

    def test_text_limit_counts_sender_name_in_bytes(self):
        self.assertEqual(logic.max_text_bytes("channel", "Jö"), 160 - 5)
        self.assertEqual(logic.max_text_bytes("dm_text", "Jö"), 160)

    def test_contacts_filter(self):
        cfg = {"contacts_active_hours": 1, "contacts_limit": 2}
        contacts = [{"last_advert": t} for t in (1000, 9000, 9500, 9900)]
        view = logic.contacts_for_view(contacts, cfg, False, now=10000)
        self.assertEqual([c["last_advert"] for c in view], [9900, 9500])
        self.assertEqual(len(logic.contacts_for_view(contacts, cfg, True, now=10000)), 4)


if __name__ == "__main__":
    unittest.main()
