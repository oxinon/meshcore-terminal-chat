"""Rules independent of connection and screen: message limits, contact
selection, commands of the node."""
import time

MAX_TEXT_BYTES = 160         # firmware MAX_TEXT_LEN (bytes, not characters)
CLI_MIN_FIRMWARE = 14        # protocol version of firmware 1.18
MAX_CLI_BYTES = 170          # has to fit into one frame of 176 bytes
CLI_HELP = """\
ver                          firmware version
get wifi.status              also: wifi.ip, wifi.ssid, wifi.enabled
get radio                    also: freq, tx, dutycycle, radio.rxgain
get name                     change with: set name <name>
get path.hash.mode           also: multi.acks, rxdelay, txdelay
gps                          also: gps on, gps off, gps fix
get ui.auto_off_delay        display, change with: set ui.auto_off_delay <seconds>
reboot, poweroff             ask for confirmation first
All commands: https://docs.meshcore.io/companion_cli/"""

CONTACT_TYPES_WITHOUT_DM = (2, 4)   # repeaters and sensors
SYSTEM_KEY = "SYSTEM"   # pseudo-chat for notes that belong to no conversation


def dm_key(public_key):
    """Key of the conversation with a contact. For unknown senders only the
    first 12 characters of the public key are known."""
    return "dm:" + (public_key or "unknown")


def is_dm(key):
    return isinstance(key, str) and key.startswith("dm:")


def chat_rows(channel_order, messages, selected, row):
    """The chat list and the selected row in it: channels, conversations
    (latest first), system notes. The selection sticks to the chat; `row` is
    used if it is gone. A selected conversation is listed even while empty."""
    dms = sorted((k for k, v in messages.items() if is_dm(k) and v),
                 key=lambda k: messages[k][-1]["ts"], reverse=True)
    if is_dm(selected) and selected not in dms:
        # The sender may have become known, which completes the key.
        full = next((k for k in dms if k.startswith(selected)), None)
        if full:
            selected = full
        else:
            dms.insert(0, selected)
    keys = list(channel_order) + dms + [SYSTEM_KEY]
    return keys, keys.index(selected) if selected in keys else max(0, min(row, len(keys) - 1))


def route_label(hops):
    """out_path_len of a contact: 0 = direct neighbor, -1/255 = no route
    known yet (messages are flooded)."""
    if hops is None or hops in (-1, 255):
        return "route unknown"
    return "direct" if hops == 0 else f"{hops} hop(s)"


def contacts_for_view(contacts, cfg, show_all, now=None):
    """Contacts newest first, limited to MESHCORE_CONTACTS_ACTIVE_HOURS and
    MESHCORE_CONTACTS_LIMIT unless show_all is set."""
    result = sorted(contacts, key=lambda c: c.get("last_advert") or 0, reverse=True)
    if show_all:
        return result
    oldest = (now if now is not None else time.time()) - cfg["contacts_active_hours"] * 3600
    return [c for c in result if (c.get("last_advert") or 0) >= oldest][:cfg["contacts_limit"]]


def dm_candidates(contacts, messages, query):
    """Contacts for the recipient list: recent DM partners first, then by
    last advert. A search matches anywhere in the name, but names starting
    with it come first."""
    recent = {k: v[-1]["ts"] for k, v in messages.items() if is_dm(k) and v}
    query = query.strip().lower()
    result = [c for c in contacts if c.get("type") not in CONTACT_TYPES_WITHOUT_DM
              and query in (c.get("adv_name") or "").lower()]
    result.sort(key=lambda c: (not (c.get("adv_name") or "").lower().startswith(query),
                               -recent.get(dm_key(c.get("public_key")), 0), -(c.get("last_advert") or 0)))
    return result


def follow_selection(contacts, public_key, index):
    """Row of the selected contact. The lists reorder themselves whenever an
    advert comes in, so the selection sticks to the contact, not to the row.
    `index` is used if there is no such contact (any more)."""
    for i, c in enumerate(contacts):
        if public_key and c.get("public_key") == public_key:
            return i
    return max(0, min(index, len(contacts) - 1))


def cli_warning(command):
    """Why a command needs confirmation, or None if it is harmless."""
    c = " ".join(command.lower().split())
    if c == "reboot":
        return "The node restarts, the connection is interrupted."
    if c in ("poweroff", "shutdown"):
        return "The node switches off and can only be switched on again at the device."
    if c.startswith("set wifi."):
        return "Wrong WiFi settings lock you out over the network after the next reboot."
    if c.startswith(("set radio ", "set freq ")):
        return "With wrong radio settings you no longer reach your mesh."
    return None


def cli_masked(command):
    """The command as it may be displayed: without passwords and PINs."""
    words = command.split()
    if len(words) > 2 and words[0].lower() == "set" and words[1].lower() in ("wifi.pwd", "pin"):
        return f"{words[0]} {words[1]} ****"
    return command


def max_text_bytes(target_kind, device_name):
    """How many bytes a message may have. In channels the firmware puts
    "<device name>: " in front and silently cuts off whatever exceeds the
    limit; direct messages that are too long are rejected."""
    if target_kind == "cli":
        return MAX_CLI_BYTES
    if target_kind == "channel":
        return MAX_TEXT_BYTES - len(f"{device_name or ''}: ".encode("utf-8"))
    return MAX_TEXT_BYTES
