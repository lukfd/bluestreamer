# bluestreamer

Python CLI project managed with `uv` (`>=3.12`, stdlib-only currently) to receive Bluetooth audio from a vinyl turntable and stream it. See `findings.md` for full research notes.

## Hardware

- **Turntable:** iLive **ITTB401DW** (FCC ID `2ATT8ITTB401DW`, Nov 2021) — built-in Bluetooth **transmitter** (A2DP Source, SBC only documented, no screen/PIN), line-level **RCA Aux Out** (built-in RIAA preamp), AC 12V ~ 300mA power.
- **Server (`lucaone`):** Lenovo ThinkCentre M93p (`10AA0022US`), i5-4570T, 8 GB DDR3, **Ubuntu 24.04.4 LTS**.
  - Bluetooth: Intel Centrino Wireless-N 2230 (**BT 4.0**, `Version: 0x06`). Already `Powered`, `Discoverable`, `Pairable`, advertising `UUID: Audio Sink (0000110b)`, currently `Class: 0x006c0104` (desktop).
  - Audio: `card0` Intel PCH HDA (Front/Rear Mic, Front Headphone 3.5 mm), `card1` HDMI/DP.
- **Client:** MacBook Air M5 — no native macOS A2DP Sink support.

## Decisions & Key Findings

- **Recommended path:** Pair turntable → `lucaone` (A2DP Sink via **PipeWire + WirePlumber** with `libspa-0.2-bluetooth`, or lighter **`bluez-alsa`**), then play locally or re-stream over LAN to the Mac (FFmpeg + Icecast, Snapcast, or AirPlay/RAOP).
- **`lucaone` gotchas:**
  1. Set `Class = 0x240414` (Loudspeaker) in `/etc/bluetooth/main.conf` so the turntable treats it as a speaker (not `0x006c0104` desktop).
  2. Keep a persistent `NoInputNoOutput` pairing agent running for SSP "Just Works" pairing (one-shot `bluetoothctl agent ...` exits immediately).
  3. Ubuntu 24.04 ships WirePlumber 0.4.x — headless audio needs `logind` seat monitoring disabled + `sudo loginctl enable-linger luca` (or use `bluez-alsa`).
- **Mac direct Bluetooth (workaround):** `nathanblatter/mini-speakers` (user-space A2DP 1.3 Sink, SIP stays on), but relies on private `CBClassicManager` APIs / undocumented prefs and may break on macOS updates (verified on macOS 27.0.1).
- **Wired fallback:** RCA Aux Out → USB audio interface with stereo line-in (do not use `lucaone`'s mic-level jacks).

## Layout & CLI

- Entry point: `uv run bluestreamer {list|show|sink}` (`src/bluestreamer/cli.py`, also runnable via `uv run python -m bluestreamer`).
- `sink` checks BlueZ `Class = 0x240414` (and `/etc/bluetooth/main.conf`) plus the `Audio Sink` (`0000110b`) UUID, powers on / enables pairable + discoverable, and runs a persistent `NoInputNoOutput` pairing agent (`bt-agent` if available, else interactive `bluetoothctl`).
- Next step (not yet built): audio capture / LAN re-streaming from PipeWire (`bluez_input.<MAC>`) or `bluez-alsa`.
