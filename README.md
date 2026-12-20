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

If you added `luca` to the `audio` group, log out and back in (or reboot) for it to take effect. Then re-run `./check.sh` to confirm the required checks pass.

<details>
<summary>Manual steps (what <code>setup.sh</code> does)</summary>

1. **Advertise as a Loudspeaker** — under `[General]` in `/etc/bluetooth/main.conf`, set:

   ```ini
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
