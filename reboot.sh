#!/usr/bin/env bash
# Recover Bluetooth after a host reboot by power-cycling the adapter and
# reconnecting to the configured/paired turntable via bluestreamer.

set -euo pipefail

usage() {
    cat <<'EOF'
Usage: reboot.sh [CONNECT_ARGS...]

Reset the Bluetooth adapter after a host reboot and reconnect:
  1. bluetoothctl power off
  2. bluetoothctl power on
  3. bluestreamer connect [CONNECT_ARGS...]

Examples:
  ./reboot.sh
  ./reboot.sh 00:00:00:98:77:69
  ./reboot.sh --name ITTB401
EOF
}

case "${1:-}" in
    -h|--help)
        usage
        exit 0
        ;;
esac

echo "Power-cycling Bluetooth adapter..."
bluetoothctl power off
sleep 1
bluetoothctl power on
sleep 1

echo "Reconnecting via bluestreamer..."
exec bluestreamer connect "$@"
