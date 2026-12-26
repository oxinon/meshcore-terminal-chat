"""Text handling for the terminal: column widths, wrapping, input line."""
import curses
import unicodedata


# Invisible format characters that belong to normal text: zero-width
# (non-)joiner and the tag characters of flag emoji.
_KEPT_FORMAT_CHARS = {0x200C, 0x200D, *range(0xE0020, 0xE0080)}


def clean_text(text):
    """Text from the mesh as a single line that is safe to display. Line
    breaks and other control characters would destroy the layout, a NUL even
    makes curses raise an error, and escape sequences could control the
    terminal. Emoji sequences stay intact."""
    out = []
    for ch in text.replace("\r\n", "\n"):
        category = unicodedata.category(ch)
        if category in ("Cc", "Zl", "Zp"):
            out.append(" ")
        elif category == "Cs" or (category == "Cf" and ord(ch) not in _KEPT_FORMAT_CHARS):
            continue   # e.g. characters that reverse the text direction
        else:
            out.append(ch)
    return "".join(out).strip()


def edit_line(text, pos, key):
    """Applies one key press to the input line. Returns (text, pos), or
    None if the key has no meaning there."""
    def left(p):
        p -= 1
        while p > 0 and _char_width(text[p]) == 0:   # don't stop inside an emoji sequence
            p -= 1
        return max(0, p)

    def right(p):
        p += 1
        while p < len(text) and _char_width(text[p]) == 0:
            p += 1
        return min(len(text), p)

    if key in (curses.KEY_LEFT,):
        return text, left(pos)
    if key in (curses.KEY_RIGHT,):
        return text, right(pos)
    if key in (curses.KEY_HOME, "\x01"):
        return text, 0
    if key in (curses.KEY_END, "\x05"):
        return text, len(text)
    if key in (curses.KEY_BACKSPACE, 8, 127, "\x7f", "\b"):
        start = left(pos)
        return text[:start] + text[pos:], start
    if key in (curses.KEY_DC,):
        return text[:pos] + text[right(pos):], pos
    if key == "\x15":                               # Ctrl-U: up to the cursor
        return text[pos:], 0
    if key == "\x17":                               # Ctrl-W: previous word
        start = text[:pos].rstrip().rfind(" ") + 1
        return text[:start] + text[pos:], start
    if isinstance(key, str) and (key.isprintable() or key == "\u200d"):
        return text[:pos] + key + text[pos:], pos + len(key)
    return None


def visible_input(text, pos, room):
    """The part of a long input line around the cursor that fits into
    `room` columns, and the cursor's column within it."""
    start = 0
    while display_width(text[start:pos]) > room - 1:
        start += 1
    return truncate_to_width(text[start:], room), display_width(text[start:pos])


def human_ago(seconds):
    seconds = max(0, int(seconds))
    if seconds < 90:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 90:
        return f"{minutes} min"
    hours = minutes // 60
    if hours < 48:
        return f"{hours} h"
    return f"{hours // 24} d"


def channel_display_name(name):
    """Some nodes already store channel names with a leading '#', others
    don't - normalize to exactly one '#' prefix here instead of doubling
    it up."""
    return f"#{name.lstrip('#')}"

# Compute terminal column width correctly: regular characters are 1
# column wide, many emoji and CJK characters are 2 columns wide -
# Python's slicing/ljust, however, always counts "1 character = 1
# column". Without this correction, lines with emoji (whether our own
# icons like 🔒/📡 or any emoji in chat messages from other mesh users)
# would overrun the right box border.
#
# Solved here without an external dependency (no "pip install" needed):
# the standard library's unicodedata already knows the "East Asian
# Width" for most characters (W/F = double-width). A handful of common
# symbol/emoji blocks are inconsistently classified there as "Neutral"
# instead of "Wide", even though terminals still render them
# double-width - those are covered explicitly below via Unicode ranges.
# Zero-width joiners and variation selectors (used e.g. in skin-tone or
# flag emoji sequences from other mesh users) are counted as width 0,
# since they don't take up their own terminal column.
_WIDE_RANGES = (
    (0x1100, 0x115F),    # Hangul Jamo
    (0x2600, 0x27BF),    # Misc Symbols & Dingbats (☀ ☁ ⚡ ❄ ✅ ...)
    (0x2B00, 0x2BFF),    # Misc Symbols and Arrows
    (0x2E80, 0xA4CF),    # CJK Radicals ... Yi (roughly, no gaps)
    (0xAC00, 0xD7A3),    # Hangul Syllables
    (0xF900, 0xFAFF),    # CJK Compatibility Ideographs
    (0xFF00, 0xFF60),    # Fullwidth Forms
    (0xFFE0, 0xFFE6),
    (0x1F000, 0x1F2FF),  # Mahjong/Domino/Playing Cards/Enclosed chars
    (0x1F300, 0x1FAFF),  # Misc Symbols/Pictographs, Emoticons, Transport, Supplemental Symbols
    (0x20000, 0x3FFFD),  # CJK Extension B+
)

_ZERO_WIDTH_CATEGORIES = ("Mn", "Me", "Cf")  # combining marks, format chars (ZWJ, variation selectors, ...)


def _char_width(ch):
    cp = ord(ch)
    if cp == 0:
        return 0
    if unicodedata.category(ch) in _ZERO_WIDTH_CATEGORIES:
        return 0
    if any(lo <= cp <= hi for lo, hi in _WIDE_RANGES):
        return 2
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def display_width(s):
    return sum(_char_width(ch) for ch in s)


def truncate_to_width(s, width):
    """Truncates s so it occupies at most `width` terminal columns
    (instead of just `width` characters)."""
    out = []
    w = 0
    for ch in s:
        cw = _char_width(ch)
        if w + cw > width:
            break
        out.append(ch)
        w += cw
    return "".join(out)


def pad_to_width(s, width):
    """Like str.ljust, but correctly counts wide characters (emoji,
    CJK, ...) as 2 columns instead of 1."""
    w = display_width(s)
    return s + " " * max(0, width - w)


def fit_to_width(s, width):
    """Combines truncate + pad to exactly `width` columns."""
    return pad_to_width(truncate_to_width(s, width), width)


def wrap_by_width(text, width):
    """Like textwrap.wrap, but measures column width instead of character count."""
    words = text.split(" ")
    lines = []
    current = ""
    for word in words:
        candidate = f"{current} {word}" if current else word
        if not current or display_width(candidate) <= width:
            current = candidate
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)

    result = []
    for line in lines:
        while display_width(line) > width:
            head = truncate_to_width(line, width)
            result.append(head)
            line = line[len(head):]
        result.append(line)
    return result or [text]
