#!/usr/bin/env bash
# Backup original BlueZ/WirePlumber/headless settings on lucaone (Ubuntu 24.04)
# and apply the changes required for headless Bluetooth A2DP Audio Sink operation.
#
# Run as your normal user (it invokes sudo only for system-level steps):
#   ./setup.sh
#   ./setup.sh --dry-run
#   ./setup.sh --reset
#   ./setup.sh --restore ~/.local/state/bluestreamer/backups/<timestamp>

set -euo pipefail

ORIG_ARGS=("$@")
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$PWD}")" && pwd)"
LOG_FILE="${LOG_FILE:-$SCRIPT_DIR/setup.log}"
MAIN_CONF="${MAIN_CONF:-/etc/bluetooth/main.conf}"
BT_DROPIN_DIR="${BT_DROPIN_DIR:-/etc/systemd/system/bluetooth.service.d}"
BT_DROPIN_FILE="$BT_DROPIN_DIR/no-hostname-plugin.conf"
EXPECTED_CLASS="0x240414"
FAST_CONNECTABLE="true"
BT_NAME=""
DRY_RUN=0
DO_RESET=0
SKIP_AUDIO_GROUP=0
SKIP_INSTALL=0
SKIP_SERVICE=0
RESTORE_DIR=""
BACKUP_ROOT=""
TARGET_USER=""

usage() {
    cat <<'EOF'
Usage: setup.sh [OPTIONS]

Back up original settings and configure lucaone (Ubuntu 24.04) for headless
Bluetooth A2DP Audio Sink operation:
  1. Set Class = 0x240414, FastConnectable = true, and Name = <hostname> under
     [General] in /etc/bluetooth/main.conf.
  2. Disable BlueZ's hostname plugin via
     /etc/systemd/system/bluetooth.service.d/no-hostname-plugin.conf so
     systemd-hostnamed (Chassis: desktop) doesn't override Class back to
     Desktop workstation (0x0104), then reload systemd and restart bluetooth.
  3. Enable systemd user lingering (loginctl enable-linger <user>).
  4. Disable WirePlumber 0.4.x logind seat monitoring via
     ~/.config/wireplumber/bluetooth.lua.d/51-bluez-config.lua, then restart
     wireplumber.
  5. Add <user> to the 'audio' group for headless /dev/snd playback
     (skip with --skip-audio-group).
  6. Install bluestreamer via 'uv tool install --editable .' (skip with --skip-install).
  7. Create ~/.config/bluestreamer/config.toml if missing (never overwrites).
  8. Install & enable ~/.config/systemd/user/bluestreamer.service running
     'bluestreamer stream --wait' (skip with --skip-service).

Options:
  --dry-run             Show backups, diffs, and commands without modifying anything.
  --skip-audio-group    Do not add the user to the 'audio' group.
  --skip-install        Do not run 'uv tool install --editable'.
  --skip-service        Do not install/enable the systemd --user streaming service.
  --class HEX           Bluetooth device class (default: 0x240414, Loudspeaker).
  --name NAME           Advertised Bluetooth adapter name (default: short hostname).
  --user NAME           Target user (default: $SUDO_USER if set, else current user).
  --backup-dir PATH     Directory to store the backup (default: ~/.local/state/bluestreamer/backups/<UTC>).
  --log-file PATH       Append run output to PATH (default: ./setup.log next to setup.sh).
  --reset               Switch Bluetooth device class back to Desktop workstation
                        (removes the no-hostname-plugin drop-in and comments out
                        Class in main.conf, then restarts bluetooth).
  --restore PATH        Restore settings from a previous backup directory.
  -h, --help            Show this help message.
EOF
}

die() { printf 'Error: %s\n' "$1" >&2; exit 1; }
info() { printf '==> %s\n' "$1"; }
note() { printf '    %s\n' "$1"; }

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        --skip-audio-group)
            SKIP_AUDIO_GROUP=1
            shift
            ;;
        --skip-install)
            SKIP_INSTALL=1
            shift
            ;;
        --skip-service)
            SKIP_SERVICE=1
            shift
            ;;
        --class)
            [[ $# -ge 2 ]] || die "--class requires a value"
            EXPECTED_CLASS="$2"
            shift 2
            ;;
        --name)
            [[ $# -ge 2 ]] || die "--name requires a value"
            BT_NAME="$2"
            shift 2
            ;;
        --user)
            [[ $# -ge 2 ]] || die "--user requires a value"
            TARGET_USER="$2"
            shift 2
            ;;
        --backup-dir)
            [[ $# -ge 2 ]] || die "--backup-dir requires a value"
            BACKUP_ROOT="$2"
            shift 2
            ;;
        --log-file)
            [[ $# -ge 2 ]] || die "--log-file requires a value"
            LOG_FILE="$2"
            shift 2
            ;;
        --restore)
            [[ $# -ge 2 ]] || die "--restore requires a value"
            RESTORE_DIR="$2"
            shift 2
            ;;
        --reset)
            DO_RESET=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            die "Unknown option: $1 (see --help)"
            ;;
    esac
done

# Start appending all stdout/stderr to the log file (after --help parsing)
mkdir -p "$(dirname "$LOG_FILE")"
exec > >(tee -a "$LOG_FILE") 2>&1

TMP_CONF=""
TMP_DROPIN=""
cleanup() {
    local rc=$?
    [[ -n "$TMP_CONF" ]] && rm -f "$TMP_CONF"
    [[ -n "$TMP_DROPIN" ]] && rm -f "$TMP_DROPIN"
    printf '===== %s | END (exit %d) =====\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$rc"
}
trap cleanup EXIT

printf '\n===== %s | START | user=%s | args=%s =====\n' \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$(id -un)" "${ORIG_ARGS[*]:-<none>}"
note "Logging to $LOG_FILE"

# Validate class hex format
EXPECTED_CLASS="$(python3 -c '
import sys
raw = sys.argv[1]
try:
    val = int(raw, 0)
except ValueError:
    raise SystemExit(1)
if not (0 <= val <= 0xFFFFFF):
    raise SystemExit(1)
print(f"0x{val:06x}")
' "$EXPECTED_CLASS")" || die "Invalid Bluetooth device class (expected 24-bit hex like 0x240414)"

# Determine target user safely (never silently target root via sudo)
if [[ -z "$TARGET_USER" ]]; then
    if [[ -n "${SUDO_USER:-}" && "${SUDO_USER}" != "root" ]]; then
        TARGET_USER="$SUDO_USER"
    else
        TARGET_USER="$(id -un)"
    fi
fi
if [[ "$TARGET_USER" == "root" ]]; then
    die "Refusing to target 'root'; run as your normal user or pass --user <name>."
fi

TARGET_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6 || true)"
if [[ -z "$TARGET_HOME" || ! -d "$TARGET_HOME" ]]; then
    TARGET_HOME="$(python3 -c 'import pwd, sys; print(pwd.getpwnam(sys.argv[1]).pw_dir)' "$TARGET_USER" 2>/dev/null || true)"
fi
[[ -n "$TARGET_HOME" && -d "$TARGET_HOME" ]] || die "Could not resolve home directory for user '$TARGET_USER'."

if [[ -z "$BT_NAME" ]]; then
    BT_NAME="$(hostname -s 2>/dev/null || hostname)"
fi

WP_DIR="$TARGET_HOME/.config/wireplumber/bluetooth.lua.d"
WP_FILE="$WP_DIR/51-bluez-config.lua"
CFG_DIR="$TARGET_HOME/.config/bluestreamer"
CFG_FILE="$CFG_DIR/config.toml"
SERVICE_DIR="$TARGET_HOME/.config/systemd/user"
SERVICE_FILE="$SERVICE_DIR/bluestreamer.service"

as_root() {
    if [[ "$DRY_RUN" -eq 1 ]]; then
        printf '    [dry-run] %s\n' "$*"
        return 0
    fi
    if [[ "$EUID" -eq 0 ]]; then
        "$@"
    else
        sudo "$@"
    fi
}

as_user_systemctl() {
    if [[ "$DRY_RUN" -eq 1 ]]; then
        printf '    [dry-run] systemctl --user %s\n' "$*"
        return 0
    fi
    if [[ "$(id -un)" == "$TARGET_USER" ]]; then
        systemctl --user "$@"
    else
        local uid
        uid="$(id -u "$TARGET_USER")"
        sudo -u "$TARGET_USER" XDG_RUNTIME_DIR="/run/user/$uid" systemctl --user "$@"
    fi
}

print_live_class() {
    if [[ "$DRY_RUN" -eq 1 ]]; then
        return 0
    fi
    if command -v hciconfig >/dev/null 2>&1; then
        hciconfig -a 2>/dev/null | grep -E 'Class:|Device Class:' | sed 's/^[[:space:]]*/    /' || true
    elif command -v bluetoothctl >/dev/null 2>&1; then
        bluetoothctl show 2>/dev/null | grep -E 'Class:' | sed 's/^[[:space:]]*/    /' || true
    fi
}

run_reset() {
    command -v python3 >/dev/null 2>&1 || die "python3 is required."
    [[ -r "$MAIN_CONF" ]] || die "Cannot read $MAIN_CONF."

    info "Resetting Bluetooth device class back to Desktop workstation"
    local changed=0

    # 1. Remove systemd drop-in disabling BlueZ's hostname plugin
    if [[ -f "$BT_DROPIN_FILE" ]]; then
        info "Removing $BT_DROPIN_FILE"
        as_root rm -f "$BT_DROPIN_FILE"
        if [[ -d "$BT_DROPIN_DIR" ]]; then
            if [[ "$DRY_RUN" -eq 1 ]]; then
                note "[dry-run] rmdir --ignore-fail-on-non-empty $BT_DROPIN_DIR"
            else
                as_root rmdir --ignore-fail-on-non-empty "$BT_DROPIN_DIR" 2>/dev/null || true
            fi
        fi
        changed=1
    else
        note "$BT_DROPIN_FILE does not exist (already removed)."
    fi

    # 2. Comment out active Class = ... and Name = ... under [General] in main.conf
    info "Commenting out Class and Name under [General] in $MAIN_CONF"
    TMP_CONF="$(mktemp)"
    python3 - "$MAIN_CONF" "$TMP_CONF" <<'PY'
import re
import sys
from pathlib import Path

src_path, dst_path = sys.argv[1:3]
lines = Path(src_path).read_text(encoding="utf-8").splitlines(keepends=True)

section_re = re.compile(r"^\s*\[([^\]]+)\]\s*$")
active_key_re = re.compile(r"^(\s*)((?:Class|Name)\s*=.*)(\r?\n)?$", re.IGNORECASE)

in_general = False
new_lines = []
for line in lines:
    m_sec = section_re.match(line)
    if m_sec:
        in_general = m_sec.group(1).strip().lower() == "general"
        new_lines.append(line)
        continue
    if in_general:
        m_key = active_key_re.match(line)
        if m_key:
            nl = m_key.group(3) or "\n"
            new_lines.append(f"{m_key.group(1)}#{m_key.group(2)}{nl}")
            continue
    new_lines.append(line)

Path(dst_path).write_text("".join(new_lines), encoding="utf-8")
PY

    if diff -u "$MAIN_CONF" "$TMP_CONF" > /dev/null 2>&1; then
        note "No active Class setting under [General] in $MAIN_CONF."
    else
        diff -u "$MAIN_CONF" "$TMP_CONF" || true
        if [[ "$DRY_RUN" -eq 1 ]]; then
            note "[dry-run] install updated $MAIN_CONF"
        else
            as_root cp "$TMP_CONF" "$MAIN_CONF"
        fi
        changed=1
    fi

    # 3. Reload systemd and restart BlueZ so hostname plugin sets Desktop workstation
    if [[ "$changed" -eq 1 ]]; then
        info "Reloading systemd and restarting bluetooth.service"
        as_root systemctl daemon-reload
        as_root systemctl restart bluetooth
    else
        note "Nothing changed; bluetooth.service was not restarted."
    fi

    info "Current Bluetooth class:"
    print_live_class
    printf '\n'
    note "Note: Linger, WirePlumber override, FastConnectable, and 'audio' group were left unchanged."
    note "To revert everything, use: $0 --restore <backup-dir>"
}

run_restore() {
    local bdir="$1"
    local manifest="$bdir/state.env"
    [[ -d "$bdir" ]] || die "Backup directory not found: $bdir"
    [[ -r "$manifest" ]] || die "Backup manifest not found: $manifest"

    local orig_user="" orig_main_conf="" orig_wp_file="" wp_existed="" linger_was="" audio_was=""
    local orig_dropin_file="" dropin_existed="" orig_service_file="" service_existed="" service_was_enabled=""
    while IFS='=' read -r key val; do
        case "$key" in
            TARGET_USER)         orig_user="$val" ;;
            MAIN_CONF)           orig_main_conf="$val" ;;
            WP_FILE)             orig_wp_file="$val" ;;
            WP_FILE_EXISTED)     wp_existed="$val" ;;
            BT_DROPIN_FILE)      orig_dropin_file="$val" ;;
            BT_DROPIN_EXISTED)   dropin_existed="$val" ;;
            SERVICE_FILE)        orig_service_file="$val" ;;
            SERVICE_EXISTED)     service_existed="$val" ;;
            SERVICE_WAS_ENABLED) service_was_enabled="$val" ;;
            LINGER_WAS)          linger_was="$val" ;;
            AUDIO_GROUP_WAS)     audio_was="$val" ;;
        esac
    done < "$manifest"

    [[ -n "$orig_user" ]] || orig_user="$TARGET_USER"
    [[ -n "$orig_main_conf" ]] || orig_main_conf="$MAIN_CONF"
    [[ -n "$orig_wp_file" ]] || orig_wp_file="$WP_FILE"
    [[ -n "$orig_dropin_file" ]] || orig_dropin_file="$BT_DROPIN_FILE"
    [[ -n "$orig_service_file" ]] || orig_service_file="$SERVICE_FILE"

    info "Restoring settings from $bdir (user: $orig_user)"

    local bt_changed=0
    if [[ -f "$bdir/main.conf.bak" ]]; then
        info "Restoring $orig_main_conf"
        as_root cp "$bdir/main.conf.bak" "$orig_main_conf"
        bt_changed=1
    else
        note "No main.conf.bak found; skipping $orig_main_conf"
    fi

    if [[ "$dropin_existed" == "yes" && -f "$bdir/no-hostname-plugin.conf.bak" ]]; then
        info "Restoring $orig_dropin_file"
        as_root mkdir -p "$(dirname "$orig_dropin_file")"
        as_root cp "$bdir/no-hostname-plugin.conf.bak" "$orig_dropin_file"
        as_root systemctl daemon-reload
        bt_changed=1
    elif [[ "$dropin_existed" == "no" ]]; then
        info "Removing $orig_dropin_file (did not exist before setup)"
        as_root rm -f "$orig_dropin_file"
        as_root systemctl daemon-reload
        bt_changed=1
    fi

    if [[ "$bt_changed" -eq 1 ]]; then
        as_root systemctl restart bluetooth
    fi

    if [[ "$wp_existed" == "yes" && -f "$bdir/$(basename "$orig_wp_file").bak" ]]; then
        info "Restoring $orig_wp_file"
        if [[ "$DRY_RUN" -eq 1 ]]; then
            note "[dry-run] cp -p $bdir/$(basename "$orig_wp_file").bak $orig_wp_file"
        else
            mkdir -p "$(dirname "$orig_wp_file")"
            cp -p "$bdir/$(basename "$orig_wp_file").bak" "$orig_wp_file"
        fi
        as_user_systemctl restart wireplumber
    elif [[ "$wp_existed" == "no" ]]; then
        info "Removing $orig_wp_file (did not exist before setup)"
        if [[ "$DRY_RUN" -eq 1 ]]; then
            note "[dry-run] rm -f $orig_wp_file"
        else
            rm -f "$orig_wp_file"
        fi
        as_user_systemctl restart wireplumber
    fi

    if [[ "$linger_was" == "no" ]]; then
        info "Disabling lingering for $orig_user"
        as_root loginctl disable-linger "$orig_user"
    elif [[ "$linger_was" == "yes" ]]; then
        note "Leaving lingering enabled for $orig_user (was already yes)"
    fi

    if [[ "$service_existed" == "yes" && -f "$bdir/bluestreamer.service.bak" ]]; then
        info "Restoring $orig_service_file"
        if [[ "$DRY_RUN" -eq 1 ]]; then
            note "[dry-run] cp -p $bdir/bluestreamer.service.bak $orig_service_file"
        else
            mkdir -p "$(dirname "$orig_service_file")"
            cp -p "$bdir/bluestreamer.service.bak" "$orig_service_file"
        fi
        as_user_systemctl daemon-reload
        if [[ "$service_was_enabled" == "yes" ]]; then
            as_user_systemctl enable --now bluestreamer.service
        fi
    elif [[ "$service_existed" == "no" ]]; then
        info "Removing $orig_service_file (did not exist before setup)"
        as_user_systemctl disable --now bluestreamer.service || true
        if [[ "$DRY_RUN" -eq 1 ]]; then
            note "[dry-run] rm -f $orig_service_file"
        else
            rm -f "$orig_service_file"
        fi
        as_user_systemctl daemon-reload
    fi

    if [[ "$audio_was" == "no" ]]; then
        info "Removing $orig_user from 'audio' group"
        as_root gpasswd -d "$orig_user" audio
    elif [[ "$audio_was" == "yes" ]]; then
        note "Leaving $orig_user in 'audio' group (was already a member)"
    fi

    info "Restore complete."
}

if [[ -n "$RESTORE_DIR" && "$DO_RESET" -eq 1 ]]; then
    die "Cannot combine --reset and --restore."
fi

if [[ "$DO_RESET" -eq 1 ]]; then
    run_reset
    exit 0
fi

if [[ -n "$RESTORE_DIR" ]]; then
    run_restore "$RESTORE_DIR"
    exit 0
fi

# Verify prerequisites
command -v python3 >/dev/null 2>&1 || die "python3 is required."
[[ -r "$MAIN_CONF" ]] || die "Cannot read $MAIN_CONF."

if command -v wireplumber >/dev/null 2>&1; then
    WP_VER="$(wireplumber --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -n1 || true)"
else
    WP_VER=""
fi

if [[ -n "$WP_VER" && "$WP_VER" != 0.4.* ]]; then
    WP_MODE="0.5"
    WP_DIR="$TARGET_HOME/.config/wireplumber/wireplumber.conf.d"
    WP_FILE="$WP_DIR/51-bluez-config.conf"
    WP_BACKUP_NAME="51-bluez-config.conf.bak"
    WP_CONTENT='wireplumber.profiles = {
  main = {
    monitor.bluez.seat-monitoring = disabled
  }
}
'
else
    WP_MODE="0.4"
    WP_DIR="$TARGET_HOME/.config/wireplumber/bluetooth.lua.d"
    WP_FILE="$WP_DIR/51-bluez-config.lua"
    WP_BACKUP_NAME="51-bluez-config.lua.bak"
    WP_CONTENT='bluez_monitor.properties["with-logind"] = false
'
fi

# Resolve backup directory
TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"
BACKUP_DIR="${BACKUP_ROOT:-$TARGET_HOME/.local/state/bluestreamer/backups/$TIMESTAMP}"

# Gather current state
LINGER_WAS="unknown"
if command -v loginctl >/dev/null 2>&1; then
    LINGER_WAS="$(loginctl show-user "$TARGET_USER" -p Linger --value 2>/dev/null || echo "unknown")"
fi
if id -nG "$TARGET_USER" | tr ' ' '\n' | grep -qx 'audio'; then
    AUDIO_GROUP_WAS="yes"
else
    AUDIO_GROUP_WAS="no"
fi
if [[ -f "$WP_FILE" ]]; then
    WP_FILE_EXISTED="yes"
else
    WP_FILE_EXISTED="no"
fi
if [[ -f "$BT_DROPIN_FILE" ]]; then
    BT_DROPIN_EXISTED="yes"
else
    BT_DROPIN_EXISTED="no"
fi
if [[ -f "$SERVICE_FILE" ]]; then
    SERVICE_EXISTED="yes"
else
    SERVICE_EXISTED="no"
fi
SERVICE_WAS_ENABLED="no"
if command -v systemctl >/dev/null 2>&1 && systemctl --user is-enabled --quiet bluestreamer.service 2>/dev/null; then
    SERVICE_WAS_ENABLED="yes"
fi

# 1. Backup original settings first
info "Backing up original settings to $BACKUP_DIR"
if [[ "$DRY_RUN" -eq 1 ]]; then
    note "[dry-run] mkdir -p $BACKUP_DIR"
    note "[dry-run] cp -p $MAIN_CONF $BACKUP_DIR/main.conf.bak"
    if [[ "$BT_DROPIN_EXISTED" == "yes" ]]; then
        note "[dry-run] cp -p $BT_DROPIN_FILE $BACKUP_DIR/no-hostname-plugin.conf.bak"
    else
        note "[dry-run] $BT_DROPIN_FILE does not exist (recorded in state.env)"
    fi
    if [[ "$WP_FILE_EXISTED" == "yes" ]]; then
        note "[dry-run] cp -p $WP_FILE $BACKUP_DIR/$WP_BACKUP_NAME"
    else
        note "[dry-run] $WP_FILE does not exist (recorded in state.env)"
    fi
    if [[ "$SERVICE_EXISTED" == "yes" ]]; then
        note "[dry-run] cp -p $SERVICE_FILE $BACKUP_DIR/bluestreamer.service.bak"
    else
        note "[dry-run] $SERVICE_FILE does not exist (recorded in state.env)"
    fi
    note "[dry-run] write $BACKUP_DIR/state.env (LINGER_WAS=$LINGER_WAS, AUDIO_GROUP_WAS=$AUDIO_GROUP_WAS, SERVICE_WAS_ENABLED=$SERVICE_WAS_ENABLED)"
else
    mkdir -p "$BACKUP_DIR"
    cp -p "$MAIN_CONF" "$BACKUP_DIR/main.conf.bak"
    if [[ "$BT_DROPIN_EXISTED" == "yes" ]]; then
        cp -p "$BT_DROPIN_FILE" "$BACKUP_DIR/no-hostname-plugin.conf.bak"
    fi
    if [[ "$WP_FILE_EXISTED" == "yes" ]]; then
        cp -p "$WP_FILE" "$BACKUP_DIR/$WP_BACKUP_NAME"
    fi
    if [[ "$SERVICE_EXISTED" == "yes" ]]; then
        cp -p "$SERVICE_FILE" "$BACKUP_DIR/bluestreamer.service.bak"
    fi
    cat > "$BACKUP_DIR/state.env" <<EOF
TARGET_USER=$TARGET_USER
MAIN_CONF=$MAIN_CONF
BT_DROPIN_FILE=$BT_DROPIN_FILE
BT_DROPIN_EXISTED=$BT_DROPIN_EXISTED
WP_FILE=$WP_FILE
WP_FILE_EXISTED=$WP_FILE_EXISTED
SERVICE_FILE=$SERVICE_FILE
SERVICE_EXISTED=$SERVICE_EXISTED
SERVICE_WAS_ENABLED=$SERVICE_WAS_ENABLED
LINGER_WAS=$LINGER_WAS
AUDIO_GROUP_WAS=$AUDIO_GROUP_WAS
CREATED_UTC=$TIMESTAMP
EOF
    note "Saved main.conf.bak and state.env"
fi

# 2. Patch /etc/bluetooth/main.conf safely via temp file
info "Updating $MAIN_CONF (Name = $BT_NAME, Class = $EXPECTED_CLASS, FastConnectable = $FAST_CONNECTABLE)"
TMP_CONF="$(mktemp)"

python3 - "$MAIN_CONF" "$TMP_CONF" "$BT_NAME" "$EXPECTED_CLASS" "$FAST_CONNECTABLE" <<'PY'
import re
import sys
from pathlib import Path

src_path, dst_path, target_name, target_class, target_fast = sys.argv[1:6]
lines = Path(src_path).read_text(encoding="utf-8").splitlines(keepends=True)

updates = {
    "Name": target_name,
    "Class": target_class,
    "FastConnectable": target_fast,
}

# Locate [General] section bounds
gen_start = None
gen_end = len(lines)
section_re = re.compile(r"^\s*\[([^\]]+)\]\s*$")

for idx, line in enumerate(lines):
    m = section_re.match(line)
    if m:
        name = m.group(1).strip().lower()
        if gen_start is None and name == "general":
            gen_start = idx
        elif gen_start is not None:
            gen_end = idx
            break

if gen_start is None:
    new_lines = [
        "[General]\n",
        f"Name = {target_name}\n",
        f"Class = {target_class}\n",
        f"FastConnectable = {target_fast}\n",
        "\n",
    ] + lines
else:
    new_lines = list(lines)
    to_insert = []
    for key, val in updates.items():
        active_re = re.compile(rf"^(\s*){re.escape(key)}\s*=.*(\r?\n)?$", re.IGNORECASE)
        comment_re = re.compile(rf"^(\s*)[#;]\s*{re.escape(key)}\s*=.*(\r?\n)?$", re.IGNORECASE)

        active_idx = None
        comment_idx = None
        for idx in range(gen_start + 1, gen_end):
            if active_re.match(new_lines[idx]):
                active_idx = idx
                break
            if comment_idx is None and comment_re.match(new_lines[idx]):
                comment_idx = idx

        if active_idx is not None:
            m = active_re.match(new_lines[active_idx])
            nl = m.group(2) or "\n"
            new_lines[active_idx] = f"{m.group(1)}{key} = {val}{nl}"
        elif comment_idx is not None:
            m = comment_re.match(new_lines[comment_idx])
            nl = m.group(2) or "\n"
            new_lines[comment_idx] = f"{m.group(1)}{key} = {val}{nl}"
        else:
            to_insert.append(f"{key} = {val}\n")

    if to_insert:
        new_lines[gen_start + 1 : gen_start + 1] = to_insert

Path(dst_path).write_text("".join(new_lines), encoding="utf-8")
PY

BT_RESTART_NEEDED=0
if diff -u "$MAIN_CONF" "$TMP_CONF" > /dev/null 2>&1; then
    note "$MAIN_CONF already matches desired settings (no changes needed)."
else
    diff -u "$MAIN_CONF" "$TMP_CONF" || true
    if [[ "$DRY_RUN" -eq 1 ]]; then
        note "[dry-run] install updated $MAIN_CONF"
    else
        # Preserve existing file mode and ownership while replacing contents
        as_root cp "$TMP_CONF" "$MAIN_CONF"
    fi
    BT_RESTART_NEEDED=1
fi

# 2b. Disable BlueZ's hostname plugin so Chassis: desktop doesn't clobber Class
info "Configuring BlueZ drop-in at $BT_DROPIN_FILE"
DROPIN_CONTENT='[Service]
ExecStart=
ExecStart=/usr/libexec/bluetooth/bluetoothd --noplugin=hostname
'
TMP_DROPIN="$(mktemp)"
printf '%s' "$DROPIN_CONTENT" > "$TMP_DROPIN"

if [[ -f "$BT_DROPIN_FILE" ]] && diff -u "$BT_DROPIN_FILE" "$TMP_DROPIN" > /dev/null 2>&1; then
    note "$BT_DROPIN_FILE already configured (no changes needed)."
else
    if [[ "$DRY_RUN" -eq 1 ]]; then
        note "[dry-run] mkdir -p $BT_DROPIN_DIR"
        note "[dry-run] write $BT_DROPIN_FILE:"
        note "          [Service]"
        note "          ExecStart="
        note "          ExecStart=/usr/libexec/bluetooth/bluetoothd --noplugin=hostname"
        note "[dry-run] systemctl daemon-reload"
    else
        as_root mkdir -p "$BT_DROPIN_DIR"
        as_root install -m 0644 -o root -g root "$TMP_DROPIN" "$BT_DROPIN_FILE"
        as_root systemctl daemon-reload
    fi
    BT_RESTART_NEEDED=1
fi

if [[ "$BT_RESTART_NEEDED" -eq 1 ]]; then
    as_root systemctl restart bluetooth
fi

# 3. Enable user lingering
info "Enabling systemd user lingering for $TARGET_USER"
if [[ "$LINGER_WAS" == "yes" ]]; then
    note "Linger is already enabled for $TARGET_USER."
else
    as_root loginctl enable-linger "$TARGET_USER"
fi

# 4. Disable WirePlumber logind seat monitoring (0.4.x Lua or 0.5.x+ SPA-JSON)
info "Configuring WirePlumber ${WP_MODE}.x override at $WP_FILE"
if [[ -f "$WP_FILE" ]] && [[ "$(cat "$WP_FILE")" == "${WP_CONTENT%$'\n'}" ]]; then
    note "$WP_FILE already configured (no changes needed)."
else
    if [[ "$DRY_RUN" -eq 1 ]]; then
        note "[dry-run] mkdir -p $WP_DIR"
        note "[dry-run] write $WP_FILE (WirePlumber ${WP_MODE}.x seat-monitoring override)"
        note "[dry-run] systemctl --user restart wireplumber"
    else
        mkdir -p "$WP_DIR"
        printf '%s' "$WP_CONTENT" > "$WP_FILE"
        if [[ "$(id -un)" != "$TARGET_USER" ]]; then
            chown -R "$TARGET_USER:$TARGET_USER" "$TARGET_HOME/.config/wireplumber"
        fi
        as_user_systemctl restart wireplumber
    fi
fi

# 5. Add user to audio group for headless /dev/snd local playback
if [[ "$SKIP_AUDIO_GROUP" -eq 1 ]]; then
    info "Skipping 'audio' group change (--skip-audio-group)."
else
    info "Ensuring $TARGET_USER is in the 'audio' group (for local 3.5 mm playback)"
    if [[ "$AUDIO_GROUP_WAS" == "yes" ]]; then
        note "$TARGET_USER is already in the 'audio' group."
    else
        as_root usermod -aG audio "$TARGET_USER"
        note "Restart user session (sudo loginctl terminate-user $TARGET_USER) or reboot for the 'audio' group to take effect."
    fi
fi

# 6. Install bluestreamer CLI via uv (editable from this repo)
if [[ "$SKIP_INSTALL" -eq 1 ]]; then
    info "Skipping uv tool install (--skip-install)."
elif [[ ! -f "$SCRIPT_DIR/pyproject.toml" ]]; then
    note "No pyproject.toml found in $SCRIPT_DIR; skipping uv tool install."
elif ! command -v uv >/dev/null 2>&1; then
    note "uv not found on PATH; skipping 'uv tool install --editable $SCRIPT_DIR'."
else
    info "Ensuring bluestreamer CLI is installed via uv (editable)"
    if [[ "$DRY_RUN" -eq 1 ]]; then
        note "[dry-run] uv tool install --editable $SCRIPT_DIR"
    else
        if [[ "$(id -un)" == "$TARGET_USER" ]]; then
            uv tool install --editable "$SCRIPT_DIR"
        else
            sudo -u "$TARGET_USER" uv tool install --editable "$SCRIPT_DIR"
        fi
    fi
fi

# 7. Seed ~/.config/bluestreamer/config.toml if missing (never overwrite user edits)
info "Checking settings file at $CFG_FILE"
if [[ -f "$CFG_FILE" ]]; then
    note "$CFG_FILE already exists (leaving untouched)."
elif [[ ! -f "$SCRIPT_DIR/config.example.toml" ]]; then
    note "config.example.toml not found in $SCRIPT_DIR; skipping default config."
elif [[ "$DRY_RUN" -eq 1 ]]; then
    note "[dry-run] mkdir -p $CFG_DIR"
    note "[dry-run] cp $SCRIPT_DIR/config.example.toml $CFG_FILE"
else
    mkdir -p "$CFG_DIR"
    cp "$SCRIPT_DIR/config.example.toml" "$CFG_FILE"
    if [[ "$(id -un)" != "$TARGET_USER" ]]; then
        chown -R "$TARGET_USER:$TARGET_USER" "$CFG_DIR"
    fi
    note "Created $CFG_FILE from config.example.toml"
fi

# 8. Install & enable systemd --user streaming service
if [[ "$SKIP_SERVICE" -eq 1 ]]; then
    info "Skipping systemd --user service setup (--skip-service)."
else
    info "Configuring systemd --user service at $SERVICE_FILE"
    SERVICE_CONTENT='[Unit]
Description=bluestreamer HTTP MP3 turntable stream
After=pipewire.service wireplumber.service sound.target bluetooth.target
Wants=pipewire.service wireplumber.service

[Service]
Type=simple
ExecStart=%h/.local/bin/bluestreamer stream --wait
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
'
    if [[ -f "$SERVICE_FILE" ]] && [[ "$(cat "$SERVICE_FILE")" == "${SERVICE_CONTENT%$'\n'}" ]]; then
        note "$SERVICE_FILE already up to date."
    elif [[ "$DRY_RUN" -eq 1 ]]; then
        note "[dry-run] mkdir -p $SERVICE_DIR"
        note "[dry-run] write $SERVICE_FILE (ExecStart=%h/.local/bin/bluestreamer stream --wait)"
    else
        mkdir -p "$SERVICE_DIR"
        printf '%s' "$SERVICE_CONTENT" > "$SERVICE_FILE"
        if [[ "$(id -un)" != "$TARGET_USER" ]]; then
            chown -R "$TARGET_USER:$TARGET_USER" "$TARGET_HOME/.config/systemd"
        fi
    fi

    # Warn if a manual `bluestreamer stream` is already running and holding the port
    if pgrep -f "bluestreamer stream" >/dev/null 2>&1 && ! systemctl --user is-active --quiet bluestreamer.service 2>/dev/null; then
        note "Warning: a manual 'bluestreamer stream' process appears to be running."
        note "         Stop it first (pkill -f 'bluestreamer stream') before starting bluestreamer.service."
        if [[ "$DRY_RUN" -eq 1 ]]; then
            note "[dry-run] systemctl --user daemon-reload"
            note "[dry-run] systemctl --user enable bluestreamer.service"
        else
            as_user_systemctl daemon-reload
            as_user_systemctl enable bluestreamer.service
        fi
    else
        as_user_systemctl daemon-reload
        as_user_systemctl enable --now bluestreamer.service
    fi
fi

printf '\n'
if [[ "$DRY_RUN" -eq 1 ]]; then
    info "Dry run complete. No files or settings were modified."
else
    info "Setup complete. Backup saved to: $BACKUP_DIR"
    note "Current Bluetooth class:"
    print_live_class
    note "Reset class: $0 --reset"
    note "To revert:   $0 --restore $BACKUP_DIR"
    note "To verify:   ./check.sh"
fi
