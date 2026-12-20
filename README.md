# bluestreamer

Python CLI (`>=3.14`, managed with `uv`) using **BlueZ D-Bus** (`dbus-fast`), **PipeWire/WirePlumber**, and **PyAV** (`av`) to receive Bluetooth audio from a vinyl turntable and stream it over LAN. See [findings.md](findings.md) for research notes.

**OS dependencies:** BlueZ (`bluetoothd` + D-Bus) and PipeWire + WirePlumber (`libspa-0.2-bluetooth`, `pw-cli`, `pw-record`). No `ffmpeg`, `bluetoothctl`, `hcitool`, or `bt-agent` CLI tools required.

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

# Skip uv editable install or systemd --user streaming service:
./setup.sh --skip-install
./setup.sh --skip-service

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

3. **Disable WirePlumber `logind` seat monitoring** so Bluetooth audio nodes appear over SSH:

   - **WirePlumber `0.4.x` (Ubuntu 24.04):**

     ```bash
     mkdir -p ~/.config/wireplumber/bluetooth.lua.d
     cat <<'EOF' > ~/.config/wireplumber/bluetooth.lua.d/51-bluez-config.lua
     bluez_monitor.properties["with-logind"] = false
     EOF
     systemctl --user restart wireplumber
     ```

   - **WirePlumber `0.5.x+` (Debian 13, Ubuntu 24.10+, Fedora, Arch):**

     ```bash
     mkdir -p ~/.config/wireplumber/wireplumber.conf.d
     cat <<'EOF' > ~/.config/wireplumber/wireplumber.conf.d/51-bluez-config.conf
     wireplumber.profiles = {
       main = {
         monitor.bluez.seat-monitoring = disabled
       }
     }
     EOF
     systemctl --user restart wireplumber
     ```

4. ***(Optional, for local 3.5 mm playback on `lucaone`)*** add `luca` to the `audio` group so PipeWire can access `/dev/snd/*` instead of falling back to Dummy Output, then log out/in (or reboot):

   ```bash
   sudo usermod -aG audio luca
   ```

</details>

## 3. Install on `lucaone` with `uv`

`./setup.sh` runs this automatically unless `--skip-install` is passed. To install manually from your local clone on `lucaone`:

```bash
cd ~/git/bluestreamer
uv tool install --editable .
```

Using `--editable` means `git pull` updates code changes immediately; use [update.sh](update.sh) whenever dependencies or `.python-version` change (it pulls, reads `.python-version`, runs `uv tool install --python <version> --editable --force`, and restarts `bluestreamer.service`):

```bash
./update.sh
```

Alternatively, skip global install and run directly from the repo with `uv run bluestreamer ...`.

## 4. Configuration (`config.toml`)

`./setup.sh` copies the generic [config.example.toml](config.example.toml) to `config.toml` in the repo root (gitignored) if it doesn't exist — or copy it manually with `cp config.example.toml config.toml`. All values are optional, and CLI flags always override the file (pass `--config PATH` or set `BLUESTREAMER_CONFIG` to use a different path):

- **`[device]`**: preferred paired device `name`, optional `mac`, and expected Bluetooth `class`.
- **`[stream]`**: `host`, `port` (default `8099`), `bitrate`, `rate`, `wait` (keep server up & auto-attach), and optional `source`.
- **`[ui]`**: player page `title`, `subtitle`, `label_top`, and `label_bottom` (reflected live via `/status` and macOS `MediaSession`).

Example config for **`lucaone` + iLive `ITTB401DW`**:

```toml
[device]
name = "ITTB401"
mac = "00:00:00:98:77:69"
class = "0x240414"

[stream]
host = "0.0.0.0"
port = 8099
bitrate = "192k"
rate = 44100
wait = true

[ui]
title = "Luca's Turntable"
subtitle = "bluestreamer · lucaone"
label_top = "Side A"
label_bottom = "ITTB401"
```

To customize colors, layout, or markup, edit [src/bluestreamer/player.html](src/bluestreamer/player.html) and refresh your browser (no restart needed).

## 5. Usage

### First-time pairing

```bash
# Inspect adapter details and verify Loudspeaker class bits (0x0414) + Audio Sink UUID
bluestreamer show --check

# Power on, enable pairable/discoverable, and run a persistent NoInputNoOutput
# BlueZ D-Bus pairing agent (auto-authorizes services/passkeys with no CLI scraping)
bluestreamer sink

# Optional flags:
bluestreamer sink --timeout 120
bluestreamer sink --strict-class
bluestreamer sink --no-agent
```

When `bluestreamer sink` is running, press and hold **Pair** on the turntable until the blue LED blinks; it will pair, auto-authorize, and turn solid blue. Then trust it once so future reconnects don't require the pairing agent, and press `Ctrl+C` to stop `bluestreamer sink`:

```bash
bluetoothctl trust 00:00:00:98:77:69
```

### Reconnecting later

```bash
# Auto-selects the only paired device (or [device].name in config.toml if multiple are paired)
bluestreamer connect

# Or specify a MAC / name substring (and optionally --trust)
bluestreamer connect 00:00:00:98:77:69 --trust
bluestreamer connect --name ITTB401
```

### Streaming over LAN to your Mac (browser / HTTP MP3)

`./setup.sh` installs and enables `~/.config/systemd/user/bluestreamer.service` running `bluestreamer stream --wait`, so **`http://lucaone.local:8099/`** stays up in the background and automatically attaches whenever the turntable connects:

```bash
systemctl --user status bluestreamer
systemctl --user restart bluestreamer
systemctl --user stop bluestreamer
journalctl --user -u bluestreamer -f
```

*(If a manual `bluestreamer stream` is already running on port `8099`, stop it with `pkill -f "bluestreamer stream"` before starting the service.)*

To run it directly in the foreground (uses `pw-record` + built-in PyAV MP3 encoder; no `ffmpeg` binary required):

```bash
bluestreamer stream          # uses config.toml (wait = true by default)
bluestreamer stream --wait   # stay running when turntable disconnects
bluestreamer stream --no-wait
```

Then open **`http://lucaone.local:8099/`** in Safari or Chrome — includes a live **5 Hz SSE-pushed** stereo L/R **dBFS level meter** (`GET /events`, with `GET /status` also available for scripts), macOS `MediaSession` controls (Control Center / keyboard media keys), a **Reconnect** button (`POST /reconnect`) when disconnected, and a collapsible **Stats & details** drawer (bitrate sparkline, stream counters, Bluetooth link/codec/RSSI, and browser buffer stats) — or open `/stream.mp3` directly in any audio player. Defaults to port **`8099`**.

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
