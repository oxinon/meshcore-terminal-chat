"""The curses interface: draws snapshots of the engine, sends it actions."""
import curses
import time

from chatview import DELIVERY_MARKS, ChatPane
from config import connection_label
from logic import (
    SYSTEM_KEY,
    chat_rows,
    cli_masked,
    cli_warning,
    contacts_for_view,
    dm_candidates,
    dm_key,
    follow_selection,
    is_dm,
    max_text_bytes,
    route_label,
)
from textutil import (
    channel_display_name,
    display_width,
    edit_line,
    fit_to_width,
    human_ago,
    pad_to_width,
    truncate_to_width,
    visible_input,
    wrap_by_width,
)


def safe_addstr(stdscr, y, x, text, attr=0):
    """addstr that swallows curses.error (e.g. writing past the edge of a
    too-small terminal) so one problematic line doesn't abort every
    subsequent line in the same block - unlike wrapping several addstr
    calls in a single try/except, where the first failure skips the rest."""
    try:
        stdscr.addstr(y, x, text, attr)
    except curses.error:
        pass


# Hotkey hints per view, kept as one logical string and wrapped to fit the
# terminal width at render time (see run_tui) instead of being silently
# cut off when the window is narrow.
HINTS = {
    "chat": ("↑/↓ channel | PgUp/PgDn/End scroll | / search | Enter/i compose | m DM | N new channel "
             "| P public channel | R resend | T trace | K show key | D delete | c contacts | g status "
             "| : command line | q quit"),
    "search": "↑/↓ select | Enter show in chat | / new search | Esc back | q quit",
    "contacts": "↑/↓ select | Enter write DM | D delete | a active/all | r refresh | c/Esc back | q quit",
    "settings": ("n Name | t TX power | a Advert | A Flood advert | s Flood scope "
                 "| r Reboot | : command line | g/Esc back | q quit"),
}


def draw_box(stdscr, y, x, h, w, title=None, border_pair=3):
    """Draws an htop-style box with a title on the top edge."""
    try:
        stdscr.addstr(y, x, "┌" + "─" * (w - 2) + "┐", curses.color_pair(border_pair))
        for i in range(1, h - 1):
            stdscr.addstr(y + i, x, "│", curses.color_pair(border_pair))
            stdscr.addstr(y + i, x + w - 1, "│", curses.color_pair(border_pair))
        stdscr.addstr(y + h - 1, x, "└" + "─" * (w - 2) + "┘", curses.color_pair(border_pair))
        if title:
            label = f" {title} "
            stdscr.addstr(y, x + 2, label, curses.color_pair(border_pair) | curses.A_BOLD)
    except curses.error:
        pass


def contact_of(snap, key):
    """The contact of a conversation, None if it is not in the contact list."""
    return next((c for c in snap["contacts"] if dm_key(c.get("public_key")) == key), None)


def chat_name(snap, key):
    if key == SYSTEM_KEY:
        return "ℹ System"
    if is_dm(key):
        name = (contact_of(snap, key) or {}).get("adv_name") or snap["dm_names"].get(key)
        return "🔒 " + (name or key[3:15])
    return channel_display_name(snap["channels"].get(key, str(key)))


def kind_pair(kind):
    return {"out": 5, "sys": 6, "in": 8, "mention": 9, "date": 3,
            "unconfirmed": 6, "failed": 7, "new": 7, "found": 4}.get(kind, 8)


def run_tui(stdscr, engine):
    curses.curs_set(0)
    if hasattr(curses, "set_escdelay"):
        curses.set_escdelay(50)   # otherwise Esc reacts a full second late
    stdscr.nodelay(False)
    stdscr.timeout(300)
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(1, curses.COLOR_BLACK, curses.COLOR_GREEN)   # header
    curses.init_pair(2, curses.COLOR_GREEN, -1)                   # connected / ok
    curses.init_pair(3, curses.COLOR_CYAN, -1)                    # box border
    curses.init_pair(4, curses.COLOR_BLACK, curses.COLOR_CYAN)    # selected row
    curses.init_pair(5, curses.COLOR_GREEN, -1)                   # own messages
    curses.init_pair(6, curses.COLOR_YELLOW, -1)                  # system/warning
    curses.init_pair(7, curses.COLOR_RED, -1)                     # error / disconnected
    curses.init_pair(8, curses.COLOR_WHITE, -1)                   # normal text
    curses.init_pair(9, curses.COLOR_BLACK, curses.COLOR_YELLOW)  # @mention highlight

    selected_idx = 0
    selected_key = None    # selected chat, None = nothing chosen yet, show the first row
    pane = ChatPane(engine)
    search_query, search_results, search_selected = "", [], 0
    channels_scroll = 0
    contacts_scroll = 0
    contacts_selected = 0
    contacts_key = None    # public key of the selected contact, None = go by the row
    contacts_show_all = False
    view = "chat"          # chat | contacts | settings | search | cli (always in insert mode)
    mode = "normal"        # normal | insert
    insert_target = None   # ("channel", key) | ("dm_target",) | ("dm_text", contact) | ("settings_name",) | ("settings_txpower",)
    input_buffer = ""
    input_pos = None       # cursor in input_buffer, None = at the end
    cli_recall = 0         # how many commands back with the Up key, 0 = new one
    cli_scroll = 0
    picker_selected = 0    # selected row in the DM recipient list
    picker_key = None      # same as contacts_key
    status_msg = "Ready."
    last_result_seen_ts = 0.0
    alerts_beeped = 0      # engine.alert_count we've already beeped for

    while True:
        snap = engine.snapshot()
        combined_keys, selected_idx = chat_rows(snap["channel_order"], snap["messages"], selected_key, selected_idx)
        current_key = combined_keys[selected_idx]
        # Until the channels are loaded the first row is just some conversation
        # that nobody chose - do not settle on it or mark it as read.
        if selected_key is not None or snap["node_connected"]:
            selected_key = current_key

        lr = snap.get("last_result")
        if lr and lr["ts"] > last_result_seen_ts:
            last_result_seen_ts = lr["ts"]
            status_msg = ("✓ " if lr["ok"] else "✗ ") + lr["msg"]

        # The chat being viewed counts as read, unless scrolled up.
        if view == "chat":
            pane.open(current_key)
            unread = snap["unread"].get(current_key, 0)
            if (selected_key is not None and unread
                    and pane.see(snap["messages"].get(current_key, []), unread)):
                engine.mark_read(current_key)
                del snap["unread"][current_key]
                snap["unread_mentions"].discard(current_key)
        else:
            pane.leave()
        unread_mention_keys = snap["unread_mentions"]
        if snap["alert_count"] > alerts_beeped:
            alerts_beeped = snap["alert_count"]
            try:
                curses.beep()
            except curses.error:
                pass

        stdscr.erase()
        h, w = stdscr.getmaxyx()
        box_w = max(w - 3, 20)

        # ── Header ──
        conn_txt = "CONNECTED" if snap["node_connected"] else "DISCONNECTED"
        dev_name = (snap["device_status"] or {}).get("name") or "MeshCore"
        header_left = f" MESHCHAT · {dev_name}"
        if snap["unread"]:
            header_left += f"   {sum(snap['unread'].values())} new"
        if unread_mention_keys:
            header_left += f"   🔔×{len(unread_mention_keys)}"
        header = pad_to_width(header_left, w - len(conn_txt) - 2) + conn_txt + " "
        header_pair = 1 if snap["node_connected"] else 7
        safe_addstr(stdscr, 0, 0, truncate_to_width(header, w), curses.color_pair(header_pair) | curses.A_BOLD)

        # ── Info line ──
        ds = snap["device_status"] or {}
        bat = ds.get("battery") or {}
        bat_txt = f"{bat['voltage']}V (~{bat['percent']}%)" if bat.get("voltage") is not None else "?"
        tx_txt = f"{ds.get('tx_power', '?')}/{ds.get('max_tx_power', '?')}dBm"
        info_line = (f" {snap['status_text']}   🔋 {bat_txt}   TX {tx_txt}   "
                      f"Contacts: {ds.get('contacts_count', '?')}")
        safe_addstr(stdscr, 1, 0, truncate_to_width(info_line, w), curses.color_pair(8) | curses.A_DIM)

        # ── Footer height: computed up front so the content area above
        # shrinks instead of the hint line getting cut off when the
        # terminal is narrow/short. Normal mode wraps the hint hotkeys
        # across as many lines as needed; insert mode is always 2 lines
        # (input prompt + short "Enter/Esc" line). ──
        if mode == "insert":
            hint_lines = ["Enter to send   Esc to cancel"]
            footer_body = 2  # prompt line + the line above
        else:
            hint_lines = wrap_by_width(HINTS.get(view, ""), max(10, w - 4)) or [""]
            footer_body = 1 + len(hint_lines)  # status line + hint line(s)
        footer_total = min(footer_body + 1, h - 3)   # +1 spacer row above the screen edge
        footer_total = max(footer_total, 2)
        footer_y = h - footer_total

        content_top = 2
        content_bottom = max(content_top + 4, footer_y - 1)   # 1-row gap above the footer
        content_h = max(4, content_bottom - content_top)

        # ── Main area depending on view ──
        if view == "chat":
            # Channel list height: as tall as it needs to be up to the
            # available space, but always leave the chat pane below at
            # least min_chat_h rows - and scroll (like the contacts view)
            # instead of just cutting channels off the bottom.
            min_chat_h = 6
            max_channels_h = max(3, content_h - min_chat_h)
            channels_h = max(3, min(len(combined_keys) + 2, max_channels_h))
            visible_channels = channels_h - 2

            if selected_idx < channels_scroll:
                channels_scroll = selected_idx
            elif selected_idx >= channels_scroll + visible_channels:
                channels_scroll = selected_idx - visible_channels + 1
            channels_scroll = max(0, min(channels_scroll, max(0, len(combined_keys) - visible_channels)))

            channels_title = "Channels"
            if len(combined_keys) > visible_channels:
                channels_title = f"Channels {channels_scroll + 1}-{min(channels_scroll + visible_channels, len(combined_keys))}/{len(combined_keys)}"
            draw_box(stdscr, content_top, 1, channels_h, box_w, title=channels_title)
            for i, key in enumerate(combined_keys[channels_scroll:channels_scroll + visible_channels]):
                idx = channels_scroll + i
                row = content_top + 1 + i
                name = truncate_to_width(chat_name(snap, key), 23)
                if key in unread_mention_keys:
                    name = "🔔 " + name
                unread = snap["unread"].get(key, 0)
                if unread:
                    count = f" ({unread})"
                    name = truncate_to_width(name, 23 - len(count)) + count
                msgs = snap["messages"].get(key, [])
                preview = ""
                if msgs:
                    mark = DELIVERY_MARKS.get(msgs[-1]["meta"].get("status"), "")
                    preview = truncate_to_width(msgs[-1]["text"], 40) + (f"  {mark}" if mark else "")
                line = f" {pad_to_width(name, 24)}{preview}"
                line = fit_to_width(line, box_w - 2)
                try:
                    if idx == selected_idx:
                        pair = curses.color_pair(4) | curses.A_BOLD
                    elif key in unread_mention_keys:
                        pair = curses.color_pair(9) | curses.A_BOLD
                    elif unread:
                        pair = curses.color_pair(2) | curses.A_BOLD
                    else:
                        pair = curses.color_pair(8)
                    stdscr.addstr(row, 2, line, pair)
                except curses.error:
                    pass

            chat_top = content_top + channels_h + 1
            chat_h = max(4, content_bottom - chat_top)
            chat_title = f"Chat: {chat_name(snap, current_key)}"
            visible_lines = pane.layout(snap["messages"].get(current_key, []), box_w - 4, chat_h - 2)
            if not pane.at_end:
                unread = snap["unread"].get(current_key, 0)
                chat_title += f"   ▼ {unread} new, End = latest" if unread else "   ▼ End = latest"
            draw_box(stdscr, chat_top, 1, chat_h, box_w, title=truncate_to_width(chat_title, box_w - 6))
            for i, (line, kind, _) in enumerate(visible_lines):
                attr = curses.color_pair(kind_pair(kind)) | (curses.A_BOLD if kind in ("mention", "new") else 0)
                safe_addstr(stdscr, chat_top + 1 + i, 3, line, attr)

        elif view == "search":
            draw_box(stdscr, content_top, 1, content_h, box_w, title=truncate_to_width(
                f"Search: {search_query} ({len(search_results)}{'+' if len(search_results) >= 200 else ''})", box_w - 6))
            search_selected = max(0, min(search_selected, len(search_results) - 1))
            rows = content_h - 2
            first = max(0, search_selected - rows + 1)
            if not search_results:
                safe_addstr(stdscr, content_top + 1, 3, "Nothing found.", curses.color_pair(6))
            for i, (key, m) in enumerate(search_results[first:first + rows]):
                when = time.strftime("%Y-%m-%d %H:%M", time.localtime(m["ts"]))
                chat = fit_to_width(chat_name(snap, key), 18)
                line = f" {when}  {chat}  {'» ' if m['kind'] == 'out' else ''}{m['text']}"
                safe_addstr(stdscr, content_top + 1 + i, 2, fit_to_width(line, box_w - 2),
                            curses.color_pair(4) | curses.A_BOLD if first + i == search_selected else curses.color_pair(8))

        elif view == "contacts":
            now_ts = time.time()
            contacts = contacts_for_view(snap["contacts"], engine.cfg, contacts_show_all, now_ts)
            scope_txt = "all" if contacts_show_all else f"active in the last {engine.cfg['contacts_active_hours']} h"
            draw_box(stdscr, content_top, 1, content_h, box_w,
                     title=f"Mesh Contacts - {scope_txt}: {len(contacts)} of {len(snap['contacts'])}")
            contacts_selected = follow_selection(contacts, contacts_key, contacts_selected)
            contacts_key = contacts[contacts_selected].get("public_key") if contacts else None
            visible = content_h - 2
            if contacts_selected < contacts_scroll:
                contacts_scroll = contacts_selected
            elif contacts_selected >= contacts_scroll + visible:
                contacts_scroll = contacts_selected - visible + 1

            if not contacts:
                try:
                    stdscr.addstr(content_top + 2, 3, "No contacts to show (a = active/all).", curses.color_pair(8))
                except curses.error:
                    pass
            for i, c in enumerate(contacts[contacts_scroll:contacts_scroll + visible]):
                idx = contacts_scroll + i
                row = content_top + 1 + i
                name = c.get("adv_name") or "?"
                ago = human_ago(now_ts - (c.get("last_advert") or now_ts))
                hops = c.get("out_path_len")
                hop_txt = route_label(hops)
                line = f" {pad_to_width(name, 20)} last seen {ago:<10} {hop_txt}"
                line = fit_to_width(line, box_w - 2)
                try:
                    pair = curses.color_pair(4) | curses.A_BOLD if idx == contacts_selected else curses.color_pair(8)
                    stdscr.addstr(row, 2, line, pair)
                except curses.error:
                    pass

        elif view == "settings":
            draw_box(stdscr, content_top, 1, content_h, box_w, title="Device Status & Settings")
            radio = ds.get("radio") or {}
            region_cfg = engine.cfg.get("region") or {}
            region_label = region_cfg.get("name") or (
                "configured" if region_cfg.get("freq") is not None else "not set (.env)"
            )
            scope_name = snap.get("flood_scope_name")
            scope_label = scope_name if scope_name else "not set (classic/unscoped flood)"
            info = snap["device_info"]
            firmware = " ".join(x for x in (info.get("firmware"), f"({info['build']})" if info.get("build") else "",
                                            info.get("model")) if x) or "?"
            rows = [
                (f"Name        : {ds.get('name', '?')}", 8),
                (f"Firmware    : {firmware}", 8),
                (f"Connection  : {connection_label(engine.cfg)} - {snap['status_text']}",
                 2 if snap["node_connected"] else 7),
            ]
            if info.get("wifi_status"):
                wifi = info["wifi_status"]
                if wifi == "connected":
                    wifi += f" to {info.get('wifi_ssid', '?')}, IP {info.get('wifi_ip', '?')}"
                rows.append((f"WiFi        : {wifi}", 8))
            rows += [
                (f"Battery     : {bat_txt}", 8),
                (f"Radio       : {radio.get('freq', '?')}MHz  BW {radio.get('bw', '?')}kHz  "
                 f"SF {radio.get('sf', '?')}  CR {radio.get('cr', '?')}", 8),
                (f"TX power    : {tx_txt}", 8),
                (f"Contacts    : {ds.get('contacts_count', '?')}", 8),
                (f"Region (.env): {region_label}", 8),
                (f"Flood scope : {scope_label}", 8),
                ("", 8),
                ("[n] Name  [t] TX power  [a] Advert  [A] Flood advert  [s] Flood scope  [r] Reboot  "
                 "[:] Command line", 3),
            ]
            if lr:
                rows += [("", 8), (("✓ " if lr["ok"] else "✗ ") + lr["msg"], 2 if lr["ok"] else 7)]
            for i, (text, pair) in enumerate(rows[:content_h - 2]):
                safe_addstr(stdscr, content_top + 1 + i, 3, truncate_to_width(text, box_w - 6),
                            curses.color_pair(pair))

        elif view == "cli":
            draw_box(stdscr, content_top, 1, content_h, box_w, title="Command line of the node")
            lines = []
            for kind, text in snap["cli_log"]:
                pair = {"cmd": 2, "error": 7}.get(kind, 8)
                prefix = "» " if kind == "cmd" else "  "
                while True:   # plain cut instead of word wrap, keeps columns aligned
                    part = truncate_to_width(text, box_w - 6)
                    lines.append((prefix + part, pair))
                    text = text[len(part):]
                    if not text or not part:
                        break
            if not lines:
                lines = [("  Enter a command, \"help\" shows the most useful ones.", 3)]
            visible = content_h - 2
            cli_scroll = max(0, min(cli_scroll, len(lines) - visible))
            start = max(0, len(lines) - visible - cli_scroll)
            for i, (text, pair) in enumerate(lines[start:start + visible]):
                safe_addstr(stdscr, content_top + 1 + i, 2, text, curses.color_pair(pair))

        # ── DM recipient list on top of the current view ──
        candidates = []
        if mode == "insert" and insert_target[0] == "dm_target":
            candidates = dm_candidates(snap["contacts"], snap["messages"], input_buffer)
            picker_selected = follow_selection(candidates, picker_key, picker_selected)
            picker_key = candidates[picker_selected].get("public_key") if candidates else None
            rows = content_h - 2
            first = max(0, picker_selected - rows + 1)
            for i in range(content_h):
                safe_addstr(stdscr, content_top + i, 1, " " * box_w)
            draw_box(stdscr, content_top, 1, content_h, box_w, title=f"Direct message to ({len(candidates)})")
            if not candidates:
                safe_addstr(stdscr, content_top + 1, 3, "No matching contact.", curses.color_pair(6))
            for i, c in enumerate(candidates[first:first + rows]):
                ago = human_ago(time.time() - (c.get("last_advert") or time.time()))
                line = fit_to_width(f" {pad_to_width(c.get('adv_name') or '?', 32)} last seen {ago:<8} "
                                    f"{(c.get('public_key') or '')[:8]}", box_w - 2)
                chosen = first + i == picker_selected
                safe_addstr(stdscr, content_top + 1 + i, 2, line,
                            curses.color_pair(4) | curses.A_BOLD if chosen else curses.color_pair(8))

        # ── Footer: input line + (possibly multi-line) hint ──
        cursor = None
        if mode == "insert":
            free_slots_txt = ""
            if insert_target and insert_target[0] in ("new_channel_slot", "new_public_channel_slot"):
                occupied = set(snap["channels"].keys())
                max_scan = engine.channel_slots
                free_slots = [i for i in range(max_scan) if i not in occupied]
                if free_slots:
                    shown = ", ".join(str(i) for i in free_slots[:10])
                    more = "…" if len(free_slots) > 10 else ""
                    free_slots_txt = f"free: {shown}{more}"
                else:
                    free_slots_txt = "none free - raise MESHCORE_MAX_CHANNEL_SCAN or delete a channel"
            prompts = {
                "dm_target": "To (type to search): ",
                "dm_text": f"Message to {insert_target[1].get('adv_name') or '?'}: "
                           if insert_target[0] == "dm_text" else "",
                "search": "Search all chats: ",
                "cli": "» ",
                "cli_confirm": "Really run this command? [y/N] ",
                "settings_name": "New device name: ",
                "settings_txpower": f"New TX power (0-{ds.get('max_tx_power', '?')}): ",
                "settings_scope": "Flood scope (region name, e.g. hansemesh; empty = classic/unscoped flood): ",
                "new_channel_name": "Name for new channel: ",
                "new_public_channel_name": ("Name for the public channel ('Public' = the one canonical "
                                             "global channel; any other name = a new public topic channel "
                                             "of its own, like #test): "),
                "new_channel_secret": (
                    f"Key for \u201e{insert_target[1] if insert_target and len(insert_target) > 1 else '?'}\u201c "
                    "(32 hex characters, empty = automatic): "
                ),
                "new_channel_slot": f"Slot ({free_slots_txt}; empty = auto-pick): ",
                "new_public_channel_slot": f"Slot ({free_slots_txt}; empty = auto-pick): ",
            }
            if insert_target and insert_target[0] == "channel":
                prompt = "Message: "
            else:
                prompt = prompts.get(insert_target[0] if insert_target else "", "> ")
            hint, hint_pair = hint_lines[0], 3
            if insert_target[0] == "cli":
                hint = "Enter run   ↑/↓ earlier commands   PgUp/PgDn scroll   Esc back"
            elif insert_target[0] == "cli_confirm":
                hint, hint_pair = f"{cli_masked(insert_target[1])}: {cli_warning(insert_target[1])}", 7
            if insert_target and insert_target[0] in ("channel", "dm_text"):
                limit = max_text_bytes(insert_target[0], ds.get("name"))
                used = len(input_buffer.strip().encode("utf-8"))
                hint = f"{used}/{limit} bytes   {hint}"
                if used > limit:
                    hint, hint_pair = f"{used}/{limit} bytes - too long, please shorten   Esc to cancel", 7
            if insert_target[0] == "search":
                hint = "Enter search   Esc cancel"
            if insert_target[0] == "dm_target":
                hint = "↑/↓ choose   Enter select   Esc cancel"
            prompt = truncate_to_width(prompt, max(10, w - 24))
            pos = len(input_buffer) if input_pos is None else min(input_pos, len(input_buffer))
            shown, column = visible_input(input_buffer, pos, max(5, w - 4 - display_width(prompt)))
            safe_addstr(stdscr, footer_y, 2, prompt + shown, curses.color_pair(2) | curses.A_BOLD)
            cursor = (footer_y, min(w - 1, 2 + display_width(prompt) + column))
            safe_addstr(stdscr, footer_y + 1, 2, hint[:w - 4], curses.color_pair(hint_pair))
        else:
            safe_addstr(stdscr, footer_y, 2, status_msg[:w - 4], curses.color_pair(8) | curses.A_DIM)
            for i, line in enumerate(hint_lines):
                row = footer_y + 1 + i
                if row >= h - 1:   # never write the very last row (spacer, avoids curses edge errors)
                    break
                safe_addstr(stdscr, row, 2, line[:w - 4], curses.color_pair(3))

        try:
            curses.curs_set(1 if cursor else 0)
            if cursor:
                stdscr.move(*cursor)
        except curses.error:
            pass
        stdscr.refresh()

        try:
            key = stdscr.get_wch()
        except curses.error:
            key = -1
        except KeyboardInterrupt:
            break

        is_int = isinstance(key, int)

        # ── Insert mode: typing text ──
        if mode == "insert":
            if (is_int and key in (10, 13, curses.KEY_ENTER)) or key in ("\n", "\r"):
                text = input_buffer.strip()
                target = insert_target
                if (target[0] in ("channel", "dm_text", "cli")
                        and len(text.encode("utf-8")) > max_text_bytes(target[0], ds.get("name"))):
                    continue   # keep the text, the footer says why
                input_pos = None
                if target[0] in ("cli", "cli_confirm"):
                    if target[0] == "cli_confirm":
                        insert_target = ("cli",)
                        if text.lower() == "y":
                            engine.submit(engine.action_cli(target[1]))
                    elif text and cli_warning(text):
                        insert_target = ("cli_confirm", text)
                    elif text:
                        engine.submit(engine.action_cli(text))
                    input_buffer = ""
                    cli_recall = cli_scroll = 0
                    continue
                if target[0] == "dm_target":
                    if candidates:
                        insert_target = ("dm_text", candidates[picker_selected])
                        input_buffer = ""
                        view = "chat"
                        pane.to_end()
                        selected_key = dm_key(candidates[picker_selected].get("public_key"))
                    continue
                if target[0] == "search":
                    mode, insert_target, input_buffer = "normal", None, ""
                    if text:
                        view, search_query, search_selected = "search", text, 0
                        search_results = engine.search(text)
                    continue
                if target[0] == "new_channel_name" and text:
                    insert_target = ("new_channel_secret", text)
                    input_buffer = ""
                    continue
                if target[0] == "new_channel_secret":
                    # Empty is valid -> key auto-derived from the channel
                    # name (the node's default behavior). Either way, on to
                    # the slot step next.
                    insert_target = ("new_channel_slot", target[1], text or None)
                    input_buffer = ""
                    continue
                if target[0] == "new_public_channel_name":
                    # Empty falls back to "Public" inside the action itself.
                    insert_target = ("new_public_channel_slot", text or "Public")
                    input_buffer = ""
                    continue

                if target[0] == "new_channel_slot":
                    # Empty slot is valid -> auto-pick the first free one.
                    engine.submit(engine.action_create_channel(target[1], target[2], text or None))
                elif target[0] == "new_public_channel_slot":
                    engine.submit(engine.action_add_public_channel(target[1], text or None))
                elif target[0] == "settings_scope":
                    # An empty field is valid here too -> clears the scope
                    # (classic unscoped flood).
                    engine.submit(engine.action_set_flood_scope(text))
                elif text:
                    if target[0] == "channel":
                        engine.submit(engine.action_send_channel(target[1], text))
                    elif target[0] == "dm_text":
                        engine.submit(engine.action_send_dm(target[1], text))
                    elif target[0] == "settings_name":
                        engine.submit(engine.action_set_name(text))
                    elif target[0] == "settings_txpower":
                        engine.submit(engine.action_set_tx_power(text))
                mode = "normal"
                insert_target = None
                input_buffer = ""
                pane.to_end()
            elif insert_target[0] == "cli_confirm" and key in (27, "\x1b"):
                insert_target, input_buffer, input_pos = ("cli",), "", None
            elif (is_int and key == 27) or key == "\x1b":
                if view == "cli":
                    view = "chat"
                mode = "normal"
                insert_target = None
                input_buffer = ""
                input_pos = None
            elif insert_target[0] == "cli" and is_int and key in (curses.KEY_UP, curses.KEY_DOWN):
                earlier = [t for kind, t in snap["cli_log"] if kind == "cmd" and "****" not in t]
                cli_recall += 1 if key == curses.KEY_UP else -1
                cli_recall = max(0, min(cli_recall, len(earlier)))
                input_buffer, input_pos = (earlier[-cli_recall] if cli_recall else ""), None
            elif insert_target[0] == "cli" and is_int and key in (curses.KEY_PPAGE, curses.KEY_NPAGE):
                cli_scroll = max(0, cli_scroll + (5 if key == curses.KEY_PPAGE else -5))
            elif candidates and is_int and key in (curses.KEY_UP, curses.KEY_DOWN):
                picker_selected += 1 if key == curses.KEY_DOWN else -1
                picker_key = None
            elif not (is_int and key == -1):
                pos = len(input_buffer) if input_pos is None else min(input_pos, len(input_buffer))
                edited = edit_line(input_buffer, pos, key)
                if edited:
                    if edited[0] != input_buffer:
                        picker_selected, picker_key = 0, None
                    input_buffer, input_pos = edited
            continue

        # ── Normal mode: hotkeys ──
        input_pos = None
        picker_selected, picker_key = 0, None
        if is_int and key in (curses.KEY_UP,) and view == "chat":
            selected_key = combined_keys[(selected_idx - 1) % len(combined_keys)]
        elif is_int and key in (curses.KEY_DOWN,) and view == "chat":
            selected_key = combined_keys[(selected_idx + 1) % len(combined_keys)]
        elif is_int and key in (curses.KEY_UP,) and view == "contacts":
            contacts_selected, contacts_key = max(0, contacts_selected - 1), None
        elif is_int and key in (curses.KEY_DOWN,) and view == "contacts":
            contacts_selected, contacts_key = contacts_selected + 1, None
        elif is_int and key == curses.KEY_PPAGE and view == "chat":
            pane.scroll(-5)
        elif is_int and key == curses.KEY_END and view == "chat":
            pane.to_end()
        elif is_int and key in (curses.KEY_UP, curses.KEY_DOWN) and view == "search":
            search_selected += 1 if key == curses.KEY_DOWN else -1
        elif not is_int and key == "/" and view in ("chat", "search"):
            mode, insert_target, input_buffer = "insert", ("search",), ""
        elif is_int and key == curses.KEY_NPAGE and view == "chat":
            pane.scroll(5)
        elif (not is_int and key in ("\n", "\r", "i")) or (is_int and key in (10, 13, curses.KEY_ENTER)):
            if view == "chat":
                if current_key == SYSTEM_KEY:
                    status_msg = "Nothing can be sent here. Press m to write a direct message."
                elif is_dm(current_key):
                    contact = contact_of(snap, current_key)
                    if contact:
                        mode, insert_target, input_buffer = "insert", ("dm_text", contact), ""
                    else:
                        status_msg = "Cannot reply: the sender is not in the contact list of the node."
                else:
                    mode, insert_target, input_buffer = "insert", ("channel", current_key), ""
            elif view == "search" and search_results:
                found_key, found = search_results[search_selected]
                if found_key in snap["channels"] or snap["messages"].get(found_key):
                    view, selected_key = "chat", found_key
                    pane.jump(found_key, found)
                else:
                    status_msg = "This chat has been deleted."
            elif view == "contacts" and snap["contacts"]:
                contacts_sorted = contacts_for_view(snap["contacts"], engine.cfg, contacts_show_all)
                if 0 <= contacts_selected < len(contacts_sorted):
                    contact = contacts_sorted[contacts_selected]
                    view = "chat"
                    selected_key = dm_key(contact.get("public_key"))
                    pane.to_end()
                    mode, insert_target, input_buffer = "insert", ("dm_text", contact), ""
        elif not is_int and key == "m":
            mode, insert_target, input_buffer = "insert", ("dm_target",), ""
        elif not is_int and key == "N" and view == "chat":
            mode, insert_target, input_buffer = "insert", ("new_channel_name",), ""
        elif not is_int and key == "P" and view == "chat":
            mode, insert_target, input_buffer = "insert", ("new_public_channel_name",), "Public"
        elif not is_int and key == "T" and view == "chat":
            status_msg = "Sending trace …"
            engine.submit(engine.action_send_trace())
        elif not is_int and key == "R" and view == "chat":
            unsent = next((m for m in reversed(snap["messages"].get(current_key, []))
                           if m["kind"] == "out" and m["meta"].get("status") in ("failed", "unconfirmed")), None)
            contact = contact_of(snap, current_key)
            if not unsent:
                status_msg = "Nothing to resend: no message marked with ⚠ in this chat."
            elif is_dm(current_key) and not contact:
                status_msg = "Cannot resend: the recipient is not in the contact list of the node."
            else:
                status_msg = f"Sending again: {unsent['text']}"
                engine.submit(engine.action_resend(current_key, unsent, contact))
                pane.to_end()
        elif not is_int and key == "K" and view == "chat":
            if current_key not in snap["channels"]:
                status_msg = "Only channels have a key."
            else:
                secret = snap["channel_secrets"].get(current_key)
                cname = channel_display_name(snap["channels"].get(current_key, str(current_key)))
                status_msg = f"Key for {cname}: {secret}" if secret else "Key not available."
        elif not is_int and key == "D" and view == "chat":
            if current_key == SYSTEM_KEY:
                status_msg = "The system notes cannot be deleted, they are not saved anyway."
            elif is_dm(current_key):
                status_msg = confirm_and_run(
                    engine, f"The conversation with „{chat_name(snap, current_key)[2:]}“ will be deleted on "
                            "this computer. The contact stays.",
                    "Really delete?", lambda: engine.action_delete_conversation(current_key), "Deletion cancelled.")
                if current_key not in engine.messages:
                    selected_key = combined_keys[selected_idx + 1]   # the system notes always follow
            else:
                name = snap["channels"].get(current_key, str(current_key))
                status_msg = confirm_and_run(
                    engine, f"Channel \u201e{name}\u201c (slot {current_key}) will be deleted from the node, "
                            "together with its saved history.",
                    "Really delete?", lambda: engine.action_delete_channel(current_key), "Deletion cancelled.")
        elif not is_int and key == "D" and view == "contacts":
            contacts_sorted = contacts_for_view(snap["contacts"], engine.cfg, contacts_show_all)
            if 0 <= contacts_selected < len(contacts_sorted):
                contact = contacts_sorted[contacts_selected]
                name = contact.get("adv_name") or "?"
                status_msg = confirm_and_run(
                    engine, f"Contact \u201e{name}\u201c will be removed from the contact list.",
                    "Really delete?", lambda: engine.action_delete_contact(contact), "Deletion cancelled.")
            else:
                status_msg = "No contact selected."
        elif not is_int and key == "a" and view == "contacts":
            contacts_show_all = not contacts_show_all
            contacts_selected, contacts_key = 0, None
        elif not is_int and key == "c":
            view = "chat" if view == "contacts" else "contacts"
        elif not is_int and key == ":":
            view, mode, insert_target, input_buffer = "cli", "insert", ("cli",), ""
            cli_recall = cli_scroll = 0
        elif not is_int and key == "g":
            view = "chat" if view == "settings" else "settings"
        elif not is_int and key == "n" and view == "settings":
            mode, insert_target, input_buffer = "insert", ("settings_name",), ""
        elif not is_int and key == "t" and view == "settings":
            mode, insert_target, input_buffer = "insert", ("settings_txpower",), ""
        elif not is_int and key == "s" and view == "settings":
            mode, insert_target, input_buffer = "insert", ("settings_scope",), ""
        elif not is_int and key == "a" and view == "settings":
            status_msg = "Sending advert …"
            engine.submit(engine.action_send_advert(False))
        elif not is_int and key == "A" and view == "settings":
            status_msg = "Sending flood advert …"
            engine.submit(engine.action_send_advert(True))
        elif not is_int and key == "r":
            if view == "chat":
                status_msg = "Scanning channels …"
                engine.submit(engine.action_rescan())
            elif view == "contacts":
                status_msg = "Refreshing contacts …"
                engine.submit(engine.action_refresh_contacts())
            elif view == "settings":
                status_msg = confirm_and_run(
                    engine, "The device will now reboot. The connection will be rebuilt automatically afterward.",
                    "Really reboot?", engine.action_reboot, "Reboot cancelled.")
        elif (is_int and key == 27) or key == "\x1b":
            if view != "chat":
                view = "chat"
        elif not is_int and key == "q":
            break


def confirm_and_run(engine, warning, question, action, cancelled):
    """Leaves curses briefly, asks for confirmation and waits for the
    result - for things that cannot simply be undone. `action` is only
    called (and thereby started) after a "y"."""
    curses.endwin()
    print(f"\n⚠ {warning}")
    msg = cancelled
    if input(f"{question} [y/N] ").strip().lower() == "y":
        msg = "Command sent."
        fut = engine.submit(action())
        if fut:
            try:
                _, msg = fut.result(timeout=15)
            except Exception as e:
                msg = f"Error: {e or 'no answer in time'}"
    print(msg)
    input("\n[Enter] back to dashboard ...")
    curses.curs_set(0)
    return msg
