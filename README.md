# bluestreamer

Python CLI (`>=3.12`, stdlib-only, managed with `uv`) to configure a Linux host (`lucaone`) as a Bluetooth A2DP Audio Sink for receiving vinyl turntable audio. See [findings.md](findings.md) for research notes.

## 1. Preflight check on `lucaone`

Run the read-only preflight script to inspect `/etc/bluetooth/main.conf`, live BlueZ state, PipeWire/WirePlumber, headless persistence, and audio devices:

```bash
# From your Mac over SSH:
ssh luca@lucaone.local 'bash -l -s' < check.sh

# Or directly on lucaone:
./check.sh
```

## 2. One-time setup on `lucaone` (Ubuntu 24.04)

1. **Advertise as a Loudspeaker** — under `[General]` in `/etc/bluetooth/main.conf`, set:

   ```ini
   Class = 0x240414
   FastConnectable = true
   ```

   Then restart BlueZ:

   ```bash
   sudo systemctl restart bluetooth
   ```

2. **Keep PipeWire/WirePlumber running headlessly:**

   ```bash
   sudo loginctl enable-linger luca
   ```

3. **Disable WirePlumber 0.4.x `logind` seat monitoring** so Bluetooth audio nodes appear over SSH:

   ```bash
   mkdir -p ~/.config/wireplumber/bluetooth.lua.d
   cat <<'EOF' > ~/.config/wireplumber/bluetooth.lua.d/51-bluez-config.lua
   bluez_monitor.properties["with-logind"] = false
   EOF
   systemctl --user restart wireplumber
   ```

4. ***(Optional, for local 3.5 mm playback on `lucaone`)*** add `luca` to the `audio` group so PipeWire can access `/dev/snd/*` instead of falling back to Dummy Output, then log out/in (or reboot):

   ```bash
   sudo usermod -aG audio luca
   ```

5. Re-run `./check.sh` to confirm the required checks pass.

## 3. Install on `lucaone` with `uv`

From your local clone on `lucaone`:

```bash
cd ~/git/bluestreamer
uv tool install --editable .
```

Using `--editable` means `git pull` updates the installed `bluestreamer` command automatically without reinstalling (omit `--editable` if you prefer a snapshot install, and update with `uv tool install --reinstall .`).

Alternatively, skip global install and run directly from the repo with `uv run bluestreamer ...`.

## 4. Usage

```bash
# Inspect adapter details and verify Class = 0x240414 + Audio Sink UUID
bluestreamer show --check

# Power on, enable pairable/discoverable, and keep a persistent NoInputNoOutput
# pairing agent running (prefers bt-agent if installed, else interactive bluetoothctl)
bluestreamer sink

# Optional flags:
bluestreamer sink --agent bluetoothctl --timeout 120
bluestreamer sink --strict-class
bluestreamer sink --no-agent

# List devices
bluestreamer list
bluestreamer list --paired
bluestreamer list --connected
```

When `bluestreamer sink` is running, put the turntable into pairing mode. Press `Ctrl+C` to stop the pairing agent cleanly.

## Local development

```bash
uv sync
uv run bluestreamer --help
uv run python -m bluestreamer --help
```
