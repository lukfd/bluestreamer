#!/usr/bin/env python3
"""CLI wrapper around BlueZ to configure a Linux host as an A2DP Audio Sink."""

from __future__ import annotations

import argparse
import http.server
import importlib.resources
import json
import os
import queue
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path
from typing import Any, Sequence

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "bluestreamer" / "config.toml"
DEFAULT_CLASS = "0x240414"  # Audio/Video — Loudspeaker
DEVICE_CLASS_MASK = 0x001FFF  # Major + Minor device class bits (ignores dynamic service bits)
DEFAULT_MAIN_CONF = Path("/etc/bluetooth/main.conf")
AUDIO_SINK_UUID = "0000110b"
DEFAULT_STREAM_PORT = 8099  # Avoid 8080 (forwarded on router)
DEFAULT_STREAM_BITRATE = "192k"
DEFAULT_SAMPLE_RATE = 44100
DEFAULT_CHANNELS = 2
WAIT_POLL_SECONDS = 2.0


def load_config(path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Load optional TOML config from ~/.config/bluestreamer/config.toml (or BLUESTREAMER_CONFIG)."""
    env_path = os.environ.get("BLUESTREAMER_CONFIG")
    cfg_path = path or (Path(env_path).expanduser() if env_path else DEFAULT_CONFIG_PATH)
    if not cfg_path.is_file():
        return {}
    try:
        with cfg_path.open("rb") as fh:
            raw = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        print(f"Warning: could not read config {cfg_path}: {exc}", file=sys.stderr)
        return {}
    return {k: v for k, v in raw.items() if isinstance(v, dict)}


def _cfg_get(cfg: dict[str, dict[str, Any]], section: str, key: str, default: Any = None) -> Any:
    return cfg.get(section, {}).get(key, default)

CLASS_LINE_RE = re.compile(r"^\s*Class:\s*(0x[0-9a-fA-F]+)", re.MULTILINE)
DEVICE_LINE_RE = re.compile(r"^\s*Device\s+([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})\s+(.*)$")
NODE_NAME_RE = re.compile(r'^\s*node\.name\s*=\s*"([^"]+)"', re.MULTILINE)
SECTION_RE = re.compile(r"^\s*\[([^\]]+)\]\s*$")
KV_CLASS_RE = re.compile(r"^\s*Class\s*=\s*(0x[0-9a-fA-F]+|[0-9]+)\s*(?:#.*)?$")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def parse_hex_class(value: str) -> int:
    """Validate and parse a Bluetooth device class value (hex or decimal)."""
    try:
        parsed = int(value, 0)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"Invalid Bluetooth device class {value!r}; expected hex like {DEFAULT_CLASS}"
        ) from exc
    if not (0 <= parsed <= 0xFFFFFF):
        raise argparse.ArgumentTypeError(
            f"Bluetooth device class {value!r} out of 24-bit range (0x000000–0xFFFFFF)"
        )
    return parsed


def format_class(value: int) -> str:
    return f"0x{value:06x}"


def positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Expected a positive integer, got {value!r}") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError(f"Expected a positive integer, got {parsed}")
    return parsed


def require_binary(name: str) -> str:
    path = shutil.which(name)
    if not path:
        print(f"Error: required command '{name}' was not found on PATH.", file=sys.stderr)
        sys.exit(127)
    return path


def run_bluetoothctl(*args: str, capture: bool = False) -> subprocess.CompletedProcess[str]:
    require_binary("bluetoothctl")
    return subprocess.run(
        ["bluetoothctl", *args],
        check=True,
        text=True,
        capture_output=capture,
    )


def parse_adapter_info(output: str) -> dict[str, object]:
    """Extract key fields from `bluetoothctl show` output."""
    clean = strip_ansi(output)

    class_match = CLASS_LINE_RE.search(clean)
    device_class = int(class_match.group(1), 16) if class_match else None

    def yes_no(field: str) -> bool | None:
        match = re.search(rf"^\s*{re.escape(field)}:\s*(yes|no)\b", clean, re.MULTILINE | re.IGNORECASE)
        if not match:
            return None
        return match.group(1).lower() == "yes"

    return {
        "powered": yes_no("Powered"),
        "pairable": yes_no("Pairable"),
        "discoverable": yes_no("Discoverable"),
        "class": device_class,
        "has_audio_sink": AUDIO_SINK_UUID in clean.lower(),
    }


def read_main_conf_class(path: Path) -> int | None:
    """Return the active `Class = ...` value under [General] in main.conf, if readable."""
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return None

    in_general = False
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        section_match = SECTION_RE.match(line)
        if section_match:
            in_general = section_match.group(1).strip().lower() == "general"
            continue
        if in_general:
            kv_match = KV_CLASS_RE.match(raw_line)
            if kv_match:
                try:
                    return int(kv_match.group(1), 0)
                except ValueError:
                    return None
    return None


def device_class_matches(live_class: int | None, expected_class: int) -> bool:
    """Compare Major/Minor Device Class bits (BlueZ/PipeWire ORs dynamic service bits into the upper byte)."""
    if not isinstance(live_class, int):
        return False
    return (live_class & DEVICE_CLASS_MASK) == (expected_class & DEVICE_CLASS_MASK)


def check_adapter_state(expected_class: int, main_conf: Path, *, strict: bool = False) -> bool:
    """Check live BlueZ adapter state and `/etc/bluetooth/main.conf`; return True if healthy."""
    info = parse_adapter_info(run_bluetoothctl("show", capture=True).stdout)
    ok = True

    live_class = info["class"]
    if not device_class_matches(live_class if isinstance(live_class, int) else None, expected_class):
        ok = False
        found = format_class(live_class) if isinstance(live_class, int) else "unknown"
        print(
            f"Warning: adapter class is {found}, expected device class bits "
            f"0x{expected_class & DEVICE_CLASS_MASK:04x} (e.g. {format_class(expected_class)} Loudspeaker).",
            file=sys.stderr,
        )
        conf_class = read_main_conf_class(main_conf)
        if not device_class_matches(conf_class, expected_class):
            print(
                f"  Set the following under [General] in {main_conf}:\n"
                f"    Class = {format_class(expected_class)}\n"
                "    FastConnectable = true\n"
                "  Then run: sudo systemctl restart bluetooth",
                file=sys.stderr,
            )
        else:
            print(
                f"  {main_conf} already has Class = {format_class(expected_class)}; "
                "BlueZ's hostname plugin may be overriding it (try ./setup.sh).",
                file=sys.stderr,
            )

    if not info["has_audio_sink"]:
        ok = False
        print(
            f"Warning: Audio Sink UUID ({AUDIO_SINK_UUID}) not advertised by adapter.",
            file=sys.stderr,
        )

    if strict and not ok:
        print("Error: adapter check failed (--strict-class).", file=sys.stderr)
        sys.exit(1)

    return ok


def choose_agent_backend(requested: str) -> str:
    if requested == "bt-agent":
        require_binary("bt-agent")
        return "bt-agent"
    if requested == "bluetoothctl":
        require_binary("bluetoothctl")
        return "bluetoothctl"
    # auto
    if shutil.which("bt-agent"):
        return "bt-agent"
    require_binary("bluetoothctl")
    return "bluetoothctl"


def stop_process(proc: subprocess.Popen[str], *, send_quit: bool = False) -> None:
    if proc.poll() is not None:
        return
    if send_quit and proc.stdin and not proc.stdin.closed:
        try:
            proc.stdin.write("quit\n")
            proc.stdin.flush()
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=3)
            return
        except subprocess.TimeoutExpired:
            pass
    proc.terminate()
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=3)


def run_persistent_agent(backend: str, timeout: int | None) -> int:
    """Keep a NoInputNoOutput pairing agent running until interrupted or timed out."""
    stop_requested = False

    def handle_signal(_signum: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True

    prev_sigint = signal.signal(signal.SIGINT, handle_signal)
    prev_sigterm = signal.signal(signal.SIGTERM, handle_signal)

    proc: subprocess.Popen[str] | None = None
    send_quit = False
    try:
        if backend == "bt-agent":
            print("Starting persistent pairing agent: bt-agent -c NoInputNoOutput")
            proc = subprocess.Popen(
                ["bt-agent", "-c", "NoInputNoOutput"],
                start_new_session=True,
                text=True,
            )
        else:
            print("Starting persistent pairing agent via bluetoothctl --agent NoInputNoOutput")
            send_quit = True
            proc = subprocess.Popen(
                ["bluetoothctl", "--agent", "NoInputNoOutput"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                text=True,
                bufsize=1,
            )
            assert proc.stdin is not None and proc.stdout is not None

            def forward_and_promote(p: subprocess.Popen[str]) -> None:
                assert p.stdout is not None
                fd = p.stdout.fileno()
                promoted = False
                tail = ""
                last_auto_reply_len = -1
                while True:
                    try:
                        chunk = os.read(fd, 4096)
                    except OSError:
                        break
                    if not chunk:
                        break
                    text = chunk.decode("utf-8", errors="replace")
                    sys.stdout.write(text)
                    sys.stdout.flush()

                    tail = (tail + strip_ansi(text))[-512:]
                    lower = tail.lower()

                    if not promoted and "agent registered" in lower:
                        promoted = True
                        if p.stdin and not p.stdin.closed:
                            try:
                                p.stdin.write("default-agent\n")
                                p.stdin.flush()
                            except OSError:
                                pass

                    # bluetoothctl prints "(yes/no): " with no trailing newline; reply automatically
                    if "(yes/no):" in lower and len(tail) != last_auto_reply_len:
                        if any(
                            prompt in lower
                            for prompt in ("authorize service", "confirm passkey", "accept pairing")
                        ):
                            last_auto_reply_len = len(tail)
                            if p.stdin and not p.stdin.closed:
                                try:
                                    p.stdin.write("yes\n")
                                    p.stdin.flush()
                                except OSError:
                                    pass
                                # Clear matched prompt so subsequent prompts trigger again
                                tail = ""
                                last_auto_reply_len = -1

            reader = threading.Thread(target=forward_and_promote, args=(proc,), daemon=True)
            reader.start()

        print("Server is now discoverable. Put your record player into pairing mode now.")
        if timeout is not None:
            print(f"Keeping pairing agent active for {timeout}s (press Ctrl+C to stop early).")
        else:
            print("Keeping pairing agent active (press Ctrl+C to stop).")

        deadline = time.monotonic() + timeout if timeout is not None else None
        while not stop_requested:
            rc = proc.poll()
            if rc is not None:
                print(f"Pairing agent exited unexpectedly (code {rc}).", file=sys.stderr)
                return rc if rc != 0 else 1
            if deadline is not None and time.monotonic() >= deadline:
                print(f"Timeout of {timeout}s reached; stopping pairing agent.")
                return 0
            time.sleep(0.25)

        print("\nStopping pairing agent.")
        return 0
    finally:
        if proc is not None:
            stop_process(proc, send_quit=send_quit)
        signal.signal(signal.SIGINT, prev_sigint)
        signal.signal(signal.SIGTERM, prev_sigterm)


def cmd_list(args: argparse.Namespace) -> int:
    bt_args = ["devices"]
    if args.paired:
        bt_args.append("Paired")
    elif args.connected:
        bt_args.append("Connected")
    run_bluetoothctl(*bt_args)
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    run_bluetoothctl("show")
    if args.check:
        ok = check_adapter_state(args.device_class, args.main_conf, strict=False)
        if ok:
            print(f"\nAdapter check passed (Class {format_class(args.device_class)}, Audio Sink advertised).")
        else:
            return 1
    return 0


def parse_devices(output: str) -> list[tuple[str, str]]:
    """Parse `bluetoothctl devices [Paired|Connected]` output into (mac, name) pairs."""
    devices: list[tuple[str, str]] = []
    for raw_line in strip_ansi(output).splitlines():
        match = DEVICE_LINE_RE.match(raw_line)
        if match:
            devices.append((match.group(1).upper(), match.group(2).strip()))
    return devices


def find_bluez_input_nodes(pw_cli_output: str) -> list[str]:
    """Return PipeWire `bluez_input.*` node names from `pw-cli ls Node` output."""
    nodes = [name for name in NODE_NAME_RE.findall(pw_cli_output) if name.startswith("bluez_input.")]
    # Preserve order while deduplicating
    return list(dict.fromkeys(nodes))


def resolve_connect_target(
    devices: list[tuple[str, str]],
    *,
    mac: str | None = None,
    name_filter: str | None = None,
    preferred_name: str | None = None,
) -> tuple[str, str | None] | None:
    """Resolve which Bluetooth device to connect to."""
    if mac:
        normalized = mac.strip().upper()
        for dev_mac, dev_name in devices:
            if dev_mac == normalized:
                return dev_mac, dev_name
        return normalized, None

    if name_filter:
        needle = name_filter.lower()
        matches = [(m, n) for m, n in devices if needle in n.lower()]
        return matches[0] if len(matches) == 1 else None

    if len(devices) == 1:
        return devices[0]

    if preferred_name:
        needle = preferred_name.lower()
        matches = [(m, n) for m, n in devices if needle in n.lower()]
        if len(matches) == 1:
            return matches[0]
    return None


def cmd_connect(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    paired_out = run_bluetoothctl("devices", "Paired", capture=True).stdout
    devices = parse_devices(paired_out)

    mac_arg = args.mac or _cfg_get(cfg, "device", "mac")
    preferred_name = _cfg_get(cfg, "device", "name")
    target = resolve_connect_target(
        devices,
        mac=mac_arg,
        name_filter=args.name,
        preferred_name=str(preferred_name) if preferred_name else None,
    )
    if target is None:
        if not devices:
            print("No paired devices found. Pair first with: bluestreamer sink", file=sys.stderr)
        elif args.name:
            matches = [(m, n) for m, n in devices if args.name.lower() in n.lower()]
            if not matches:
                print(f"No paired device matching {args.name!r}.", file=sys.stderr)
            else:
                print(f"Multiple paired devices matched {args.name!r}:", file=sys.stderr)
                for m, n in matches:
                    print(f"  {m}  {n}", file=sys.stderr)
        else:
            print("Multiple paired devices found; specify a MAC, --name, or [device] in config.toml:", file=sys.stderr)
            for m, n in devices:
                print(f"  {m}  {n}", file=sys.stderr)
        return 1

    mac, name = target
    label = f"{name} ({mac})" if name else mac

    run_bluetoothctl("power", "on")
    if args.trust:
        print(f"Trusting {label}...")
        run_bluetoothctl("trust", mac)

    print(f"Connecting to {label}...")
    run_bluetoothctl("connect", mac)
    return 0


class _AudioBroadcaster:
    """Fan out live encoded MP3 chunks from a single pipeline to any number of HTTP clients."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: list[queue.Queue[bytes | None]] = []
        self._stopped = False
        self._started_at = time.monotonic()
        self._last_chunk_at: float | None = None
        self._bytes_total = 0
        self._chunks_total = 0
        self._dropped_chunks = 0
        self._peak_listeners = 0
        self._prev_bytes = 0
        self._prev_rate_at = self._started_at
        self._live_kbps = 0.0

    def subscribe(self) -> queue.Queue[bytes | None]:
        q: queue.Queue[bytes | None] = queue.Queue(maxsize=64)
        with self._lock:
            if self._stopped:
                q.put_nowait(None)
            else:
                self._clients.append(q)
                if len(self._clients) > self._peak_listeners:
                    self._peak_listeners = len(self._clients)
        return q

    def unsubscribe(self, q: queue.Queue[bytes | None]) -> None:
        with self._lock:
            if q in self._clients:
                self._clients.remove(q)

    def broadcast(self, chunk: bytes) -> None:
        now = time.monotonic()
        with self._lock:
            self._last_chunk_at = now
            self._bytes_total += len(chunk)
            self._chunks_total += 1
            dead: list[queue.Queue[bytes | None]] = []
            for q in self._clients:
                try:
                    q.put_nowait(chunk)
                except queue.Full:
                    # Drop stale audio for a slow client instead of blocking the live feed
                    self._dropped_chunks += 1
                    try:
                        q.get_nowait()
                        q.put_nowait(chunk)
                    except (queue.Empty, queue.Full):
                        dead.append(q)
            for q in dead:
                self._clients.remove(q)

    def snapshot(self) -> dict[str, object]:
        now = time.monotonic()
        with self._lock:
            dt = now - self._prev_rate_at
            if dt >= 0.5:
                if self._last_chunk_at is not None and (now - self._last_chunk_at) < 4.0:
                    self._live_kbps = ((self._bytes_total - self._prev_bytes) * 8.0) / (dt * 1000.0)
                else:
                    self._live_kbps = 0.0
                self._prev_bytes = self._bytes_total
                self._prev_rate_at = now
            active = (
                not self._stopped
                and self._last_chunk_at is not None
                and (now - self._last_chunk_at) < 4.0
            )
            last_chunk_ms = (
                round((now - self._last_chunk_at) * 1000)
                if self._last_chunk_at is not None
                else None
            )
            return {
                "active": active,
                "listeners": len(self._clients),
                "peak_listeners": self._peak_listeners,
                "uptime": int(now - self._started_at),
                "bytes": self._bytes_total,
                "chunks": self._chunks_total,
                "dropped_chunks": self._dropped_chunks,
                "live_kbps": round(self._live_kbps, 1),
                "last_chunk_ms": last_chunk_ms,
            }

    def close(self) -> None:
        with self._lock:
            self._stopped = True
            for q in self._clients:
                try:
                    q.put_nowait(None)
                except queue.Full:
                    pass
            self._clients.clear()


BLUEZ_NODE_MAC_RE = re.compile(r"^bluez_input\.([0-9A-Fa-f]{2}(?:_[0-9A-Fa-f]{2}){5})")
RSSI_RE = re.compile(r"RSSI return value:\s*(-?\d+)")


def _extract_mac_from_node(source_node: str | None) -> str | None:
    if not source_node:
        return None
    match = BLUEZ_NODE_MAC_RE.match(source_node)
    if not match:
        return None
    return match.group(1).replace("_", ":").upper()


class _BluetoothStatsCache:
    """Read-only, TTL-cached Bluetooth device info for the /status nerdy stats panel."""

    def __init__(self, source_node: str | None = None, ttl: float = 5.0) -> None:
        self._mac = _extract_mac_from_node(source_node)
        self._ttl = ttl
        self._lock = threading.Lock()
        self._fetched_at = 0.0
        self._data: dict[str, object] = {"bt_mac": self._mac}

    def set_source(self, source_node: str | None) -> None:
        mac = _extract_mac_from_node(source_node)
        with self._lock:
            if mac != self._mac:
                self._mac = mac
                self._fetched_at = 0.0
                self._data = {"bt_mac": mac}

    def get(self) -> dict[str, object]:
        with self._lock:
            mac = self._mac
            if not mac:
                return {"bt_mac": None}
            if (time.monotonic() - self._fetched_at) < self._ttl:
                return dict(self._data)

        data: dict[str, object] = {
            "bt_mac": mac,
            "bt_name": None,
            "bt_connected": None,
            "bt_trusted": None,
            "bt_rssi": None,
            "bt_codec": None,
        }

        if shutil.which("bluetoothctl"):
            try:
                out = subprocess.run(
                    ["bluetoothctl", "info", mac],
                    check=False,
                    text=True,
                    capture_output=True,
                    timeout=1.5,
                ).stdout
                clean = strip_ansi(out)
                name_m = re.search(r"^\s*Name:\s*(.+)$", clean, re.MULTILINE)
                if name_m:
                    data["bt_name"] = name_m.group(1).strip()
                for field, key in (("Connected", "bt_connected"), ("Trusted", "bt_trusted")):
                    fm = re.search(rf"^\s*{field}:\s*(yes|no)\b", clean, re.MULTILINE | re.IGNORECASE)
                    if fm:
                        data[key] = fm.group(1).lower() == "yes"
            except (OSError, subprocess.SubprocessError):
                pass

        if shutil.which("hcitool"):
            try:
                out = subprocess.run(
                    ["hcitool", "rssi", mac],
                    check=False,
                    text=True,
                    capture_output=True,
                    timeout=1.5,
                ).stdout
                rm = RSSI_RE.search(out)
                if rm:
                    data["bt_rssi"] = int(rm.group(1))
            except (OSError, subprocess.SubprocessError):
                pass

        if shutil.which("pw-cli"):
            try:
                out = subprocess.run(
                    ["pw-cli", "ls", "Node"],
                    check=False,
                    text=True,
                    capture_output=True,
                    timeout=1.5,
                ).stdout
                cm = re.search(r"codec\s+([A-Za-z0-9_-]+)", out, re.IGNORECASE)
                if cm:
                    data["bt_codec"] = cm.group(1).upper()
            except (OSError, subprocess.SubprocessError):
                pass

        with self._lock:
            if self._mac == mac:
                self._data = data
                self._fetched_at = time.monotonic()
            return dict(data)


def _player_html() -> bytes:
    """Load the customizable player HTML from `src/bluestreamer/player.html`."""
    return importlib.resources.files("bluestreamer").joinpath("player.html").read_bytes()


def _detect_bluez_source(*, exit_on_error: bool = True) -> str | None:
    if exit_on_error:
        require_binary("pw-cli")
    elif not shutil.which("pw-cli"):
        return None
    try:
        proc = subprocess.run(["pw-cli", "ls", "Node"], check=True, text=True, capture_output=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        if exit_on_error:
            raise
        return None
    nodes = find_bluez_input_nodes(proc.stdout)
    if not nodes:
        if exit_on_error:
            print(
                "Error: no active bluez_input.* PipeWire node found. "
                "Make sure the turntable is connected (try: bluestreamer connect), or pass --wait.",
                file=sys.stderr,
            )
            sys.exit(1)
        return None
    if len(nodes) > 1:
        if exit_on_error:
            print("Multiple bluez_input.* nodes found; pass --source:", file=sys.stderr)
            for node in nodes:
                print(f"  {node}", file=sys.stderr)
            sys.exit(1)
        return nodes[0]
    return nodes[0]


def _make_stream_handler(
    broadcaster: _AudioBroadcaster,
    state: dict[str, str | None],
    bt_stats: _BluetoothStatsCache,
    bitrate: str,
    rate: int,
    display_host: str,
    ui_cfg: dict[str, Any],
):
    class StreamHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                # Read on each request so edits to player.html show up on refresh
                page = _player_html()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)
                return

            if path == "/status":
                payload = broadcaster.snapshot()
                payload.update(
                    {
                        "source": state.get("source"),
                        "format": "MP3",
                        "bitrate": bitrate,
                        "rate": rate,
                        "channels": DEFAULT_CHANNELS,
                        "host": display_host,
                        "ui": ui_cfg,
                    }
                )
                payload.update(bt_stats.get())
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path != "/stream.mp3":
                self.send_error(404, "Not Found")
                return

            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Connection", "close")
            self.end_headers()

            client_q = broadcaster.subscribe()
            try:
                while True:
                    chunk = client_q.get()
                    if chunk is None:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                broadcaster.unsubscribe(client_q)

        def log_message(self, format: str, *args: object) -> None:
            sys.stderr.write(f"[http] {self.address_string()} - {format % args}\n")

    return StreamHandler


def _terminate_procs(*procs: subprocess.Popen[bytes] | None) -> None:
    for proc in procs:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)


def cmd_stream(args: argparse.Namespace) -> int:
    require_binary("pw-record")
    require_binary("ffmpeg")

    cfg = load_config(args.config)
    source_override = args.source or _cfg_get(cfg, "stream", "source")
    host = args.host or str(_cfg_get(cfg, "stream", "host", "0.0.0.0"))
    port = args.port or int(_cfg_get(cfg, "stream", "port", DEFAULT_STREAM_PORT))
    bitrate = args.bitrate or str(_cfg_get(cfg, "stream", "bitrate", DEFAULT_STREAM_BITRATE))
    rate = args.rate or int(_cfg_get(cfg, "stream", "rate", DEFAULT_SAMPLE_RATE))
    if args.wait is not None:
        wait_mode = args.wait
    else:
        wait_mode = bool(_cfg_get(cfg, "stream", "wait", False))
    ui_cfg = cfg.get("ui", {})

    initial_source = source_override or _detect_bluez_source(exit_on_error=not wait_mode)

    broadcaster = _AudioBroadcaster()
    bt_stats = _BluetoothStatsCache(initial_source)
    state: dict[str, str | None] = {"source": initial_source}

    stop_event = threading.Event()
    active_procs_lock = threading.Lock()
    active_procs: list[subprocess.Popen[bytes] | None] = [None, None]

    def handle_signal(_signum: int, _frame: object) -> None:
        stop_event.set()

    prev_sigint = signal.signal(signal.SIGINT, handle_signal)
    prev_sigterm = signal.signal(signal.SIGTERM, handle_signal)

    server: http.server.ThreadingHTTPServer | None = None

    def run_capture_loop() -> None:
        announced_wait = False
        while not stop_event.is_set():
            src = source_override or _detect_bluez_source(exit_on_error=False)
            if not src:
                state["source"] = None
                bt_stats.set_source(None)
                if not wait_mode:
                    break
                if not announced_wait:
                    print("Waiting for a bluez_input.* PipeWire source...")
                    announced_wait = True
                stop_event.wait(WAIT_POLL_SECONDS)
                continue

            if wait_mode and source_override:
                # Verify an explicit --source node exists before launching pw-record
                try:
                    out = subprocess.run(
                        ["pw-cli", "ls", "Node"], check=False, text=True, capture_output=True, timeout=3
                    ).stdout
                    if f'"{src}"' not in out:
                        state["source"] = None
                        bt_stats.set_source(None)
                        if not announced_wait:
                            print(f"Waiting for PipeWire node {src}...")
                            announced_wait = True
                        stop_event.wait(WAIT_POLL_SECONDS)
                        continue
                except (OSError, subprocess.SubprocessError):
                    stop_event.wait(WAIT_POLL_SECONDS)
                    continue

            announced_wait = False
            state["source"] = src
            bt_stats.set_source(src)
            print(f"Capturing {src} (MP3 {bitrate}, {rate} Hz)")

            pw_cmd = [
                "pw-record",
                f"--target={src}",
                "--rate",
                str(rate),
                "--channels",
                str(DEFAULT_CHANNELS),
                "--format",
                "s16",
                "-",
            ]
            ff_cmd = [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "warning",
                "-f",
                "s16le",
                "-ar",
                str(rate),
                "-ac",
                str(DEFAULT_CHANNELS),
                "-i",
                "pipe:0",
                "-codec:a",
                "libmp3lame",
                "-b:a",
                bitrate,
                "-f",
                "mp3",
                "pipe:1",
            ]

            pw_proc = subprocess.Popen(pw_cmd, stdout=subprocess.PIPE, start_new_session=True)
            assert pw_proc.stdout is not None
            ff_proc = subprocess.Popen(
                ff_cmd,
                stdin=pw_proc.stdout,
                stdout=subprocess.PIPE,
                start_new_session=True,
            )
            pw_proc.stdout.close()
            assert ff_proc.stdout is not None

            with active_procs_lock:
                active_procs[0] = ff_proc
                active_procs[1] = pw_proc

            fd = ff_proc.stdout.fileno()
            try:
                while not stop_event.is_set():
                    chunk = os.read(fd, 4096)
                    if not chunk:
                        break
                    broadcaster.broadcast(chunk)
            except OSError:
                pass
            finally:
                _terminate_procs(ff_proc, pw_proc)
                with active_procs_lock:
                    active_procs[0] = None
                    active_procs[1] = None

            if not wait_mode:
                stop_event.set()
                break

            if not stop_event.is_set():
                print(f"Capture ended for {src}; waiting to re-attach...")
                state["source"] = None
                bt_stats.set_source(None)
                stop_event.wait(WAIT_POLL_SECONDS)

        if not wait_mode:
            broadcaster.close()
            stop_event.set()

    try:
        display_host = socket.gethostname() if host in ("0.0.0.0", "::") else host
        if host in ("0.0.0.0", "::") and not display_host.endswith(".local"):
            display_host = f"{display_host}.local"
        handler = _make_stream_handler(broadcaster, state, bt_stats, bitrate, rate, display_host, ui_cfg)
        server = http.server.ThreadingHTTPServer((host, port), handler)
        server.daemon_threads = True

        capture_thread = threading.Thread(target=run_capture_loop, daemon=True)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        capture_thread.start()
        server_thread.start()

        mode_label = "wait/auto-reconnect" if wait_mode else "single-session"
        print(f"bluestreamer stream ready ({mode_label}, MP3 {bitrate}, {rate} Hz)")
        print(f"  Browser player: http://{display_host}:{port}/")
        print(f"  Direct stream:  http://{display_host}:{port}/stream.mp3")
        print("Press Ctrl+C to stop.")

        while not stop_event.is_set():
            time.sleep(0.25)

        print("\nStopping stream.")
        return 0
    finally:
        stop_event.set()
        broadcaster.close()
        if server is not None:
            server.shutdown()
            server.server_close()
        with active_procs_lock:
            _terminate_procs(active_procs[0], active_procs[1])
        signal.signal(signal.SIGINT, prev_sigint)
        signal.signal(signal.SIGTERM, prev_sigterm)


def cmd_sink(args: argparse.Namespace) -> int:
    print("Configuring Ubuntu Server as an A2DP Audio Sink...")

    if not args.skip_class_check:
        check_adapter_state(args.device_class, args.main_conf, strict=args.strict_class)

    for subcmd in (("power", "on"), ("pairable", "on"), ("discoverable", "on")):
        run_bluetoothctl(*subcmd)

    if args.no_agent:
        print("Server is now discoverable. Put your record player into pairing mode now.")
        print("Note: --no-agent was set; no persistent NoInputNoOutput pairing agent was started.")
        return 0

    backend = choose_agent_backend(args.agent)
    return run_persistent_agent(backend, args.timeout)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bluestreamer",
        description="Manage BlueZ A2DP Audio Sink setup for receiving turntable audio.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help=f"Path to TOML settings file (default: {DEFAULT_CONFIG_PATH}).",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    list_parser = subparsers.add_parser("list", help="List known Bluetooth devices.")
    list_filter = list_parser.add_mutually_exclusive_group()
    list_filter.add_argument("--paired", action="store_true", help="Show only paired devices.")
    list_filter.add_argument("--connected", action="store_true", help="Show only connected devices.")
    list_parser.set_defaults(func=cmd_list)

    show_parser = subparsers.add_parser("show", help="Show default Bluetooth adapter details.")
    show_parser.add_argument(
        "--check",
        action="store_true",
        help="Verify adapter class and Audio Sink UUID (exit 1 on mismatch).",
    )
    show_parser.add_argument(
        "--class",
        dest="device_class",
        type=parse_hex_class,
        default=DEFAULT_CLASS,
        metavar="HEX",
        help=f"Expected Bluetooth device class (default: {DEFAULT_CLASS}).",
    )
    show_parser.add_argument(
        "--main-conf",
        type=Path,
        default=DEFAULT_MAIN_CONF,
        help=f"Path to BlueZ main.conf (default: {DEFAULT_MAIN_CONF}).",
    )
    show_parser.set_defaults(func=cmd_show)

    sink_parser = subparsers.add_parser(
        "sink",
        help="Enable A2DP Sink discovery and keep a persistent NoInputNoOutput pairing agent running.",
    )
    sink_parser.add_argument(
        "--class",
        dest="device_class",
        type=parse_hex_class,
        default=DEFAULT_CLASS,
        metavar="HEX",
        help=f"Expected Bluetooth device class (default: {DEFAULT_CLASS}, Loudspeaker).",
    )
    sink_parser.add_argument(
        "--main-conf",
        type=Path,
        default=DEFAULT_MAIN_CONF,
        help=f"Path to BlueZ main.conf (default: {DEFAULT_MAIN_CONF}).",
    )
    sink_parser.add_argument(
        "--skip-class-check",
        action="store_true",
        help="Skip checking adapter class and Audio Sink UUID.",
    )
    sink_parser.add_argument(
        "--strict-class",
        action="store_true",
        help="Exit non-zero if adapter class or Audio Sink UUID check fails.",
    )
    sink_parser.add_argument(
        "--agent",
        choices=("auto", "bt-agent", "bluetoothctl"),
        default="auto",
        help="Persistent pairing agent backend (default: auto; prefers bt-agent, falls back to bluetoothctl).",
    )
    sink_parser.add_argument(
        "--no-agent",
        action="store_true",
        help="Configure power/pairable/discoverable and exit without starting a pairing agent.",
    )
    sink_parser.add_argument(
        "--timeout",
        type=positive_int,
        default=None,
        metavar="SECONDS",
        help="Stop the persistent pairing agent after SECONDS.",
    )
    sink_parser.set_defaults(func=cmd_sink)

    connect_parser = subparsers.add_parser(
        "connect",
        help="Reconnect to an already-paired Bluetooth device (no pairing agent needed).",
    )
    connect_parser.add_argument(
        "mac",
        nargs="?",
        default=None,
        help="Bluetooth MAC address (optional if only one device or [device] is set in config.toml).",
    )
    connect_parser.add_argument(
        "--name",
        default=None,
        help="Match a paired device by name substring (case-insensitive).",
    )
    connect_parser.add_argument(
        "--trust",
        action="store_true",
        help="Mark the device as trusted before connecting.",
    )
    connect_parser.set_defaults(func=cmd_connect)

    stream_parser = subparsers.add_parser(
        "stream",
        help="Stream the active bluez_input.* PipeWire node over LAN as MP3 HTTP.",
    )
    stream_parser.add_argument(
        "--source",
        default=None,
        help="PipeWire source node name (default: auto-detect bluez_input.*).",
    )
    stream_parser.add_argument(
        "--host",
        default=None,
        help="Address to bind the HTTP server on (default: config.toml or 0.0.0.0).",
    )
    stream_parser.add_argument(
        "--port",
        type=positive_int,
        default=None,
        help=f"Port to serve on (default: config.toml or {DEFAULT_STREAM_PORT}; avoids 8080).",
    )
    stream_parser.add_argument(
        "--bitrate",
        default=None,
        help=f"MP3 bitrate passed to ffmpeg (default: config.toml or {DEFAULT_STREAM_BITRATE}).",
    )
    stream_parser.add_argument(
        "--rate",
        type=positive_int,
        default=None,
        help=f"PCM capture sample rate in Hz (default: config.toml or {DEFAULT_SAMPLE_RATE}).",
    )
    wait_group = stream_parser.add_mutually_exclusive_group()
    wait_group.add_argument(
        "--wait",
        dest="wait",
        action="store_true",
        default=None,
        help="Keep HTTP server up and auto-attach whenever a bluez_input.* node appears.",
    )
    wait_group.add_argument(
        "--no-wait",
        dest="wait",
        action="store_false",
        default=None,
        help="Exit immediately if no bluez_input.* node is active (overrides config.toml).",
    )
    stream_parser.set_defaults(func=cmd_stream)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except subprocess.CalledProcessError as exc:
        print(f"Error: command failed ({' '.join(exc.cmd)}) with exit code {exc.returncode}.", file=sys.stderr)
        return exc.returncode or 1


if __name__ == "__main__":
    raise SystemExit(main())
