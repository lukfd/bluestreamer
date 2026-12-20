# bluestreamer

Python CLI project managed with `uv` (`>=3.14`, stdlib-only currently) to receive Bluetooth audio from a vinyl turntable and stream it. See `findings.md` for full research notes.

## Hardware

- **Turntable:** iLive **ITTB401DW** (FCC ID `2ATT8ITTB401DW`, Nov 2021) — built-in Bluetooth **transmitter** (A2DP Source, SBC only documented, no screen/PIN), line-level **RCA Aux Out** (built-in RIAA preamp), AC 12V ~ 300mA power. Advertises as **`ITTB401`**, MAC **`00:00:00:98:77:69`**, `Modalias: bluetooth:v05D6p000Ad0240`.
- **Server (`lucaone`):** Lenovo ThinkCentre M93p (`10AA0022US`), i5-4570T, 8 GB DDR3, **Ubuntu 24.04.5 LTS**.
  - Bluetooth: Intel Centrino Wireless-N 2230 (**BT 4.0**, `Version: 0x06`, BlueZ `5.72`), `Name = lucaone`, live `Class: 0x006c0414` (`Audio/Video, Loudspeaker` bits `0x0414` with dynamic upper service bits), `Audio Sink (0000110b)` advertised.
  - Audio: PipeWire `1.0.5` + WirePlumber `0.4.17` + `libspa-0.2-bluetooth` + `ffmpeg` (`/usr/bin/ffmpeg`); `card0` Intel PCH HDA (`ALC3239 Analog`, Front Headphone 3.5 mm), `card1` HDMI/DP.
- **Client:** MacBook Air M5 — no native macOS A2DP Sink support; plays the HTTP MP3 LAN stream in Safari/Chrome.

## Decisions & Key Findings

- **Working pipeline (live-verified):** `ITTB401` (`00:00:00:98:77:69`, SBC) → BlueZ A2DP Sink → PipeWire (`bluez_input.00_00_00_98_77_69.2`) → both `ALC3239 Analog` (3.5 mm jack) and `pw-record` (raw `s16le`) → `ffmpeg` (MP3) → built-in `ThreadingHTTPServer` on `http://lucaone.local:8099/` (`/stream.mp3`). Avoid port `8080` (forwarded on router).
- **`lucaone` gotchas (all handled by `setup.sh` / `cli.py`):**
  1. Set `Name = lucaone`, `Class = 0x240414`, and `FastConnectable = true` under `[General]` in `/etc/bluetooth/main.conf` **and** disable BlueZ's `hostname` plugin via `/etc/systemd/system/bluetooth.service.d/no-hostname-plugin.conf` (`bluetoothd --noplugin=hostname`). Otherwise `systemd-hostnamed` (`Chassis: desktop`) overrides `Class` back to `0x0104` (Desktop workstation), and `ITTB401` ignores `lucaone`. PipeWire dynamically ORs upper service bits (`0x6c0000`), so compare only the Device Class bits (`& 0x001fff == 0x0414`).
  2. Persistent `NoInputNoOutput` pairing agent: launch `bluetoothctl --agent NoInputNoOutput`, wait for `Agent registered` before sending `default-agent`, and read unbuffered chunks to auto-reply `yes` to `(yes/no): ` prompts (no trailing newline) such as `Authorize service`. Trust `00:00:00:98:77:69` once paired so reconnects need no agent.
  3. Ubuntu 24.04 ships WirePlumber `0.4.17` — headless audio needs `bluez_monitor.properties["with-logind"] = false` in `~/.config/wireplumber/bluetooth.lua.d/51-bluez-config.lua`, `sudo loginctl enable-linger luca`, and `luca` in the `audio` group (restart user session with `sudo loginctl terminate-user luca` or reboot so PipeWire sees `ALC3239 Analog` instead of `Dummy Output`).
  4. `pw-record ... -` outputs **raw `s16le` PCM** (no WAV header), so `ffmpeg` must be given `-f s16le -ar 44100 -ac 2 -i pipe:0`.
- **Mac direct Bluetooth (workaround):** `nathanblatter/mini-speakers` (user-space A2DP 1.3 Sink, SIP stays on), but relies on private `CBClassicManager` APIs / undocumented prefs and may break on macOS updates (verified on macOS 27.0.1).
- **Wired fallback:** RCA Aux Out → USB audio interface with stereo line-in (do not use `lucaone`'s mic-level jacks).

## Layout & CLI

- Entry point: `bluestreamer [--config PATH] {list|show|sink|connect|stream}` (`src/bluestreamer/cli.py`, installed editable on `lucaone` from `~/git/bluestreamer` via `uv tool install --editable .`; also runnable via `uv run bluestreamer` / `uv run python -m bluestreamer`).
- Config & UI:
  - `config.example.toml` (copied to `~/.config/bluestreamer/config.toml` by `setup.sh`, loaded via stdlib `tomllib`, override via `--config` or `BLUESTREAMER_CONFIG`): `[device]` (`name`, optional `mac`, `class`), `[stream]` (`host`, `port`, `bitrate`, `rate`, `wait`, optional `source`), `[ui]` (`title`, `subtitle`, `label_top`, `label_bottom`).
  - `src/bluestreamer/player.html`: customizable offline-friendly vinyl turntable player (served fresh with `Cache-Control: no-store`, collapsible **Stats & details** drawer with inline SVG bitrate sparkline, stream/Bluetooth/browser metrics from `/status`).
- Scripts:
  - `check.sh`: read-only preflight check (BlueZ config, live class bits `& 0x1fff`, PipeWire/WirePlumber, `Linger`, `audio` group, `config.toml`, `bluestreamer.service`, streaming tools, `wpctl status`).
  - `setup.sh`: backs up original settings to `~/.local/state/bluestreamer/backups/<UTC>/`, appends output to gitignored `setup.log`, applies `main.conf` (`Name`, `Class`, `FastConnectable`), `no-hostname-plugin.conf` drop-in, `Linger`, WirePlumber `0.4.x` override, `audio` group, `uv tool install --editable`, `~/.config/bluestreamer/config.toml` (if missing), and `~/.config/systemd/user/bluestreamer.service` (`bluestreamer stream --wait`). Supports `--dry-run`, `--skip-audio-group`, `--skip-install`, `--skip-service`, `--name`, `--reset`, and `--restore <backup-dir>`.
- `sink`: checks Device Class bits (`0x0414`) + `Audio Sink` (`0000110b`) UUID, enables power/pairable/discoverable, runs persistent `NoInputNoOutput` agent (`bt-agent` if available, else `bluetoothctl --agent NoInputNoOutput` with auto-`default-agent` and auto-`yes`).
- `connect`: reconnects to a paired device (uses explicit `MAC`, `--name`, single paired device, or `[device]` in `config.toml`; optional `--trust`).
- `stream`: supports `--wait`/`--no-wait` (24/7 HTTP server that auto-attaches when `bluez_input.*` appears and clears `source` immediately on disconnect); pipes `pw-record` (`s16le`) → `ffmpeg` (MP3) → `ThreadingHTTPServer` fan-out (`/` player page, `/status` JSON with TTL-cached BT/PipeWire stats, `/stream.mp3`, default port `8099`, unbuffered `os.read()` pump).
