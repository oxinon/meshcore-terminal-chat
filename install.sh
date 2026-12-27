#!/usr/bin/env bash
# install.sh — one-shot setup for meshchat on Linux and macOS.
#
# Supported package managers: apt, dnf, yum, pacman, zypper, apk, brew.
# Anything else works too, as long as python3 (with venv + pip) and, if
# needed, a C compiler are already installed.
#
# What it does:
#   1. installs missing system packages (only if something is missing)
#   2. adds the user to the serial port group (dialout / uucp)
#   3. creates the local .venv via run.sh --setup-only
#   4. optionally installs a system-wide `meshchat` command
#
# Usage: ./install.sh [options]      (see --help)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

VENV_DIR="$SCRIPT_DIR/.venv"
LAUNCHER_PATH="/usr/local/bin/meshchat"
MIN_PY_MINOR=10     # Python 3.10, required by the meshcore package

say()  { printf '[install.sh] %s\n' "$*"; }
more() { printf '             %s\n' "$*"; }
die()  { say "ERROR: $1" >&2; shift; for l in "$@"; do more "$l" >&2; done; exit 1; }

usage() {
    cat << 'EOF'
Usage: ./install.sh [options]

  --launcher      install the system-wide 'meshchat' command without asking
  --no-launcher   don't install it and don't ask
  --no-system     don't install system packages or change groups (no sudo)
  --no-piwheels   don't use piwheels.org for prebuilt packages on 32-bit ARM
  -h, --help      show this help
EOF
}

LAUNCHER=ask
USE_SYSTEM=1
USE_PIWHEELS=1
while [ $# -gt 0 ]; do
    case "$1" in
        --launcher)    LAUNCHER=yes ;;
        --no-launcher) LAUNCHER=no ;;
        --no-system)   USE_SYSTEM=0 ;;
        --no-piwheels) USE_PIWHEELS=0 ;;
        -h|--help)     usage; exit 0 ;;
        *)             usage >&2; die "Unknown option: $1" ;;
    esac
    shift
done

echo "=== meshchat install ==="
echo

# ── 0. Sanity checks + detection ────────────────────────────────────
if [ "$(id -u)" -eq 0 ]; then
    die "Please don't run this as root / with sudo directly." \
        "Run it as your normal user - it asks for your password itself" \
        "whenever it actually needs it."
fi

if [ ! -f meshchat.py ] || [ ! -f run.sh ]; then
    die "meshchat.py / run.sh not found in $SCRIPT_DIR." \
        "install.sh has to be inside the meshchat project folder."
fi

OS="$(uname -s)"
ARCH="$(uname -m)"
USER_NAME="$(id -un)"

PM=none
if [ "$OS" = "Darwin" ]; then
    if command -v brew >/dev/null 2>&1; then PM=brew; fi
else
    for c in apt-get dnf yum pacman zypper apk; do
        if command -v "$c" >/dev/null 2>&1; then PM="$c"; break; fi
    done
fi
say "System: $OS $ARCH, package manager: $PM"

as_root() {
    if command -v sudo >/dev/null 2>&1; then sudo "$@"
    elif command -v doas >/dev/null 2>&1; then doas "$@"
    else die "Need root rights for: $*" "but neither sudo nor doas is installed."
    fi
}

# ── Helpers: what is already there? ─────────────────────────────────
# Some distributions ship parts of the standard library separately, e.g.
# venv (Debian) or curses (openSUSE).
have_python() { python3 -c 'import venv, ensurepip, curses, sqlite3' >/dev/null 2>&1; }
new_enough()  { python3 -c "import sys; sys.exit(sys.version_info < (3, $MIN_PY_MINOR))"; }

have_build_tools() {
    # Really compile and link something: a compiler without the libc
    # headers is a common half-installed state.
    local tmp rc=0
    command -v cc >/dev/null 2>&1 || return 1
    tmp="$(mktemp -d)"
    printf '#include <stdio.h>\nint main(void){return 0;}\n' > "$tmp/t.c"
    cc "$tmp/t.c" -o "$tmp/t" >/dev/null 2>&1 || rc=1
    rm -rf "$tmp"
    [ "$rc" -eq 0 ] || return 1
    python3 -c 'import os, sys, sysconfig
p = os.path.join(sysconfig.get_paths()["include"], "Python.h")
sys.exit(not os.path.exists(p))' >/dev/null 2>&1
}

install_python() {
    case "$PM" in
        apt-get) as_root apt-get update -qq
                 as_root apt-get install -y python3 python3-venv python3-pip ;;
        dnf|yum) as_root "$PM" install -y python3 python3-pip ;;
        pacman)  as_root pacman -S --needed --noconfirm python python-pip ;;
        zypper)  as_root zypper --non-interactive install python3 python3-pip python3-curses ;;
        apk)     as_root apk add python3 py3-pip ;;
        brew)    brew install python ;;
        *)       return 1 ;;
    esac
}

install_build_tools() {
    case "$PM" in
        apt-get) as_root apt-get update -qq
                 as_root apt-get install -y build-essential python3-dev libffi-dev ;;
        dnf|yum) as_root "$PM" install -y gcc gcc-c++ make python3-devel libffi-devel ;;
        pacman)  as_root pacman -S --needed --noconfirm base-devel libffi ;;
        zypper)  as_root zypper --non-interactive install gcc gcc-c++ make python3-devel libffi-devel ;;
        apk)     as_root apk add build-base python3-dev libffi-dev linux-headers ;;
        brew)    say "Please run 'xcode-select --install', then start install.sh again."
                 return 1 ;;
        *)       return 1 ;;
    esac
}

# ── 1. System packages ──────────────────────────────────────────────
if have_python; then
    say "python3 with venv + pip is already installed."
elif [ "$USE_SYSTEM" -eq 1 ]; then
    say "Installing python3, venv and pip (may ask for your password) …"
    install_python || die "Could not install Python automatically." \
        "Install python3 with venv and pip manually, then run install.sh again."
    hash -r
    have_python || die "python3 is still incomplete: it needs the modules venv, ensurepip, curses" \
        "and sqlite3. Install the packages for them, then run install.sh again."
else
    die "python3 with venv, pip, curses and sqlite3 is missing (and --no-system was given)."
fi

# macOS: Apple's own python3 is too old, Homebrew has a current one.
if ! new_enough && [ "$PM" = brew ] && [ "$USE_SYSTEM" -eq 1 ]; then
    say "$(python3 --version) is too old - installing a newer one with Homebrew …"
    install_python || die "Could not install Python with Homebrew."
    hash -r
fi

new_enough ||
    die "Python 3.$MIN_PY_MINOR or newer is required, found: $(python3 --version)." \
        "Upgrade your distribution or install a newer python3."

# 64-bit kernel with 32-bit userland (common on ARM boards)
if [ "$(python3 -c 'import struct; print(struct.calcsize("P") * 8)')" = 32 ]; then
    case "$ARCH" in aarch64|arm64|armv8*) ARCH=armv7l ;; x86_64) ARCH=i686 ;; esac
fi
MUSL=0
if ls /lib/ld-musl-* >/dev/null 2>&1; then MUSL=1; fi

# PyPI has prebuilt packages for the common 64-bit platforms. Everywhere
# else pip has to compile (e.g. pycryptodome), so get a compiler first.
case "$ARCH" in
    x86_64|aarch64|arm64) NEED_BUILD="$MUSL" ;;
    *)                    NEED_BUILD=1 ;;
esac

if [ "$NEED_BUILD" -eq 1 ]; then
    if have_build_tools; then
        say "C compiler and Python headers are already installed."
    elif [ "$USE_SYSTEM" -eq 1 ]; then
        say "$ARCH: some packages may need compiling - installing build tools …"
        install_build_tools || say "WARNING: could not install build tools, trying without."
    else
        say "WARNING: no working C compiler found, the next step may fail."
    fi
fi

# 32-bit ARM: piwheels.org offers prebuilt packages (built for Raspberry
# Pi OS, usually fine on other Debian-based ARM boards).
case "$ARCH" in
    armv6l|armv7l|armv8l)
        if [ "$USE_PIWHEELS" -eq 1 ] && [ "$PM" = "apt-get" ] && [ -z "${PIP_EXTRA_INDEX_URL:-}" ]; then
            say "32-bit ARM: also using prebuilt packages from piwheels.org."
            export PIP_EXTRA_INDEX_URL="https://www.piwheels.org/simple"
            export PIP_PREFER_BINARY=1
        fi ;;
esac

# ── 2. Serial port group (dialout, or uucp on Arch) ─────────────────
NEED_RELOGIN=0
SERIAL_GROUP=""
if [ "$OS" = "Linux" ]; then
    for g in dialout uucp; do
        if grep -q "^$g:" /etc/group; then SERIAL_GROUP="$g"; break; fi
    done
    if [ -z "$SERIAL_GROUP" ]; then
        say "No dialout/uucp group found - skipping serial port setup."
    elif [[ " $(id -nG "$USER_NAME") " == *" $SERIAL_GROUP "* ]]; then
        say "$USER_NAME is already in the '$SERIAL_GROUP' group."
    elif [ "$USE_SYSTEM" -eq 0 ]; then
        say "Note: $USER_NAME is not in the '$SERIAL_GROUP' group (needed for USB)."
    else
        say "Adding $USER_NAME to the '$SERIAL_GROUP' group (serial port access) …"
        if command -v usermod >/dev/null 2>&1; then
            as_root usermod -aG "$SERIAL_GROUP" "$USER_NAME"
        else
            as_root addgroup "$USER_NAME" "$SERIAL_GROUP"
        fi
        NEED_RELOGIN=1
    fi
fi

# ── 3. Local .venv + Python dependencies (delegated to run.sh) ──────
# run.sh only notices a missing python3, not a half-created .venv
# (no activate script or no pip), so clean that up here.
if [ -d "$VENV_DIR" ]; then
    if [ ! -f "$VENV_DIR/bin/activate" ] ||
       ! "$VENV_DIR/bin/python3" -m pip --version >/dev/null 2>&1; then
        say "Existing .venv is incomplete - recreating it …"
        rm -rf "$VENV_DIR"
    fi
fi

chmod +x run.sh
say "Setting up .venv + Python dependencies …"
if [ "$NEED_BUILD" -eq 1 ]; then
    more "(can take several minutes without output if packages are compiled)"
fi
if ! ./run.sh --setup-only; then
    # Prebuilt packages can be missing on 64-bit too: retry once with a compiler.
    if [ "$USE_SYSTEM" -eq 1 ] && ! have_build_tools; then
        say "That failed and there is no working C compiler - installing one …"
        install_build_tools || die "Could not install build tools."
        ./run.sh --setup-only || die "Installing the Python dependencies failed (see above)."
    else
        die "Installing the Python dependencies failed (see above)."
    fi
fi

# ── 4. Optional: system-wide launcher command ───────────────────────
if [ "$LAUNCHER" = ask ]; then
    LAUNCHER=no
    if [ -t 0 ]; then
        echo
        read -rp "[install.sh] Also install a system-wide 'meshchat' command? [y/N] " REPLY || REPLY=""
        case "$REPLY" in [YyJj]*) LAUNCHER=yes ;; esac
    fi
fi

START_CMD="$SCRIPT_DIR/run.sh"
if [ "$LAUNCHER" = yes ]; then
    say "Installing $LAUNCHER_PATH (needs root rights) …"
    TMP_LAUNCHER="$(mktemp)"
    {
        echo '#!/usr/bin/env bash'
        echo "# Auto-generated by meshchat's install.sh"
        printf 'exec %q "$@"\n' "$SCRIPT_DIR/run.sh"
    } > "$TMP_LAUNCHER"
    as_root mkdir -p "$(dirname "$LAUNCHER_PATH")"
    as_root cp "$TMP_LAUNCHER" "$LAUNCHER_PATH"
    as_root chmod 755 "$LAUNCHER_PATH"
    rm -f "$TMP_LAUNCHER"
    START_CMD="meshchat"
fi

# ── 5. Summary ──────────────────────────────────────────────────────
echo
echo "=== Done ==="
if [ "$NEED_RELOGIN" -eq 1 ]; then
    echo "- You were just added to the '$SERIAL_GROUP' group. Log out and back in"
    echo "  before connecting via USB, otherwise you'll get a permission error."
fi
echo "- Check/edit .env (MESHCORE_TCP_HOST for WiFi or MESHCORE_SERIAL_PORT for USB):"
echo "  $SCRIPT_DIR/.env"
echo "- Start with: $START_CMD"
