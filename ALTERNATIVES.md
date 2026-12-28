# Open-Source Alternatives to `bluestreamer`

Survey of similar open-source projects on GitHub (checked December 2026) that handle Bluetooth A2DP sink → LAN HTTP/MP3 streaming, turntable network streaming, or PipeWire/BlueZ audio bridging.

## Closest Matches (Bluetooth A2DP Sink → LAN HTTP / Streaming)

| Repository | Language | Stars | Stack / Notes |
| --- | --- | --- | --- |
| [ozonorg/raspaudiostreamer](https://github.com/ozonorg/raspaudiostreamer) | — | 0 | Turns a Raspberry Pi into a Bluetooth A2DP audio sink with HTTP MP3 stream output. Uses the traditional `ffmpeg` / `icecast` stack rather than an in-process encoder. |
| [Hellmy/bluetooth-darkice-icecast](https://github.com/Hellmy/bluetooth-darkice-icecast) | — | — | Streams audio-in (including Bluetooth dongle input) on demand over HTTP using `DarkIce` + `Icecast`. |
| [rflament/VinylStreamCast](https://github.com/rflament/VinylStreamCast) | Python | 2 | Captures audio from a Bluetooth-connected vinyl turntable on a Raspberry Pi and streams it to Google Nest speakers using `DarkIce` + Cast. |

## Turntable-to-LAN / Wi-Fi Streamers (Mostly USB / Line-In)

| Repository | Language | Stars | Stack / Notes |
| --- | --- | --- | --- |
| [palavido-dev/vinyl-airplay](https://github.com/palavido-dev/vinyl-airplay) | Python (FastAPI) | 38 | Active Raspberry Pi vinyl jukebox that records and recognizes vinyl (Chromaprint) and streams to AirPlay and Bluetooth speakers. |
| [nandokawka/Turntable-to-Sonos-Bose-Bluetooth-or-internet-radio-with-Raspberry-Pi](https://github.com/nandokawka/Turntable-to-Sonos-Bose-Bluetooth-or-internet-radio-with-Raspberry-Pi) | Dockerfile | 9 | Broadcasts a turntable as a local Icecast internet-radio MP3 stream for Sonos, Bose, or other smart speakers. |
| [kopiro/turntable2sonos](https://github.com/kopiro/turntable2sonos) | — | — | Plug-and-play package to stream a turntable via Icecast so wireless systems like Sonos can play the local web radio URL. |
| [mojikosu/vinylstation](https://github.com/mojikosu/vinylstation) | — | — | Raspberry Pi web radio engine for vinyl using Icecast/HLS, plus automatic track metadata lookup. |
| [38decibel/turntable-mqtt-bridge](https://github.com/38decibel/turntable-mqtt-bridge) | — | — | USB turntable → `DarkIce` + `Icecast` with RMS silence/spin detection, MQTT, and Home Assistant integration. |
| [tdionne/turntable-airplay-sender](https://github.com/tdionne/turntable-airplay-sender) | — | — | USB turntable bridge with auto-play detection and a web UI, targeting AirPlay and Sonos. |
| [ratiner/turntable-streamer](https://github.com/ratiner/turntable-streamer) | Rust | 1 | Uses PipeWire to stream a turntable to AirPlay, local sound cards, Bluetooth, and other network outputs. |

## General-Purpose LAN Audio / PipeWire Bridges

| Repository | Notes |
| --- | --- |
| [badaix/snapcast](https://github.com/badaix/snapcast) | Most mature option for synchronized multi-room LAN audio (supports PipeWire input), using a custom TCP protocol + clients rather than a browser-friendly `/stream.mp3`. |
| [amini-allight/netpw](https://github.com/amini-allight/netpw) | PipeWire-native network audio server/client that can stream raw or compressed audio over TCP/HTTP. |
| [gimesketvirtadieni/slimstreamer](https://github.com/gimesketvirtadieni/slimstreamer) | Headless multi-source streamer for Debian/Raspberry Pi combining Bluetooth, AirPlay, and Snapcast. |

## How `bluestreamer` Differs

Most existing GitHub projects either expect a **USB/line-in turntable** or glue together **Icecast + DarkIce/FFmpeg + `bluetoothctl`**. Very few combine all of the following in a single small Python repo:

- BlueZ D-Bus pairing and Device Class workarounds (`--noplugin=hostname`, in-process `NoInputNoOutput` `org.bluez.Agent1`)
- PipeWire capture (`pw-record` raw `s16le` PCM)
- In-process MP3 encoding via PyAV (`libmp3lame`, no `ffmpeg` or `icecast` binary)
- Built-in HTTP fan-out server with idle sleep, SSE status updates, and reconnect controls
- Browser- and TV-friendly vinyl turntable player UI
