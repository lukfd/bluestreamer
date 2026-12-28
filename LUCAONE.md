# Bluetooth Turntable Streaming Findings

Research notes on receiving Bluetooth audio from the **iLive ITTB401DW** turntable on either the **Lenovo ThinkCentre M93p (`lucaone`)** or a **MacBook Air M5**, and how that maps to this repository (`bluestreamer`).

## TL;DR

- **`lucaone` (Lenovo, Ubuntu 24.04.5 LTS) is ready for this natively.** Its Bluetooth 4.0 adapter and BlueZ stack already advertise `Audio Sink (0000110b)` and support A2DP Sink without OS hacks.
- **MacBook Air M5 cannot receive Bluetooth audio natively.** macOS only acts as an A2DP Source (sending audio out). There is one notable open-source user-space workaround (`mini-speakers`), though it depends on private Apple APIs and can break on macOS updates.
- **Best overall architecture:** Pair the turntable to **`lucaone`** as a Bluetooth A2DP Sink, then either play locally out of `lucaone` or re-stream the audio over the LAN (HTTP/Icecast, Snapcast, or AirPlay/RAOP) to the MacBook Air M5.

---

## Hardware & Specs

### Turntable — iLive ITTB401DW
Source: `turn_table.txt` (FCC ID: `2ATT8ITTB401DW`, manufactured Nov 2021)
- **Bluetooth role:** Built-in **Bluetooth transmitter** (A2DP Source). It sends audio out to speakers/headphones; it cannot receive audio from a phone or computer.
- **Codec:** Standard baseline **SBC** (no aptX, aptX HD, or AAC listed in product documentation).
- **Pairing flow:** Put the receiver in pairing mode first, then press and hold **Pair** on the turntable. Indicator flashes blue while searching and turns solid blue when connected. Because the turntable has no screen, it relies on standard SSP/Just Works pairing and device discovery.
- **Wired output:** Built-in **RCA Aux Out** (line-level, integrated RIAA preamp).
- **Power:** AC 12V ~ 300mA (AC-to-AC adapter, not DC).

### Lenovo Server — `lucaone`
Source: `lenovo.txt`
- **Model / OS:** Lenovo ThinkCentre M93p (`10AA0022US`), Intel Core i5-4570T, 8 GB DDR3, **Ubuntu 24.04.4 LTS (Noble Numbat)**.
- **Bluetooth adapter:** Intel Centrino Wireless-N 2230 (`Centrino Bluetooth Wireless Transceiver`, `Manufacturer: 0x0002`, `Version: 0x06` = **Bluetooth 4.0** — supports A2DP/SBC).
- **Current BlueZ state (`bluetoothctl show`):**
  - `Powered: yes`
  - `Discoverable: yes` (`DiscoverableTimeout: 0`)
  - `Pairable: yes`
  - `Roles: central`, `peripheral`
  - **`UUID: Audio Sink (0000110b-0000-1000-8000-00805f9b34fb)`** — already advertised.
  - `UUID: Audio Source (0000110a-...)`, AVRCP (`0000110e` / `0000110c`), HFP (`0000111e` / `0000111f`).
  - `Class: 0x006c0104` — generic desktop workstation with audio/telephony service bits.
- **Audio hardware:**
  - `card0`: Intel PCH HDA (Front Mic, Rear Mic, Front Headphone 3.5 mm jack).
  - `card1`: Intel HDMI/DP (`pcm=3`, `pcm=7`, `pcm=8`).

### MacBook Air M5
- **Native A2DP Sink:** Not supported. CoreAudio and CoreBluetooth expose no public API for receiving Bluetooth audio.

---

## Option 1: Lenovo (`lucaone`) as A2DP Receiver *(Recommended)*

Linux/BlueZ supports A2DP Sink natively, making `lucaone` the most reliable and hack-free receiver.

### Open-Source Audio Stacks
1. **PipeWire + WirePlumber** *(Ubuntu 24.04 default)*
   - Requires `libspa-0.2-bluetooth` (plus `pipewire`, `pipewire-pulse`, `wireplumber`, `pulseaudio-utils`).
   - Incoming audio from a Bluetooth transmitter appears as a **capture/input source** (`bluez_input.<MAC>`), *not* `bluez_output` (which is for sending audio *to* Bluetooth speakers).
   - Can route to `lucaone`'s 3.5 mm jack (`card0`), record to FLAC/WAV, or feed a LAN streaming server.
2. **`bluez-alsa` (`bluez-alsa-utils`)**
   - Lighter headless alternative that bypasses PipeWire/PulseAudio and exposes Bluetooth audio directly as ALSA PCMs.
   - Run `bluealsa -p a2dp-sink` and consume the incoming audio with `bluealsa-aplay` (for local playback) or capture tools/FFmpeg.

### Three Headless / Pairing Gotchas on `lucaone`
1. **Device Class (`0x006c0104` → `0x240414`)**
   - `0x006c0104` advertises `lucaone` as a desktop computer. Some standalone turntable transmitters filter strictly for speaker/headphone classes and ignore computers.
   - In `/etc/bluetooth/main.conf` under `[General]`, set:
     ```ini
     Class = 0x240414
     FastConnectable = true
     ```
     (`0x240414` = Audio/Video — Loudspeaker), then run `sudo systemctl restart bluetooth`.
2. **Headless Pairing Agent (`NoInputNoOutput`)**
   - Neither the iLive turntable nor a headless server has a screen to confirm a PIN.
   - A `NoInputNoOutput` agent must be **actively running** during pairing so SSP "Just Works" succeeds. (A one-shot `bluetoothctl agent NoInputNoOutput` command exits immediately and unregisters the agent.)
   - Options: keep an interactive `bluetoothctl` session open, run a persistent agent daemon (e.g., `bt-agent -c NoInputNoOutput` from `bluez-tools`), or register a BlueZ D-Bus agent directly in code.
3. **WirePlumber Seat Monitoring on Headless Ubuntu 24.04**
   - Ubuntu 24.04 ships WirePlumber `0.4.x` (note: `0.4.x` uses Lua configuration; `0.5.x` uses SPA-JSON/conf).
   - By default, WirePlumber's `logind` seat monitoring restricts Bluetooth audio devices to active graphical sessions, so Bluetooth audio nodes may not appear over SSH.
   - Fix by disabling `monitor.bluez.seat-monitoring` (or `bluez_monitor` seat monitoring depending on the exact 0.4.x configuration layout) and enabling user lingering:
     ```bash
     sudo loginctl enable-linger luca
     ```
   - Alternatively, `bluez-alsa` avoids `logind`/PipeWire seat restrictions altogether.

### Things Worth Building on `lucaone`
- **Vinyl-over-LAN to the MacBook Air M5:** Capture the A2DP Sink audio and re-stream over Wi-Fi/Ethernet via **FFmpeg + Icecast** (HTTP MP3/FLAC stream), **Snapcast** (multi-room sync), or **AirPlay/RAOP**. The Mac just plays a standard network stream with no Bluetooth hacks.
- **Auto-connect & status UI:** Listen for BlueZ D-Bus connection events so turning on/pairing the turntable automatically starts playback, streaming, or FLAC recording, with a small web UI showing connection state, stream URL, and level meters.

---

## Option 2: MacBook Air M5 Directly via Bluetooth *(Workaround)*

- **Open-source project:** [`nathanblatter/mini-speakers`](https://github.com/nathanblatter/mini-speakers)
- **How it works:** Runs a user-space **A2DP 1.3 Sink** (SBC and AAC-LC decoded via FFmpeg) and **AVRCP 1.6 Target** on Apple Silicon Macs with **System Integrity Protection (SIP) enabled**. It advertises Bluetooth Loudspeaker class `0x240414` and outputs decoded audio through CoreAudio.
- **Caveats:**
  - Works by method-swizzling private CoreBluetooth (`CBClassicManager`) interfaces to intercept AVDTP/AVRCP L2CAP socket descriptors and toggling undocumented `com.apple.MobileBluetooth.debug` preferences.
  - Project documentation notes verification on **macOS 27.0.1** on a single machine, and warns that **minor or major macOS updates can break compatibility**.
  - Interesting for experimentation, but less dependable than using `lucaone` as an always-on receiver.

---

## Option 3: Wired Fallback *(Highest Audio Quality)*

If SBC compression or Bluetooth pairing quirks become frustrating, the turntable's line-level **RCA Aux Out** (built-in RIAA preamp) can connect to a **USB audio interface with stereo line-in** on either the Mac or `lucaone`.
- Avoid plugging line-level RCA directly into `lucaone`'s built-in front/rear mic jacks, which are intended for mic-level inputs.

---

## Live Deployment on `lucaone`

- **Host:** Lenovo ThinkCentre M93p (`10AA0022US`), Intel Core i5-4570T, 8 GB DDR3, **Ubuntu 24.04.5 LTS**.
- **Bluetooth:** Intel Centrino Wireless-N 2230 (**BT 4.0**, `Version: 0x06`, BlueZ `5.72`), `Name = lucaone`, live `Class: 0x006c0414` (`Audio/Video, Loudspeaker` bits `0x0414` with dynamic upper service bits), `Audio Sink (0000110b)` advertised.
- **Audio:** PipeWire `1.0.5` + WirePlumber `0.4.17` + `libspa-0.2-bluetooth`; `card0` Intel PCH HDA (`ALC3239 Analog`, Front Headphone 3.5 mm), `card1` HDMI/DP.
- **Turntable:** advertises as **`ITTB401`**, MAC **`00:00:00:98:77:69`**, `Modalias: bluetooth:v05D6p000Ad0240`, PipeWire node **`bluez_input.00_00_00_98_77_69.2`**.
- **Working pipeline (live-verified):** `ITTB401` (`00:00:00:98:77:69`, SBC) → BlueZ A2DP Sink → PipeWire (`bluez_input.00_00_00_98_77_69.2`) → both `ALC3239 Analog` (3.5 mm jack) and `pw-record` (raw `s16le`) → PyAV (`av` `libmp3lame`, in-process MP3) → `ThreadingHTTPServer` on **`http://lucaone.local:8099/`** (`/stream.mp3`). Avoid port `8080` (forwarded on router).
- **Samsung TV (Tizen):** use **`http://192.168.1.2:8099/`** (or `/stream.mp3`) since Tizen often fails to resolve `.local` mDNS hostnames. The UI uses a separate `player.css` with older-Chromium fallbacks, D-pad `:focus` outlines, a `>= 1400px` TV layout, and a **Fireplace** toggle button on the stage.
- **Install path:** cloned at `~/git/bluestreamer`, installed editable via `uv tool install --editable .`, managed by `~/.config/systemd/user/bluestreamer.service` running `bluestreamer stream --wait`.

### Gotchas applied by `setup.sh`
1. **Disable BlueZ `hostname` plugin:** set `Name = lucaone`, `Class = 0x240414`, and `FastConnectable = true` under `[General]` in `/etc/bluetooth/main.conf` **and** add `/etc/systemd/system/bluetooth.service.d/no-hostname-plugin.conf` (`bluetoothd --noplugin=hostname`). Otherwise `systemd-hostnamed` (`Chassis: desktop`) overrides `Class` back to `0x0104` (Desktop workstation), and `ITTB401` ignores `lucaone`.
2. **Headless WirePlumber `0.4.17` & `audio` group:** set `bluez_monitor.properties["with-logind"] = false` in `~/.config/wireplumber/bluetooth.lua.d/51-bluez-config.lua`, run `sudo loginctl enable-linger luca`, add `luca` to `audio`, and restart the user session with `sudo loginctl terminate-user luca` (keeps Docker running) or reboot so PipeWire sees `ALC3239 Analog` instead of `Dummy Output`.
3. **Trust once paired:** trust `00:00:00:98:77:69` so reconnects need no pairing agent.

### Personal `config.toml` (`~/git/bluestreamer/config.toml`)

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

### Quick Commands

```bash
# Preflight check from Mac over SSH
ssh luca@lucaone.local 'bash -l -s' < check.sh

# Trust after first-time pairing
bluetoothctl trust 00:00:00:98:77:69

# Reconnect
bluestreamer connect 00:00:00:98:77:69 --trust
bluestreamer connect --name ITTB401

# Reset BT adapter if reconnect fails with br-connection-page-timeout after a reboot
bluetoothctl power off && sleep 1 && bluetoothctl power on && bluestreamer connect 00:00:00:98:77:69

# Manual stream override
bluestreamer stream --source bluez_input.00_00_00_98_77_69.2 --port 8099 --bitrate 192k --rate 44100

# Mute local 3.5 mm jack while listening over HTTP
wpctl set-mute @DEFAULT_AUDIO_SINK@ 1
```
