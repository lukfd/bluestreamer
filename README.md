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

Run [setup.sh](setup.sh) as your normal user (it invokes `sudo` only for system-level changes). It backs up your original settings to `~/.local/state/bluestreamer/backups/<UTC-timestamp>/` first and appends output to `setup.log` (gitignored; override with `--log-file PATH`):

```bash
# Preview backups, diffs, and commands without modifying anything:
./setup.sh --dry-run

# Back up and apply all changes:
./setup.sh

# Skip adding luca to the 'audio' group (only needed for local 3.5 mm playback):
./setup.sh --skip-audio-group

# Switch Bluetooth device class back to Desktop workstation (leaves Linger,
# WirePlumber override, FastConnectable, and 'audio' group unchanged):
./setup.sh --reset

# Revert all settings using a previous backup:
./setup.sh --restore ~/.local/state/bluestreamer/backups/<timestamp>
```

If you added `luca` to the `audio` group, restart your user session (`sudo loginctl terminate-user luca`, which keeps Docker running) or reboot so PipeWire picks up the group and exposes `Built-in Audio Analog Stereo` instead of `Dummy Output`. Then re-run `./check.sh` to confirm the required checks pass.

<details>
<summary>Manual steps (what <code>setup.sh</code> does)</summary>

1. **Advertise as a Loudspeaker** — under `[General]` in `/etc/bluetooth/main.conf`, set:

   ```ini
   Name = lucaone
   Class = 0x240414
   FastConnectable = true
   ```

   Then disable BlueZ's `hostname` plugin so `systemd-hostnamed` (`Chassis: desktop`) does not override `Class` back to Desktop workstation (`0x0104`), reload systemd, and restart BlueZ:

   ```bash
   sudo mkdir -p /etc/systemd/system/bluetooth.service.d
   sudo tee /etc/systemd/system/bluetooth.service.d/no-hostname-plugin.conf <<'EOF'
   [Service]
   ExecStart=
   ExecStart=/usr/libexec/bluetooth/bluetoothd --noplugin=hostname
   EOF
   sudo systemctl daemon-reload
   sudo systemctl restart bluetooth
   ```

   *(PipeWire/WirePlumber dynamically OR in the upper service bits `0x6c0000`, so the live class will likely read `0x6c0414` — the `0414` Loudspeaker bits are what matter.)*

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

</details>

## 3. Install on `lucaone` with `uv`

From your local clone on `lucaone`:

```bash
cd ~/git/bluestreamer
uv tool install --editable .
```

Using `--editable` means `git pull` updates the installed `bluestreamer` command automatically without reinstalling (omit `--editable` if you prefer a snapshot install, and update with `uv tool install --reinstall .`).

Alternatively, skip global install and run directly from the repo with `uv run bluestreamer ...`.

## 4. Usage

### First-time pairing

```bash
# Inspect adapter details and verify Loudspeaker class bits (0x0414) + Audio Sink UUID
bluestreamer show --check

# Power on, enable pairable/discoverable, and keep a persistent NoInputNoOutput
# pairing agent running (prefers bt-agent if installed, else bluetoothctl --agent NoInputNoOutput
# with automatic "yes" replies to Authorize service / Confirm passkey / Accept pairing prompts)
bluestreamer sink

# Optional flags:
bluestreamer sink --agent bluetoothctl --timeout 120
bluestreamer sink --strict-class
bluestreamer sink --no-agent
```

When `bluestreamer sink` is running, press and hold **Pair** on the turntable until the blue LED blinks; it will pair, auto-authorize, and turn solid blue. Then trust it once so future reconnects don't require the pairing agent, and press `Ctrl+C` to stop `bluestreamer sink`:

```bash
bluetoothctl trust 00:00:00:98:77:69
```

### Reconnecting later

```bash
# Auto-selects the only paired device (or ITTB401 if multiple devices are paired)
bluestreamer connect

# Or specify a MAC / name substring (and optionally --trust)
bluestreamer connect 00:00:00:98:77:69 --trust
bluestreamer connect --name ITTB401
```

### Streaming over LAN to your Mac (browser / HTTP MP3)

Requires `ffmpeg` and `pw-record` on `lucaone`:

```bash
bluestreamer stream
```

Then open **`http://lucaone.local:8099/`** in Safari or Chrome (or use `/stream.mp3` directly in any audio player). Defaults to port **`8099`** to avoid `8080`, which is forwarded on the router.

```bash
# Optional flags:
bluestreamer stream --source bluez_input.00_00_00_98_77_69.2 --port 8099 --bitrate 192k --rate 44100
```

*(To mute `lucaone`'s local 3.5 mm jack while listening over HTTP: `wpctl set-mute @DEFAULT_AUDIO_SINK@ 1`.)*

### Listing devices

```bash
bluestreamer list
bluestreamer list --paired
bluestreamer list --connected
```

## Local development

```bash
uv sync
uv run bluestreamer --help
uv run python -m bluestreamer --help
```
