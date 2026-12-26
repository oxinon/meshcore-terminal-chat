"""The messages of the selected chat: layout, scrolling, paging through the
history. Knows nothing about curses."""
import functools
import time

from logic import is_dm
from textutil import wrap_by_width

PAGE = 200            # messages fetched from the history at once
MAX_LOADED = 1000     # kept while paging, the other end is dropped

DELIVERY_MARKS = {"pending": "…", "delivered": "✓", "unconfirmed": "⚠", "failed": "⚠"}


def format_message_line(m, key):
    ts_str = time.strftime("%H:%M", time.localtime(m["ts"]))
    kind = m["kind"]
    meta = m.get("meta") or {}
    is_mention = kind == "in" and bool(meta.get("mention"))
    if kind == "out":
        head = f"{ts_str} » {m.get('sender') or 'Me'}: "
    elif kind == "sys":
        head = f"{ts_str} ℹ "
    else:
        icon = "🔔" if is_mention else ("🔒" if is_dm(key) else "📡")
        sender = m.get("sender")
        head = f"{ts_str} {icon} " + (f"{sender}: " if sender else "")

    sig = ""
    have_snr = meta.get("snr") is not None
    have_rssi = meta.get("rssi") is not None
    have_hops = meta.get("path_len") is not None
    if have_snr or have_rssi or have_hops:
        parts = []
        if have_snr:
            parts.append(f"SNR{meta['snr']}")
        if have_rssi:
            parts.append(f"RSSI{meta['rssi']}")
        if have_hops:
            hops = meta["path_len"]
            parts.append("direct" if hops in (-1, 255) else f"{hops}h")
        sig = "  📶" + "/".join(parts)

    status = meta.get("status")
    if status in DELIVERY_MARKS:
        sig += f"  {DELIVERY_MARKS[status]} {meta.get('note') or ''}".rstrip()
        if status in ("unconfirmed", "failed"):
            kind = status
    return head + m["text"] + sig, ("mention" if is_mention else kind)


@functools.lru_cache(maxsize=4000)   # the chat is laid out for every screen refresh
def _wrapped(text, width):
    return tuple(wrap_by_width(text, width) or [text])


def message_ref(m):
    """Identifies a message, no matter whether it came from the engine or
    was read from the history."""
    return ("saved", m["id"]) if m.get("id") is not None else ("unsaved", id(m))


def wrap_messages(messages, key, width, divider=None, found=None):
    """Lines as (text, kind, reference of the message)."""
    lines = []
    width = max(10, width)
    last_day = time.strftime("%Y-%m-%d")   # no separator if everything is from today
    for m in messages:
        ref = message_ref(m)
        day = time.strftime("%Y-%m-%d", time.localtime(m["ts"]))
        if day != last_day:
            lines.append((f"── {day} ──", "date", ref))
            last_day = day
        if ref == divider:
            lines.append(("── new ──", "new", ref))
        text, kind = format_message_line(m, key)
        lines += [(line, "found" if ref == found else kind, ref) for line in _wrapped(text, width)]
    return lines


class ChatPane:
    """Shows the end of the chat, or stays at the message that was scrolled
    to, no matter what arrives below. Older messages than the engine keeps in
    memory are read from the history; `archive` then replaces the live list
    until the end is reached again."""

    def __init__(self, engine):
        self.engine = engine
        self.width, self.height = 80, 10
        self.lines = []
        self.start = 0
        self.live = []
        self._reset(None)

    def _reset(self, key):
        self.key = key
        self.divider = None     # first message that was new when the chat was opened
        self.fresh = True       # not looked at since it was opened
        self.to_end()

    def open(self, key):
        if key != self.key:
            self._reset(key)

    def leave(self):
        """Another view covers the chat."""
        self.fresh = True

    def to_end(self):
        self.anchor = None      # (message, line within it) at the top, None = follow the end
        self.archive = None
        self.found = None       # search result to highlight

    @property
    def at_end(self):
        return self.anchor is None

    def see(self, messages, unread):
        """Call when the chat is visible with unread messages. Returns whether
        they count as read now: only if the end is in view."""
        if self.fresh or not self.at_end:
            new = [m for m in messages if m["kind"] == "in"][-unread:]
            self.divider = message_ref(new[0]) if new else None
        if self.at_end:
            self.fresh = False
        return self.at_end

    def layout(self, messages, width, height):
        """Returns the visible lines."""
        self.live, self.width, self.height = messages, width, height
        self._wrap()
        self._settle(self._anchor_line())
        return self.lines[self.start:self.start + self.height]

    def _wrap(self):
        shown = self.live if self.archive is None else self.archive
        self.lines = wrap_messages(shown, self.key, self.width, self.divider, self.found)

    def _anchor_line(self):
        if self.anchor is None:
            return len(self.lines)
        ref, offset = self.anchor
        first = next((i for i, line in enumerate(self.lines) if line[2] == ref), None)
        return 0 if first is None else first + offset   # gone: it was the oldest one

    def _settle(self, line):
        """Makes `line` the top one, or follows the end if it is that far down."""
        bottom = max(0, len(self.lines) - self.height)
        self.start = max(0, min(line, bottom))
        if self.start >= bottom and self.archive is None:
            self.anchor = None
        else:
            ref = self.lines[self.start][2]
            first = next(i for i, x in enumerate(self.lines) if x[2] == ref)
            self.anchor = (ref, self.start - first)

    def scroll(self, delta):
        """Negative = towards older messages."""
        if not self.lines:
            return
        ref = self.lines[self.start][2]
        first = next(i for i, x in enumerate(self.lines) if x[2] == ref)
        self.anchor = (ref, self.start - first)
        if delta < 0 and self.start + delta < 0:
            self._load_older()
        elif delta > 0 and self.archive is not None and self.start + delta + self.height >= len(self.lines):
            self._load_newer()
        self._wrap()
        self._settle(self._anchor_line() + delta)

    def _load_older(self):
        shown = self.live if self.archive is None else self.archive
        first_id = next((m["id"] for m in shown if m["id"] is not None), None)
        older = self.engine.history_page(self.key, before=first_id, limit=PAGE) if first_id is not None else []
        if older:
            self.archive = (older + list(shown))[:MAX_LOADED]

    def _load_newer(self):
        last_id = next((m["id"] for m in reversed(self.archive) if m["id"] is not None), None)
        newer = self.engine.history_page(self.key, after=last_id, limit=PAGE)
        # As soon as it overlaps with the live list, that one takes over
        live = {message_ref(m) for m in self.live}
        if not newer or message_ref(newer[0]) in live:
            if self.anchor[0] in live or not newer:
                self.archive = None
                return
        self.archive = (self.archive + newer)[-MAX_LOADED:]

    def jump(self, key, msg):
        """Opens a chat at a certain message."""
        self._reset(key)
        self.fresh = False
        self.found = message_ref(msg)
        self.live = self.engine.snapshot()["messages"].get(key, [])
        if msg["id"] is not None and all(message_ref(m) != self.found for m in self.live):
            self.archive = (self.engine.history_page(key, before=msg["id"] + 1, limit=PAGE)
                            + self.engine.history_page(key, after=msg["id"], limit=PAGE))
        self._wrap()
        line = next((i for i, x in enumerate(self.lines) if x[2] == self.found), 0)
        self._settle(line - self.height // 3)
