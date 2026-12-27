# meshchat

A terminal chat client for [MeshCore](https://meshcore.co.uk/) nodes. No web server, no Docker stack, no account system — just connect to your MeshCore Companion-Radio node (e.g. a Heltec V4) over WiFi or USB and chat with your mesh directly from the terminal.

![meshchat with channel list and chat (demo data)](docs/screenshot.png)

It talks to the node directly over the network (TCP) or USB-serial using the [`meshcore`](https://pypi.org/project/meshcore/) Python library — the same library a small helper agent (`bridge.py`) previously used to relay messages into a separate web chat. `meshchat` folds that same functionality straight into a single terminal app, so there's nothing else to run.

## Features

- **Automatic channel discovery** — on start, meshchat asks the node for every configured mesh channel and adds it to the UI automatically. No manual mapping needed, and a periodic rescan picks up channels added later without a restart.
- **Channel chat** — read and send messages on any discovered channel.
- **Direct messages** — every contact has a conversation of its own in the chat list, the latest first. Pick the recipient of a new one from a searchable list.
- **Contact list** — see recently active contacts with last-seen time and hop count, updated automatically as adverts come in, jump straight into a DM with one keypress, or remove a contact you no longer need (with confirmation).
- **Signal quality badges** — incoming messages show hop count (or "direct") whenever the firmware reports it, plus SNR/RSSI when available.
- **Send an advert** — announce your node to the mesh on demand, either zero-hop (direct neighbors only) or flood (network-wide), right from the settings view.
- **Create and delete channels** — add a new mesh channel on the fly (meshchat finds a free slot on the node automatically), optionally with your own 16-byte secret key (entered as 32 hex characters) instead of the auto-derived one, or remove a channel (with an explicit confirmation prompt, since it's not reversible without re-adding it). You can also reveal an existing channel's key at any time, e.g. to share it with someone else.
- **Add the real Public channel** — one keypress (`P`) adds MeshCore's actual world-shared `#Public` channel with its correct fixed key, distinct from a same-named "hashtag" channel (which would use a different, name-derived key and end up isolated from everyone else's Public channel).
- **Flood scope** — set the device's default flood scope (`MESHCORE_FLOOD_SCOPE` in `.env`, or live via the settings view) so repeaters with scope filtering enabled will actually forward your traffic instead of silently dropping it.
- **Delivery confirmation** — a direct message shows its status right behind the text: `…` while waiting, `✓` with route and round-trip time once the recipient's ACK arrives, `⚠` if there was no confirmation or sending failed. Channel messages have no such ACK (they're broadcasts), so instead there's a `T` hotkey to send a network trace and see which/how many repeaters currently answer for you.
- **@mention highlighting** — an incoming channel message that contains your device name (or an alias, see `MESHCORE_MENTION_NAMES` below) is highlighted in the chat, marked with a 🔔 in the channel list and in the header, and triggers a terminal bell — so you don't scroll past it in a busy channel. Client-side detection (plain whole-word, case-insensitive text search, with or without a leading `@`, ignoring the sender's name) since MeshCore's protocol has no structured mention concept.
- **Live device status** — node name, battery voltage with a rough percentage estimate, radio parameters (frequency/bandwidth/SF/CR), TX power, and known-contact count, refreshed automatically.
- **Device settings from the terminal** — rename the node, adjust TX power, or reboot it (with an explicit confirmation prompt) — all sent over the same connection.
- **Automatic reconnect** — a lost connection (USB unplugged, WiFi gone, node rebooted) is detected and rebuilt automatically with exponential backoff. Over the network a heartbeat notices a dead link within about 30 seconds. Press `r` to retry right away.
- **Command line of the node** — press `:` to run MeshCore's own CLI commands (firmware 1.18+). See [Command line](#command-line).
- **Message history** — messages survive a restart and are kept for 90 days in a local file. Unread messages are counted per chat, and a line marks where they start. See [Message history](#message-history).

Not included: a location/map view — not very useful in a terminal, so it was left out on purpose.

## Requirements

- A MeshCore node with **Companion-Radio firmware**:
  - **Network:** a build with WiFi. On the Heltec V4 the regular Bluetooth build includes WiFi since firmware 1.18; set the WiFi credentials in the MeshCore app.
  - **USB:** the separate USB build. The combined Bluetooth+WiFi builds do not offer the USB connection.
- Python 3.10+.
- For USB only: serial port access for the user running the tool. Usually:
  ```bash
  sudo usermod -aG dialout $USER
  ```
  (on Arch Linux the group is `uucp`; log out and back in for the change to take effect). `install.sh` does this for you.

## Installation

**Quick start on Linux and macOS:**

```bash
git clone https://github.com/oxinon/meshcore-terminal-chat.git meshchat
cd meshchat
./install.sh
```

Run it as your normal user, not with `sudo`. It asks for your password itself when it needs root rights. `install.sh` will:

1. install Python with `venv` and `pip` if it is missing, and a C compiler where there are no prebuilt Python packages (mainly 32-bit systems and Alpine)
2. on Linux, add your user to the group for serial ports, `dialout` or `uucp` (log out and back in afterwards)
3. set up a local `.venv` with `meshcore` and `python-dotenv`, and create `.env` from the example
4. **ask** whether to also install a `meshchat` command in `/usr/local/bin`, so you can start it from any folder. The app itself stays in the project folder.

It is safe to run again at any time, for example after an update or to repair a broken `.venv`.

| Option | Effect |
|---|---|
| `--launcher` / `--no-launcher` | Install the `meshchat` command, or don't, without asking |
| `--no-system` | No system packages, no group change |
| `--no-piwheels` | On 32-bit ARM, don't use prebuilt packages from [piwheels.org](https://www.piwheels.org/) |
| `--help` | Show all options |

**Supported systems:** everything with `apt`, `dnf`, `yum`, `pacman`, `zypper` or `apk`, and macOS with [Homebrew](https://brew.sh/). On other systems, install Python 3.10+ with `venv` and `pip` yourself first. The script needs `bash`; on Alpine, install it with `apk add bash`. If your distribution only has an older Python (e.g. RHEL 9 or openSUSE Leap 15), the script stops and says so; install a newer `python3` first.

**Manual install:**

```bash
git clone https://github.com/oxinon/meshcore-terminal-chat.git meshchat
cd meshchat
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
sudo usermod -aG dialout $USER   # Linux with USB only; on Arch the group is uucp. Log out/in afterwards
```

`curses` ships with the Python standard library on Linux and macOS. On Windows you'll additionally need `pip install windows-curses`.

## Configuration

Copy the example env file and adjust it:

```bash
cp .env.example .env
```

| Variable | Default | Description |
|---|---|---|
| `MESHCORE_CONNECTION` | *(auto)* | `tcp` or `serial`. If empty: `tcp` when `MESHCORE_TCP_HOST` is set, otherwise `serial` |
| `MESHCORE_TCP_HOST` | *(empty)* | IP address or hostname of the node |
| `MESHCORE_TCP_PORT` | `5000` | TCP port (fixed to 5000 in the official firmware) |
| `MESHCORE_SERIAL_PORT` | `/dev/ttyUSB0` | Serial device the node is connected to |
| `MESHCORE_BAUDRATE` | `115200` | Serial baud rate |
| `MESHCORE_MAX_CHANNEL_SCAN` | `0` | How many channel slots to scan; `0` = all slots the node has |
| `MESHCORE_RESCAN_MINUTES` | `10` | How often to re-scan for newly added channels |
| `MESHCORE_CONTACTS_ACTIVE_HOURS` | `24` | How far back "recently active" contacts are considered (`a` in the contacts view shows all) |
| `MESHCORE_CONTACTS_LIMIT` | `20` | Max contacts shown in the contact list |
| `MESHCORE_EXCLUDE_CHANNELS` | *(empty)* | Comma-separated channel names to hide, e.g. `Public` |
| `MESHCORE_MENTION_NAMES` | *(empty)* | Comma-separated extra names/nicknames that count as "you" for @mention highlighting, on top of your device's own name (always checked automatically). Whole-word, case-insensitive, with or without a leading `@`. |
| `MESHCORE_HISTORY_DAYS` | `90` | How many days messages are kept; `0` = no history |
| `MESHCORE_HISTORY_DMS` | `1` | `0` = do not save direct messages |
| `MESHCORE_HISTORY_FILE` | `~/.local/share/meshchat/history.db` | Where the history is stored |
| `MESHCORE_DM_BELL` | `1` | `0` = no terminal bell for new direct messages (mentions in channels always ring) |
| `MESHCORE_STATUS_INTERVAL_SEC` | `120` | How often the device status panel refreshes (at least every 15 seconds over the network) |
| `MESHCORE_REGION_NAME` | *(empty)* | Purely informational label shown in the settings view (e.g. `EU868`) — not used to derive radio parameters |
| `MESHCORE_REGION_FREQ` / `_BW` / `_SF` / `_CR` | *(empty)* | Optional radio parameters (frequency in MHz, bandwidth in kHz, spreading factor, coding rate) applied once at startup via `set_radio()`. **Only applied if all four are set** — otherwise the node's current radio config is left untouched. `meshcore` has no named "region" command; the presets in the official app (EU868, US915, ...) just call `set_radio()` with concrete numbers under the hood, so fill these in with values you already know are correct for your local mesh (e.g. read off the app's "Choose Preset" screen) rather than guessing. |
| `MESHCORE_FLOOD_SCOPE` | *(empty)* | Device-wide "default flood scope" applied once at startup via `set_default_flood_scope()` — the same setting as the MeshCore app's Experimental Settings → "Default Region Scope". **Without a matching scope, repeaters that have scope filtering enabled won't repeat your messages at all** (adverts, unscoped DMs/logins, unscoped channels) — see [hansemesh.de: Scopes einrichten](https://hansemesh.de/anleitungen/scopes-einrichten/) for a good explainer and a list of common scope names. Plain region name, e.g. `hansemesh` or `de-hh` — the leading `#` is added automatically if you leave it off. Leave empty for the old unscoped/classic flood behavior. Can also be changed live from the settings view (`s` key) without editing `.env`. |

### Network notes

- The node serves **one network client at a time**; a new client kicks out the previous one. If the MeshCore app runs in parallel, connect it over Bluetooth. When meshchat keeps getting kicked out, it says so and pauses for a minute.
- The connection has **no password and no encryption**. Only use it in a network you trust and never forward port 5000 to the internet.
- The node's IP address may change. Either assign it a fixed one in your router, or use its host name as `MESHCORE_TCP_HOST` if your router provides one (`getent hosts <IP>` shows it, e.g. `esp32s3-xxxxxx.lan`).

Find your serial port:

```bash
ls /dev/ttyUSB* /dev/ttyACM* 2>/dev/null
# or, to be sure which device just appeared:
dmesg -w   # then plug in the node and watch
```

## Usage

If you used `install.sh` and opted into the system-wide launcher:

```bash
meshchat
```

Otherwise, from the project folder:

```bash
./run.sh          # sets up/reuses the .venv, then starts meshchat
# or, with an already-activated venv:
python3 meshchat.py
```

The connection from `.env` can be overridden for a single run:

```bash
./run.sh --host 192.168.1.50
./run.sh --serial /dev/ttyACM0
```

### Controls — normal mode

| Key | Action |
|---|---|
| `↑` / `↓` | Select channel or conversation |
| `PgUp` / `PgDn` | Scroll the chat, further back through all saved messages. New messages do not move the view, they are counted in the title |
| `End` | Back to the latest message |
| `/` | Search all chats; `Enter` shows the selected result in its chat |
| `Enter` / `i` | Write a message to the selected channel or conversation (enters insert mode) |
| `m` | Write a direct message to a contact |
| `N` | Create a new channel — asks for a name, then optionally a 32-hex-character secret key (leave empty to auto-derive one from the name, "hashtag channel" style — see note below), then which channel **slot** to use (shows the currently free ones; leave empty to auto-pick the first free one) |
| `P` | Add a public channel — asks for a name (prefilled `Public`, editable), then the slot. Typing `Public` gets you MeshCore's one canonical, world-shared Public channel (fixed well-known key); any other name creates a new, separate public **topic** channel instead (key auto-derived from that name, like `#test`) — see note below |
| `R` | Resend the latest message marked with `⚠` in this chat. A direct message without confirmation may have arrived anyway, then the recipient gets it twice |
| `T` | Send a trace packet and report which/how many repeaters answered (see delivery confirmation note below) |
| `K` | Show the selected channel's secret key (e.g. to share it with someone) |
| `D` | Delete the selected channel, or the saved messages of the selected conversation (with confirmation) |
| `c` | Toggle the contacts view |
| `g` | Toggle the device status / settings view (firmware, WiFi, battery, radio) |
| `:` | Open the command line of the node |
| `r` | Context-dependent: rescan channels (chat view) / refresh contacts (contacts view) / reboot the node (settings view) |
| `q` | Quit |

In the **contacts view**, pressing `Enter` on a selected contact jumps straight into a DM to them; `D` removes the selected contact (with a confirmation prompt), and `a` toggles between recently active and all contacts.

> **Note on channel keys — several things that all *look* similar:**
> - **The one real Public channel** uses a single, fixed 16-byte key (`8b3387e9c5cdea6ac9e5edbaa115cd72`) baked into every MeshCore app/node. Press **`P`** and type (or just accept the prefilled) `Public` to add it — this is the only way to actually reach the same public channel everyone else's app has out of the box. There should only ever be one of these; meshchat blocks a second one.
> - **Other public "topic" channels** (e.g. `#test`, or anything you type via `P` that isn't `Public`) get a key derived from their own name (`sha256(name)[:16]`). This is the same thing whether you use `P` or `N` with an empty key field — MeshCore calls these "hashtag channels". They're topic-based public channels, not the same channel as the real Public one, and not actually private either: anyone who knows or guesses the exact name can derive the same key and read along.
> - **Genuinely private channels**: meshchat itself never generates a random key for you — leaving the key field empty in the `N` flow always falls back to the name-derived key above, whether or not the name starts with `#`. For an actually private channel, supply your own 32-hex-character key (e.g. from a password manager or `openssl rand -hex 16`) **and** use a name without a leading `#` — a `#`-prefixed name always ignores a custom key in favor of the name-derived one.

In the **settings view**: `n` renames the device, `t` sets TX power, `a` sends a zero-hop advert, `A` (shift) sends a flood advert, `s` sets the device's default flood scope (see `MESHCORE_FLOOD_SCOPE` below — needed for repeaters to actually forward your traffic), `r` reboots it (with an explicit y/N confirmation, since that one's destructive).

> **Note on delivery confirmation:** Direct messages (DMs) get a real per-message delivery confirmation — meshchat waits in the background for the recipient's ACK and marks the message with e.g. `✓ 2 repeater(s), 840ms` once it arrives, or `⚠ no confirmation` if it doesn't. **Channel/group messages have no equivalent** — they're plain flood broadcasts with nobody specific to ACK them back, same as in the official app; they are only marked (`⚠`) if the node could not send them. The closest thing MeshCore offers there is a network trace: press `T` to send a trace packet and see which repeaters currently answer for you (with signal quality per hop) — it's a general "who's currently relaying for me" check, not a per-chat-message receipt, but it's the same underlying mechanism the official app's "Repeater Trace" / route diagnostics use.

### Insert mode

Typing is kept in a separate mode so single letters never collide with hotkeys:

| Key | Action |
|---|---|
| `Enter` | Send / confirm (messages over the length limit are not sent; the counter below the input shows the bytes used) |
| `Esc` | Cancel |
| `←` / `→` / `Home` / `End` | Move the cursor |
| `Backspace` / `Del` | Delete a character |
| `Ctrl-U` / `Ctrl-W` | Delete up to the start / the previous word |
| `↑` / `↓` | Choose the recipient of a direct message; type to search |

## Command line

`:` opens the command line of the connected node; `Esc` leaves it. It needs firmware 1.18 or later and works over the network and USB. `help` shows the most useful commands, the [MeshCore documentation](https://docs.meshcore.io/companion_cli/) lists all of them.

- `↑` / `↓` bring back earlier commands, `PgUp` / `PgDn` scroll the output.
- Commands that can cut you off ask for confirmation first: `reboot`, `poweroff`, `set wifi.…`, `set radio`, `set freq`.
- Commands and answers are never saved. A WiFi password or PIN you set is masked in the output; `get wifi.pwd` shows it in plain text.

## Message history

Channel and direct messages are stored in `~/.local/share/meshchat/history.db` and removed after 90 days (`MESHCORE_HISTORY_DAYS`).

- The file is **not encrypted**. Only your user account can read it, but so can anyone with access to that account, the disk or a backup.
- Deleting a channel (`D`) also deletes its saved history. In a conversation, `D` deletes only the messages, the contact stays.
- Earlier versions kept all direct messages in one common chat. They are moved to their conversations at the first start; the previous state is kept as `history.db.before-dm-split` and removed after `MESHCORE_HISTORY_DAYS`. Messages you delete in meshchat stay in that copy, so delete the file yourself if you do not want to keep it.
- Turning the history off does not remove what is already stored. To erase everything, quit meshchat and delete the file, as well as `history.db.before-dm-split` if it exists.
- Messages the node buffered while meshchat was closed show the time they were sent, as long as the sender's clock is plausible.

## How it works

`meshchat` runs the `meshcore` async client on its own event loop in a background thread — connecting, subscribing to events, discovering channels, refreshing contacts, and polling device status. The curses UI in the main thread only ever reads a thread-safe snapshot of that state and hands user actions (send message, rename device, reboot, ...) back to the background loop via `asyncio.run_coroutine_threadsafe`, so the interface never blocks on network or serial I/O.

| File | Purpose |
|---|---|
| `meshchat.py` | Start, command-line options, logging |
| `config.py` | Settings from `.env` |
| `engine.py` | Connection to the node, all actions on it |
| `ui.py` | Screen and keys |
| `chatview.py` | Message list: layout, scrolling, paging through the history |
| `logic.py` | Rules shared by both: message limits, contact selection, risky commands |
| `history.py` | Saved messages (SQLite) |
| `textutil.py` | Text width, wrapping, input line |

`run.sh` installs the dependencies once and again whenever `requirements.txt` changes, so starting needs no internet access.

Tests run against a simulated node, no hardware needed:

```bash
.venv/bin/python -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
