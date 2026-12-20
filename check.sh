#!/usr/bin/env bash
# Read-only preflight check for Bluetooth A2DP Sink setup (BlueZ + PipeWire/WirePlumber).

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$PWD}")" && pwd)"
MAIN_CONF="${MAIN_CONF:-/etc/bluetooth/main.conf}"
BT_DROPIN_FILE="${BT_DROPIN_FILE:-/etc/systemd/system/bluetooth.service.d/no-hostname-plugin.conf}"
EXPECTED_CLASS="0x240414"
AUDIO_SINK_UUID="0000110b"

PASS=0
WARN=0
FAIL=0

# --- Output & parsing helpers ------------------------------------------------

ok()   { printf '  [OK]   %s\n' "$1"; PASS=$((PASS + 1)); }
warn() { printf '  [WARN] %s\n' "$1"; WARN=$((WARN + 1)); }
fail() { printf '  [FAIL] %s\n' "$1"; FAIL=$((FAIL + 1)); }
hint() { printf '         -> %s\n' "$1"; }
hdr()  { printf '\n=== %s ===\n' "$1"; }

# Parse an uncommented key under [General] in main.conf
get_general_key() {
    local key="$1" file="$2"
    awk -v k="$key" '
        /^[[:space:]]*\[/ {
            in_gen = (tolower($0) ~ /^[[:space:]]*\[[[:space:]]*general[[:space:]]*\][[:space:]]*$/)
            next
        }
        in_gen && $0 !~ /^[[:space:]]*[#;]/ {
            if (match($0, "^[[:space:]]*" k "[[:space:]]*=")) {
                val = substr($0, RLENGTH + 1)
                sub(/[[:space:]]*[#;].*$/, "", val)
                gsub(/^[[:space:]]+|[[:space:]]+$/, "", val)
                print val
                exit
            }
        }
    ' "$file"
}

normalize_hex() {
    local raw="$1"
    python3 -c 'import sys
try:
    print(f"0x{int(sys.argv[1], 0):06x}")
except ValueError:
    print(sys.argv[1])
' "$raw" 2>/dev/null || printf '%s' "$raw"
}

device_class_bits() {
    python3 -c 'import sys; print(f"0x{int(sys.argv[1], 0) & 0x1fff:04x}")' "$1" 2>/dev/null || echo ""
}

# --- Check sections ----------------------------------------------------------

check_host() {
    hdr "Host"
    printf '  User: %s  Host: %s  Arch: %s\n' "$(id -un)" "$(hostname)" "$(uname -m)"
    if [[ -r /etc/os-release ]]; then
        # shellcheck disable=SC1091
        . /etc/os-release
        printf '  OS:   %s\n' "${PRETTY_NAME:-unknown}"
    fi
}

check_core_tools() {
    hdr "Core Tools"
    local cmd p want_py bs_shebang bs_py got_py

    for cmd in python3 uv; do
        if p="$(command -v "$cmd" 2>/dev/null)"; then
            ok "$cmd found ($p)"
        else
            fail "$cmd not found"
        fi
    done

    if p="$(command -v bluestreamer 2>/dev/null)"; then
        ok "bluestreamer found ($p)"
    elif [[ -x "$HOME/.local/bin/bluestreamer" ]]; then
        warn "bluestreamer exists at $HOME/.local/bin/bluestreamer but is not on PATH"
        hint "Add \$HOME/.local/bin to PATH or run via a login shell"
    else
        warn "bluestreamer not installed yet"
        hint "Run './setup.sh' (or 'uv tool install --editable $SCRIPT_DIR')"
    fi

    if [[ -r "$SCRIPT_DIR/.python-version" ]] && command -v bluestreamer >/dev/null 2>&1; then
        want_py="$(grep -vE '^[[:space:]]*(#|$)' "$SCRIPT_DIR/.python-version" | head -n1 | tr -d '[:space:]')"
        bs_shebang="$(head -n1 "$(command -v bluestreamer)" 2>/dev/null || true)"
        bs_py="${bs_shebang#\#!}"
        if [[ -n "$want_py" && -x "$bs_py" ]]; then
            got_py="$("$bs_py" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")' 2>/dev/null || echo "")"
            if [[ "$got_py" == "$want_py"* ]]; then
                ok "bluestreamer uses Python $got_py (matches .python-version $want_py)"
            elif [[ -n "$got_py" ]]; then
                warn "bluestreamer uses Python $got_py (.python-version requests $want_py)"
                hint "Run ./update.sh to reinstall with Python $want_py"
            fi
        fi
    fi

    for cmd in bluetoothctl bt-agent; do
        if p="$(command -v "$cmd" 2>/dev/null)"; then
            ok "$cmd found ($p) [optional — bluestreamer uses BlueZ D-Bus directly]"
        else
            warn "$cmd not installed (optional — bluestreamer uses BlueZ D-Bus directly)"
        fi
    done
}

check_bluez_config() {
    hdr "BlueZ Config ($MAIN_CONF)"
    local conf_class norm_conf conf_fast conf_name

    if [[ ! -r "$MAIN_CONF" ]]; then
        fail "Cannot read $MAIN_CONF"
    else
        conf_class="$(get_general_key "Class" "$MAIN_CONF")"
        if [[ -z "$conf_class" ]]; then
            fail "Class is not set under [General] in $MAIN_CONF"
            hint "Add 'Class = $EXPECTED_CLASS' under [General] and run: sudo systemctl restart bluetooth"
        else
            norm_conf="$(normalize_hex "$conf_class")"
            if [[ "$norm_conf" == "$EXPECTED_CLASS" ]]; then
                ok "Class = $norm_conf (Loudspeaker)"
            else
                fail "Class = $norm_conf (expected $EXPECTED_CLASS Loudspeaker)"
                hint "Set 'Class = $EXPECTED_CLASS' under [General] and run: sudo systemctl restart bluetooth"
            fi
        fi

        conf_fast="$(get_general_key "FastConnectable" "$MAIN_CONF")"
        if [[ "${conf_fast,,}" == "true" ]]; then
            ok "FastConnectable = true"
        else
            warn "FastConnectable is '${conf_fast:-unset}' (recommended: true)"
            hint "Add 'FastConnectable = true' under [General] in $MAIN_CONF"
        fi

        conf_name="$(get_general_key "Name" "$MAIN_CONF")"
        if [[ -n "$conf_name" ]]; then
            ok "Name = $conf_name"
        else
            warn "Name is unset under [General] in $MAIN_CONF (defaults to 'BlueZ <ver>' if hostname plugin is disabled)"
            hint "Run ./setup.sh (sets Name = $(hostname -s 2>/dev/null || hostname))"
        fi
    fi

    if [[ -f "$BT_DROPIN_FILE" ]] && grep -q 'noplugin=hostname' "$BT_DROPIN_FILE" 2>/dev/null; then
        ok "BlueZ hostname plugin disabled ($BT_DROPIN_FILE)"
    else
        warn "BlueZ hostname plugin drop-in not found ($BT_DROPIN_FILE)"
        hint "Run ./setup.sh so systemd-hostnamed doesn't override Class back to Desktop"
    fi
}

check_live_adapter() {
    hdr "Live BlueZ Adapter State"
    local bt_show="" live_class_raw live_class live_dev_bits expected_dev_bits

    if command -v systemctl >/dev/null 2>&1; then
        if systemctl is-active --quiet bluetooth; then
            ok "bluetooth.service is active"
        else
            fail "bluetooth.service is not active"
            hint "sudo systemctl enable --now bluetooth"
        fi
    fi

    if command -v bluestreamer >/dev/null 2>&1; then
        bt_show="$(bluestreamer show 2>&1 || true)"
    elif command -v bluetoothctl >/dev/null 2>&1; then
        bt_show="$(bluetoothctl show 2>&1 || true)"
    fi

    if [[ -z "$bt_show" ]]; then
        warn "Skipping live adapter checks (neither bluestreamer nor bluetoothctl found)"
        return
    fi

    if [[ "$bt_show" == *"No default controller"* || "$bt_show" == *"No default Bluetooth adapter"* ]]; then
        fail "No default Bluetooth controller reported"
        return
    fi

    live_class_raw="$(awk '/^[[:space:]]*Class:/{print $2; exit}' <<< "$bt_show")"
    if [[ -z "$live_class_raw" ]]; then
        fail "Could not read live adapter Class"
    else
        live_class="$(normalize_hex "$live_class_raw")"
        live_dev_bits="$(device_class_bits "$live_class_raw")"
        expected_dev_bits="$(device_class_bits "$EXPECTED_CLASS")"
        if [[ "$live_dev_bits" == "$expected_dev_bits" ]]; then
            ok "Live Class: $live_class (Loudspeaker bits $live_dev_bits)"
        else
            fail "Live Class: $live_class (expected device class bits $expected_dev_bits, e.g. $EXPECTED_CLASS)"
            hint "Run ./setup.sh (sets Class = $EXPECTED_CLASS and disables BlueZ's hostname plugin)"
        fi
    fi

    if grep -qiE '^[[:space:]]*Powered:[[:space:]]*yes' <<< "$bt_show"; then
        ok "Powered: yes"
    else
        warn "Powered: no (bluestreamer sink will enable it)"
    fi

    if grep -qiE '^[[:space:]]*Discoverable:[[:space:]]*yes' <<< "$bt_show"; then
        ok "Discoverable: yes"
    else
        warn "Discoverable: no (bluestreamer sink will enable it)"
    fi

    if grep -qiE '^[[:space:]]*Pairable:[[:space:]]*yes' <<< "$bt_show"; then
        ok "Pairable: yes"
    else
        warn "Pairable: no (bluestreamer sink will enable it)"
    fi

    if grep -qi "$AUDIO_SINK_UUID" <<< "$bt_show"; then
        ok "Audio Sink UUID ($AUDIO_SINK_UUID) advertised"
    else
        fail "Audio Sink UUID ($AUDIO_SINK_UUID) NOT advertised"
        hint "Ensure libspa-0.2-bluetooth is installed and PipeWire/WirePlumber are running"
    fi
}

check_audio_stack() {
    hdr "Audio Stack (PipeWire / WirePlumber)"
    local pkg ver svc

    if command -v dpkg-query >/dev/null 2>&1; then
        for pkg in pipewire pipewire-pulse wireplumber libspa-0.2-bluetooth; do
            if dpkg-query -W -f='${Status}\n' "$pkg" 2>/dev/null | grep -q "install ok installed"; then
                ver="$(dpkg-query -W -f='${Version}' "$pkg" 2>/dev/null)"
                ok "Package $pkg ($ver)"
            else
                fail "Package $pkg is not installed"
                hint "sudo apt install $pkg"
            fi
        done
    else
        warn "dpkg-query not available; skipping package checks"
    fi

    if command -v systemctl >/dev/null 2>&1; then
        for svc in pipewire pipewire-pulse wireplumber; do
            if systemctl --user is-active --quiet "$svc" 2>/dev/null; then
                ok "User service $svc is active"
            else
                fail "User service $svc is not active"
                hint "systemctl --user enable --now $svc"
            fi
        done
    fi
}

check_headless_persistence() {
    hdr "Headless Bluetooth Audio Persistence"
    local linger wp_ver="" wp_override="" dir found line

    if command -v loginctl >/dev/null 2>&1; then
        linger="$(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null || echo "unknown")"
        if [[ "$linger" == "yes" ]]; then
            ok "loginctl Linger=yes for $(id -un)"
        else
            fail "loginctl Linger=$linger for $(id -un) (audio stops when SSH exits)"
            hint "sudo loginctl enable-linger $(id -un)"
        fi
    else
        warn "loginctl not available"
    fi

    if command -v wireplumber >/dev/null 2>&1; then
        wp_ver="$(wireplumber --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -n1 || true)"
        printf '  WirePlumber version: %s\n' "${wp_ver:-unknown}"
    fi

    if id -nG "$(id -un)" | tr ' ' '\n' | grep -qx 'audio'; then
        ok "User $(id -un) is in the 'audio' group"
    else
        warn "User $(id -un) is NOT in the 'audio' group (needed for headless /dev/snd local playback)"
        hint "sudo usermod -aG audio $(id -un)  (then log out/in or restart PipeWire)"
    fi

    for dir in "$HOME/.config/wireplumber" /etc/wireplumber; do
        if [[ -d "$dir" ]]; then
            found="$(grep -rnE 'seat-monitoring|with-logind' "$dir" 2>/dev/null || true)"
            [[ -n "$found" ]] && wp_override+="$found"$'\n'
        fi
    done

    if [[ -n "$wp_override" ]]; then
        ok "WirePlumber seat-monitoring override found:"
        while IFS= read -r line; do
            [[ -n "$line" ]] && printf '         %s\n' "$line"
        done <<< "$wp_override"
    else
        fail "No WirePlumber seat-monitoring override found in ~/.config/wireplumber or /etc/wireplumber"
        if [[ "$wp_ver" == 0.4.* ]]; then
            hint "WirePlumber 0.4.x: set bluez_monitor.properties[\"with-logind\"] = false in ~/.config/wireplumber/bluetooth.lua.d/51-bluez-config.lua"
        else
            hint "WirePlumber 0.5.x+: set wireplumber.profiles = { main = { monitor.bluez.seat-monitoring = disabled } } in ~/.config/wireplumber/wireplumber.conf.d/51-bluez-config.conf"
        fi
    fi
}

check_config_and_service() {
    hdr "bluestreamer Config & Service"
    local cfg_file="${BLUESTREAMER_CONFIG:-$HOME/.config/bluestreamer/config.toml}"
    local unit_file="$HOME/.config/systemd/user/bluestreamer.service"

    if [[ -f "$cfg_file" ]]; then
        ok "Config found ($cfg_file)"
    else
        warn "Config not found at $cfg_file (using built-in defaults)"
        hint "Run ./setup.sh or copy config.example.toml to $cfg_file"
    fi

    if [[ ! -f "$unit_file" ]]; then
        warn "bluestreamer.service not installed yet"
        hint "Run ./setup.sh to install and enable the background streaming service"
        return
    fi

    ok "User unit found ($unit_file)"
    if command -v systemctl >/dev/null 2>&1; then
        if systemctl --user is-enabled --quiet bluestreamer.service 2>/dev/null; then
            ok "bluestreamer.service is enabled"
        else
            warn "bluestreamer.service is not enabled"
            hint "systemctl --user enable --now bluestreamer.service"
        fi
        if systemctl --user is-active --quiet bluestreamer.service 2>/dev/null; then
            ok "bluestreamer.service is active"
        else
            warn "bluestreamer.service is not active"
            hint "systemctl --user start bluestreamer.service"
        fi
    fi
}

check_audio_tools() {
    hdr "Playback & Streaming Tools"
    local cmd p

    for cmd in pw-cli pw-record; do
        if p="$(command -v "$cmd" 2>/dev/null)"; then
            ok "$cmd found ($p)"
        else
            fail "$cmd not found (required for bluestreamer stream)"
        fi
    done

    for cmd in wpctl pw-play; do
        if p="$(command -v "$cmd" 2>/dev/null)"; then
            ok "$cmd found ($p)"
        else
            warn "$cmd not found (optional)"
        fi
    done

    if p="$(command -v ffmpeg 2>/dev/null)"; then
        ok "ffmpeg found ($p) [optional — bluestreamer encodes MP3 via PyAV]"
    else
        warn "ffmpeg not installed (optional — bluestreamer encodes MP3 via PyAV)"
    fi
}

show_devices() {
    if command -v wpctl >/dev/null 2>&1; then
        hdr "PipeWire Devices (wpctl status)"
        wpctl status 2>&1 || true
    fi

    if [[ -r /proc/asound/cards ]]; then
        hdr "ALSA Sound Cards"
        cat /proc/asound/cards
    fi
}

print_summary() {
    hdr "Summary"
    printf '  PASS: %d   WARN: %d   FAIL: %d\n' "$PASS" "$WARN" "$FAIL"
    [[ "$FAIL" -eq 0 ]]
}

main() {
    check_host
    check_core_tools
    check_bluez_config
    check_live_adapter
    check_audio_stack
    check_headless_persistence
    check_config_and_service
    check_audio_tools
    show_devices
    print_summary
}

main "$@"
