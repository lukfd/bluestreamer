#!/usr/bin/env bash
# Read-only preflight check for Bluetooth A2DP Sink setup on lucaone (Ubuntu 24.04).

set -uo pipefail

MAIN_CONF="${MAIN_CONF:-/etc/bluetooth/main.conf}"
EXPECTED_CLASS="0x240414"
AUDIO_SINK_UUID="0000110b"

PASS=0
WARN=0
FAIL=0

ok()   { printf '  [OK]   %s\n' "$1"; PASS=$((PASS + 1)); }
warn() { printf '  [WARN] %s\n' "$1"; WARN=$((WARN + 1)); }
fail() { printf '  [FAIL] %s\n' "$1"; FAIL=$((FAIL + 1)); }
hint() { printf '         -> %s\n' "$1"; }
hdr()  { printf '\n=== %s ===\n' "$1"; }

# Parse an uncommented key under [General] in main.conf
get_general_key() {
    local key="$1"
    local file="$2"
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

hdr "Host"
printf '  User: %s  Host: %s  Arch: %s\n' "$(id -un)" "$(hostname)" "$(uname -m)"
if [[ -r /etc/os-release ]]; then
    # shellcheck disable=SC1091
    . /etc/os-release
    printf '  OS:   %s\n' "${PRETTY_NAME:-unknown}"
fi

hdr "Core Tools"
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
    hint "Run 'uv tool install --editable ~/git/bluestreamer'"
fi

for cmd in bluetoothctl bt-agent; do
    if p="$(command -v "$cmd" 2>/dev/null)"; then
        ok "$cmd found ($p) [optional — bluestreamer uses BlueZ D-Bus directly]"
    else
        warn "$cmd not installed (optional — bluestreamer uses BlueZ D-Bus directly)"
    fi
done

hdr "BlueZ Config ($MAIN_CONF)"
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
fi

hdr "Live BlueZ Adapter State"
if command -v systemctl >/dev/null 2>&1; then
    if systemctl is-active --quiet bluetooth; then
        ok "bluetooth.service is active"
    else
        fail "bluetooth.service is not active"
        hint "sudo systemctl enable --now bluetooth"
    fi
fi

if command -v bluetoothctl >/dev/null 2>&1; then
    bt_show="$(bluetoothctl show 2>&1 || true)"
    if [[ -z "$bt_show" || "$bt_show" == *"No default controller"* ]]; then
        fail "No default Bluetooth controller reported by bluetoothctl"
    else
        live_class_raw="$(awk '/^[[:space:]]*Class:/{print $2; exit}' <<< "$bt_show")"
        if [[ -z "$live_class_raw" ]]; then
            fail "Could not read live adapter Class"
        else
            live_class="$(normalize_hex "$live_class_raw")"
            live_dev_bits="$(python3 -c 'import sys; print(f"0x{int(sys.argv[1], 0) & 0x1fff:04x}")' "$live_class_raw" 2>/dev/null || echo "")"
            expected_dev_bits="$(python3 -c 'import sys; print(f"0x{int(sys.argv[1], 0) & 0x1fff:04x}")' "$EXPECTED_CLASS" 2>/dev/null || echo "")"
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
    fi
else
    fail "Skipping live adapter checks (bluetoothctl missing)"
fi

hdr "Audio Stack (PipeWire / WirePlumber)"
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

hdr "Headless Bluetooth Audio Persistence"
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

wp_ver=""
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

wp_override=""
for dir in "$HOME/.config/wireplumber" /etc/wireplumber; do
    if [[ -d "$dir" ]]; then
        found="$(grep -rnE 'seat-monitoring|with-logind' "$dir" 2>/dev/null || true)"
        if [[ -n "$found" ]]; then
            wp_override+="$found"$'\n'
        fi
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
        hint "WirePlumber 0.5.x+: set monitor.bluez.seat-monitoring = disabled in ~/.config/wireplumber/wireplumber.conf.d/"
    fi
fi

hdr "bluestreamer Config & Service"
cfg_file="${BLUESTREAMER_CONFIG:-$HOME/.config/bluestreamer/config.toml}"
if [[ -f "$cfg_file" ]]; then
    ok "Config found ($cfg_file)"
else
    warn "Config not found at $cfg_file (using built-in defaults)"
    hint "Run ./setup.sh or copy config.example.toml to $cfg_file"
fi

unit_file="$HOME/.config/systemd/user/bluestreamer.service"
if [[ -f "$unit_file" ]]; then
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
else
    warn "bluestreamer.service not installed yet"
    hint "Run ./setup.sh to install and enable the background streaming service"
fi

hdr "Playback & Streaming Tools"
for cmd in wpctl pw-cli pw-play pw-record; do
    if p="$(command -v "$cmd" 2>/dev/null)"; then
        ok "$cmd found ($p)"
    else
        warn "$cmd not found"
    fi
done
if p="$(command -v ffmpeg 2>/dev/null)"; then
    ok "ffmpeg found ($p) [optional — bluestreamer encodes MP3 via PyAV]"
else
    warn "ffmpeg not installed (optional — bluestreamer encodes MP3 via PyAV)"
fi

if command -v wpctl >/dev/null 2>&1; then
    hdr "PipeWire Devices (wpctl status)"
    wpctl status 2>&1 || true
fi

if [[ -r /proc/asound/cards ]]; then
    hdr "ALSA Sound Cards"
    cat /proc/asound/cards
fi

hdr "Summary"
printf '  PASS: %d   WARN: %d   FAIL: %d\n' "$PASS" "$WARN" "$FAIL"
if [[ "$FAIL" -gt 0 ]]; then
    exit 1
fi
exit 0
