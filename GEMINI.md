# bluestreamer

Python CLI project managed with `uv` (`>=3.14`, deps: `dbus-fast`, `av`/PyAV) to receive Bluetooth audio from a vinyl turntable and stream it over LAN. See [LUCAONE.md](LUCAONE.md) for hardware specs, research notes, and personal server deployment details.

**Required OS deps:** BlueZ (`bluetoothd` + system D-Bus) and PipeWire + WirePlumber (`libspa-0.2-bluetooth`, `pw-cli`, `pw-record`). No `ffmpeg`, `bluetoothctl`, `hcitool`, or `bt-agent` CLI tools required at runtime.

## Architecture & Key Gotchas

- **Pipeline:** Bluetooth turntable (A2DP Source, SBC) → BlueZ A2DP Sink → PipeWire (`bluez_input.*`) → `pw-record` (raw `s16le` PCM) → PyAV (`av` `libmp3lame`, in-process MP3) → built-in `ThreadingHTTPServer` (default port `8099`, `/stream.mp3`).
- **Generic setup gotchas (handled by `setup.sh` / `bluez.py`):**
  1. Set `Name`, `Class = 0x240414` (Loudspeaker), and `FastConnectable = true` under `[General]` in `/etc/bluetooth/main.conf` **and** disable BlueZ's `hostname` plugin via `/etc/systemd/system/bluetooth.service.d/no-hostname-plugin.conf` (`bluetoothd --noplugin=hostname`). Otherwise `systemd-hostnamed` (`Chassis: desktop`) overrides `Class` back to `0x0104` (Desktop workstation), which some turntables ignore. PipeWire dynamically ORs upper service bits (`0x6c0000`), so compare only the Device Class bits (`& 0x001fff == 0x0414`).
  2. Persistent `NoInputNoOutput` pairing agent: exported directly over D-Bus (`org.bluez.Agent1` at `/org/bluestreamer/agent` via `dbus-fast`) and registered with `org.bluez.AgentManager1` — auto-authorizes `AuthorizeService`, `RequestAuthorization`, and `RequestConfirmation`. Trust the turntable once paired so reconnects need no agent.
  3. Headless WirePlumber audio needs seat monitoring disabled (`0.4.x`: `bluez_monitor.properties["with-logind"] = false` in `~/.config/wireplumber/bluetooth.lua.d/51-bluez-config.lua`; `0.5.x+`: `wireplumber.profiles = { main = { monitor.bluez.seat-monitoring = disabled } }`), `loginctl enable-linger <user>`, and membership in the `audio` group for local 3.5 mm output (restart user session or reboot so PipeWire sees real hardware instead of `Dummy Output`).
  4. `pw-record ... -` outputs **raw `s16le` PCM** (no WAV header); `Mp3Encoder` (`src/bluestreamer/encoder.py`) resamples `s16` → `libmp3lame` frame format via PyAV `AudioResampler` and muxes frame-synced MP3 (`id3v2_version=0`, `write_xing=0`).
  5. Do **not** add `from __future__ import annotations` in `src/bluestreamer/bluez.py`: `dbus-fast` inspects `@method()` type annotations directly.

## Layout & CLI

- Entry point: `bluestreamer [--config PATH] {list|show|sink|connect|stream}` (`src/bluestreamer/cli.py`, installed editable via `uv tool install --editable .`; also runnable via `uv run bluestreamer` / `uv run python -m bluestreamer`).
- Modules:
  - `src/bluestreamer/bluez.py`: BlueZ D-Bus client + `NoInputNoOutput` `org.bluez.Agent1` pairing agent (`dbus-fast`). Reads `MediaTransport1.Codec` directly for `/status`.
  - `src/bluestreamer/encoder.py`: In-process streaming MP3 encoder (`Mp3Encoder`, PyAV `av` + `AudioResampler`, no `ffmpeg` binary).
  - `src/bluestreamer/player.html`: customizable offline-friendly vinyl turntable player (served fresh with `Cache-Control: no-store`, 5 Hz **SSE** `EventSource("/events")` updates, live stereo L/R dBFS level meter, macOS `MediaSession` controls, **Reconnect** button calling `POST /reconnect`, and collapsible **Stats & details** drawer with inline SVG bitrate sparkline).
- Config: generic `config.example.toml` (copied to gitignored repo-root `config.toml` by `setup.sh` or manually via `cp config.example.toml config.toml`, loaded via stdlib `tomllib`, override via `--config` or `BLUESTREAMER_CONFIG`): `[device]` (`name`, optional `mac`, `class`), `[stream]` (`host`, `port`, `bitrate`, `rate`, `wait`, optional `source`), `[ui]` (`title`, `subtitle`, `label_top`, `label_bottom`).
- Scripts:
  - `check.sh`: read-only preflight check (BlueZ config, live class bits `& 0x1fff`, PipeWire/WirePlumber, `Linger`, `audio` group, `config.toml`, `bluestreamer.service`, `pw-cli`/`pw-record`, optional legacy CLI tools, `wpctl status`).
  - `setup.sh`: backs up original settings to `~/.local/state/bluestreamer/backups/<UTC>/`, appends output to gitignored `setup.log`, applies `main.conf` (`Name`, `Class`, `FastConnectable`), `no-hostname-plugin.conf` drop-in, `Linger`, WirePlumber override (`0.4.x` Lua or `0.5.x+` SPA-JSON `wireplumber.profiles.main`), `audio` group, `uv tool install --editable`, repo-root `config.toml` (if missing), and `~/.config/systemd/user/bluestreamer.service` (`bluestreamer stream --wait`). Supports `--dry-run`, `--skip-audio-group`, `--skip-install`, `--skip-service`, `--name`, `--reset`, and `--restore <backup-dir>`.
  - `update.sh`: pulls (`--ff-only`), reads `.python-version` dynamically, runs `uv tool install --python <ver> --editable --force`, and restarts `bluestreamer.service` if installed. Supports `--dry-run`, `--skip-pull`, and `--skip-restart`.
- `sink`: checks Device Class bits (`0x0414`) + `Audio Sink` (`0000110b`) UUID via BlueZ D-Bus, enables power/pairable/discoverable, runs in-process `NoInputNoOutput` D-Bus `Agent1`.
- `connect`: reconnects to a paired device via BlueZ D-Bus (uses explicit `MAC`, `--name`, single paired device, or `[device]` in `config.toml`; optional `--trust`).
- `stream`: supports `--wait`/`--no-wait` (24/7 HTTP server that auto-attaches when `bluez_input.*` appears and clears `source` immediately on disconnect); reads `pw-record` raw `s16le` PCM → computes peak L/R + RMS dBFS levels → in-process PyAV `Mp3Encoder` → `ThreadingHTTPServer` fan-out (`/` player page, `/events` 5 Hz SSE stream, `/status` JSON with TTL-cached BlueZ D-Bus stats + codec + `levels`, `POST /reconnect`, `/stream.mp3`, default port `8099`).
