#!/usr/bin/env python3
"""Hybrid BlueZ D-Bus + PipeWire + PyAV CLI for receiving Bluetooth audio and streaming it."""

from __future__ import annotations

import argparse
import array
import http.server
import importlib.resources
import json
import math
import os
import platform
import queue
import re
import resource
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

import av

from . import bluez
from .encoder import Mp3Encoder

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = REPO_ROOT / "config.toml"
DEFAULT_CLASS = "0x240414"  # Audio/Video — Loudspeaker
DEVICE_CLASS_MASK = 0x001FFF  # Major + Minor device class bits (ignores dynamic service bits)
DEFAULT_MAIN_CONF = Path("/etc/bluetooth/main.conf")
AUDIO_SINK_UUID = "0000110b"
DEFAULT_STREAM_PORT = 8099  # Avoid 8080 if already in use
DEFAULT_STREAM_BITRATE = "192k"
DEFAULT_SAMPLE_RATE = 44100
DEFAULT_CHANNELS = 2
WAIT_POLL_SECONDS = 2.0
SSE_INTERVAL_SECONDS = 0.2  # 5 Hz live push for smooth level meter

NODE_NAME_RE = re.compile(r'^\s*node\.name\s*=\s*"([^"]+)"', re.MULTILINE)
SECTION_RE = re.compile(r"^\s*\[([^\]]+)\]\s*$")
KV_CLASS_RE = re.compile(r"^\s*Class\s*=\s*(0x[0-9a-fA-F]+|[0-9]+)\s*(?:#.*)?$")
BLUEZ_NODE_MAC_RE = re.compile(r"^bluez_input\.([0-9A-Fa-f]{2}(?:_[0-9A-Fa-f]{2}){5})")


def load_config(path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Load optional TOML config from repo-root config.toml (or BLUESTREAMER_CONFIG)."""
    env_path = os.environ.get("BLUESTREAMER_CONFIG")
    if path is not None:
        cfg_path = path
    elif env_path:
        cfg_path = Path(env_path).expanduser()
    elif DEFAULT_CONFIG_PATH.is_file():
        cfg_path = DEFAULT_CONFIG_PATH
    else:
        cfg_path = Path.cwd() / "config.toml"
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


def adapter_has_audio_sink(adapter: dict[str, Any]) -> bool:
    uuids = adapter.get("UUIDs") or []
    return any(AUDIO_SINK_UUID in str(u).lower() for u in uuids)


def check_adapter_state(
    expected_class: int,
    main_conf: Path,
    *,
    strict: bool = False,
    adapter: dict[str, Any] | None = None,
) -> bool:
    """Check live BlueZ D-Bus adapter properties and `/etc/bluetooth/main.conf`."""
    props = adapter if adapter is not None else bluez.get_adapter()
    ok = True

    live_class = props.get("Class")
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

    if not adapter_has_audio_sink(props):
        ok = False
        print(
            f"Warning: Audio Sink UUID ({AUDIO_SINK_UUID}) not advertised by adapter.",
            file=sys.stderr,
        )

    if strict and not ok:
        print("Error: adapter check failed (--strict-class).", file=sys.stderr)
        sys.exit(1)

    return ok


def find_bluez_input_nodes(pw_cli_output: str) -> list[str]:
    """Return PipeWire `bluez_input.*` node names from `pw-cli ls Node` output."""
    nodes = [name for name in NODE_NAME_RE.findall(pw_cli_output) if name.startswith("bluez_input.")]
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


def _extract_mac_from_node(source_node: str | None) -> str | None:
    if not source_node:
        return None
    match = BLUEZ_NODE_MAC_RE.match(source_node)
    if not match:
        return None
    return match.group(1).replace("_", ":").upper()


def cmd_list(args: argparse.Namespace) -> int:
    devices = bluez.list_devices(paired_only=args.paired, connected_only=args.connected)
    for dev in devices:
        addr = dev.get("Address", "unknown")
        name = dev.get("Name") or dev.get("Alias") or addr
        flags = []
        if dev.get("Paired"):
            flags.append("paired")
        if dev.get("Trusted"):
            flags.append("trusted")
        if dev.get("Connected"):
            flags.append("connected")
        suffix = f"  [{', '.join(flags)}]" if flags else ""
        print(f"Device {addr} {name}{suffix}")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    props = bluez.get_adapter()
    name = props.get("Name") or props.get("Alias") or "unknown"
    addr = props.get("Address", "unknown")
    dev_class = props.get("Class")
    print(f"Controller {addr} {name}")
    print(f"\tAlias: {props.get('Alias', name)}")
    if isinstance(dev_class, int):
        print(f"\tClass: {format_class(dev_class)} ({dev_class})")
    for field in ("Powered", "Discoverable", "Pairable", "Discovering"):
        if field in props:
            print(f"\t{field}: {'yes' if props[field] else 'no'}")
    if "DiscoverableTimeout" in props:
        print(f"\tDiscoverableTimeout: {props['DiscoverableTimeout']}")
    if "Modalias" in props:
        print(f"\tModalias: {props['Modalias']}")
    for uuid in props.get("UUIDs") or []:
        print(f"\tUUID: {uuid}")

    if args.check:
        ok = check_adapter_state(args.device_class, args.main_conf, strict=False, adapter=props)
        if ok:
            print(f"\nAdapter check passed (device class bits 0x{args.device_class & DEVICE_CLASS_MASK:04x}, Audio Sink advertised).")
        else:
            return 1
    return 0


def cmd_sink(args: argparse.Namespace) -> int:
    print("Configuring Linux host as an A2DP Audio Sink (BlueZ D-Bus)...")

    if not args.skip_class_check:
        check_adapter_state(args.device_class, args.main_conf, strict=args.strict_class)

    bluez.set_adapter_props(powered=True, pairable=True, discoverable=True)

    if args.no_agent:
        print("Adapter is powered, pairable, and discoverable.")
        print("Note: --no-agent was set; no persistent NoInputNoOutput pairing agent was started.")
        return 0

    return bluez.run_agent(args.timeout)


def cmd_connect(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    raw_devices = bluez.list_devices(paired_only=True)
    devices = [
        (str(d.get("Address", "")).upper(), str(d.get("Name") or d.get("Alias") or ""))
        for d in raw_devices
        if d.get("Address")
    ]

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
    if args.trust:
        print(f"Trusting and connecting to {label}...")
    else:
        print(f"Connecting to {label}...")
    bluez.connect_device(mac, trust=args.trust)
    print(f"Connected to {label}.")
    return 0


def _read_os_name() -> str:
    os_release = Path("/etc/os-release")
    if os_release.is_file():
        try:
            for line in os_release.read_text(encoding="utf-8").splitlines():
                if line.startswith("PRETTY_NAME="):
                    return line.split("=", 1)[1].strip().strip('"')
        except OSError:
            pass
    return f"{platform.system()} {platform.release()}"


def _read_rss_mb() -> float | None:
    proc_status = Path("/proc/self/status")
    if proc_status.is_file():
        try:
            for line in proc_status.read_text(encoding="utf-8").splitlines():
                if line.startswith("VmRSS:"):
                    kb = int(line.split()[1])
                    return round(kb / 1024.0, 1)
        except (OSError, ValueError, IndexError):
            pass
    try:
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # macOS reports bytes; Linux reports kilobytes
        divisor = 1024.0 * 1024.0 if sys.platform == "darwin" else 1024.0
        return round(rss / divisor, 1)
    except OSError:
        return None


_STATIC_SERVER_INFO: dict[str, object] = {
    "hostname": socket.gethostname(),
    "os": _read_os_name(),
    "arch": platform.machine(),
    "python": platform.python_version(),
    "pyav": av.__version__,
    "pid": os.getpid(),
    "cpus": os.cpu_count(),
}


def get_server_stats(capture_restarts: int) -> dict[str, object]:
    load: list[float] | None = None
    try:
        load = [round(x, 2) for x in os.getloadavg()]
    except OSError:
        pass
    return {
        **_STATIC_SERVER_INFO,
        "rss_mb": _read_rss_mb(),
        "load": load,
        "capture_restarts": capture_restarts,
    }


def _to_dbfs(value: float) -> float:
    """Convert a linear amplitude (0..32768) to dBFS, floored at -60.0."""
    if value <= 0.0:
        return -60.0
    return max(-60.0, round(20.0 * math.log10(value / 32768.0), 1))


def compute_pcm_levels(pcm_bytes: bytes, channels: int = 2) -> dict[str, float | bool]:
    """Compute peak L/R, RMS dBFS, and clipping flag from interleaved s16le PCM."""
    usable = (len(pcm_bytes) // (channels * 2)) * (channels * 2)
    if usable == 0:
        return {"peak_l_db": -60.0, "peak_r_db": -60.0, "rms_db": -60.0, "clipping": False}

    samples = array.array("h")
    samples.frombytes(pcm_bytes[:usable])
    if sys.byteorder == "big":
        samples.byteswap()

    if channels == 2:
        left = samples[0::2]
        right = samples[1::2]
        peak_l = max((abs(x) for x in left), default=0)
        peak_r = max((abs(x) for x in right), default=0)
    else:
        peak_l = peak_r = max((abs(x) for x in samples), default=0)

    sum_sq = sum(x * x for x in samples)
    rms = math.sqrt(sum_sq / len(samples)) if samples else 0.0
    peak_max = max(peak_l, peak_r)
    return {
        "peak_l_db": _to_dbfs(peak_l),
        "peak_r_db": _to_dbfs(peak_r),
        "rms_db": _to_dbfs(rms),
        "clipping": peak_max >= 32700,
    }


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
        self._total_sessions = 0
        self._prev_bytes = 0
        self._prev_rate_at = self._started_at
        self._live_kbps = 0.0
        self._levels: dict[str, float | bool] = {
            "peak_l_db": -60.0,
            "peak_r_db": -60.0,
            "rms_db": -60.0,
            "clipping": False,
        }

    def update_levels(self, levels: dict[str, float | bool]) -> None:
        with self._lock:
            self._levels = levels

    def reset_levels(self) -> None:
        with self._lock:
            self._levels = {
                "peak_l_db": -60.0,
                "peak_r_db": -60.0,
                "rms_db": -60.0,
                "clipping": False,
            }

    def subscribe(self) -> queue.Queue[bytes | None]:
        q: queue.Queue[bytes | None] = queue.Queue(maxsize=64)
        with self._lock:
            if self._stopped:
                q.put_nowait(None)
            else:
                self._clients.append(q)
                self._total_sessions += 1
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
                "total_sessions": self._total_sessions,
                "uptime": int(now - self._started_at),
                "bytes": self._bytes_total,
                "chunks": self._chunks_total,
                "dropped_chunks": self._dropped_chunks,
                "live_kbps": round(self._live_kbps, 1),
                "last_chunk_ms": last_chunk_ms,
                "levels": dict(self._levels) if active else {
                    "peak_l_db": -60.0,
                    "peak_r_db": -60.0,
                    "rms_db": -60.0,
                    "clipping": False,
                },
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


class _BluetoothStatsCache:
    """Read-only, TTL-cached BlueZ D-Bus device info for the /status nerdy stats panel."""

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

        try:
            data: dict[str, object] = bluez.get_device_info(mac)
        except bluez.BlueZError:
            data = {"bt_mac": mac}

        with self._lock:
            if self._mac == mac:
                self._data = data
                self._fetched_at = time.monotonic()
            return dict(data)


def _player_html() -> bytes:
    """Load the customizable player HTML from `src/bluestreamer/player.html`."""
    return importlib.resources.files("bluestreamer").joinpath("player.html").read_bytes()


def _favicon_svg() -> bytes:
    """Load the vinyl SVG favicon from `src/bluestreamer/favicon.svg`."""
    return importlib.resources.files("bluestreamer").joinpath("favicon.svg").read_bytes()


def _detect_bluez_source(*, exit_on_error: bool = True) -> str | None:
    if exit_on_error:
        require_binary("pw-cli")
    elif not shutil.which("pw-cli"):
        return None
    try:
        proc = subprocess.run(
            ["pw-cli", "ls", "Node"],
            check=True,
            text=True,
            capture_output=True,
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        if exit_on_error:
            raise
        return None
    nodes = find_bluez_input_nodes(proc.stdout)
    if not nodes:
        if exit_on_error:
            print(
                "Error: no active bluez_input.* PipeWire node found. "
                "Make sure the device is connected (try: bluestreamer connect), or pass --wait.",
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


def _reconnect_configured_device(cfg: dict[str, dict[str, Any]]) -> tuple[str, str | None]:
    """Reconnect the configured (or sole paired) Bluetooth device over BlueZ D-Bus."""
    raw_devices = bluez.list_devices(paired_only=True)
    devices = [
        (str(d.get("Address", "")).upper(), str(d.get("Name") or d.get("Alias") or ""))
        for d in raw_devices
        if d.get("Address")
    ]
    mac_cfg = _cfg_get(cfg, "device", "mac")
    name_cfg = _cfg_get(cfg, "device", "name")
    target = resolve_connect_target(
        devices,
        mac=str(mac_cfg) if mac_cfg else None,
        preferred_name=str(name_cfg) if name_cfg else None,
    )
    if target is None:
        raise bluez.BlueZError(
            "No unique paired device found to reconnect. Set [device] in config.toml or pair first."
        )
    mac, name = target
    bluez.connect_device(mac)
    return mac, name


def _make_stream_handler(
    broadcaster: _AudioBroadcaster,
    state: dict[str, str | None],
    bt_stats: _BluetoothStatsCache,
    bitrate: str,
    rate: int,
    display_host: str,
    cfg: dict[str, dict[str, Any]],
    stop_event: threading.Event,
):
    ui_cfg = cfg.get("ui", {})

    def build_status() -> dict[str, object]:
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
                "server": get_server_stats(int(state.get("capture_restarts") or 0)),
            }
        )
        payload.update(bt_stats.get())
        return payload

    class StreamHandler(http.server.BaseHTTPRequestHandler):
        def _send_json(self, code: int, data: dict[str, object]) -> None:
            body = json.dumps(data).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            if path != "/reconnect":
                self.send_error(404, "Not Found")
                return
            try:
                mac, name = _reconnect_configured_device(cfg)
                self._send_json(200, {"ok": True, "mac": mac, "name": name})
            except bluez.BlueZError as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                page = _player_html()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)
                return

            if path in ("/favicon.svg", "/favicon.ico"):
                icon = _favicon_svg()
                self.send_response(200)
                self.send_header("Content-Type", "image/svg+xml")
                self.send_header("Cache-Control", "public, max-age=86400")
                self.send_header("Content-Length", str(len(icon)))
                self.end_headers()
                self.wfile.write(icon)
                return

            if path == "/status":
                self._send_json(200, build_status())
                return

            if path == "/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-store, no-cache")
                self.send_header("Connection", "keep-alive")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                try:
                    while not stop_event.is_set():
                        frame = f"data: {json.dumps(build_status())}\n\n".encode("utf-8")
                        self.wfile.write(frame)
                        self.wfile.flush()
                        stop_event.wait(SSE_INTERVAL_SECONDS)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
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


def _terminate_proc(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)


def cmd_stream(args: argparse.Namespace) -> int:
    require_binary("pw-record")

    cfg = load_config(args.config)
    source_override = args.source or _cfg_get(cfg, "stream", "source")
    host = args.host or str(_cfg_get(cfg, "stream", "host", "0.0.0.0"))
    port = args.port or int(_cfg_get(cfg, "stream", "port", DEFAULT_STREAM_PORT))
    bitrate = args.bitrate or str(_cfg_get(cfg, "stream", "bitrate", DEFAULT_STREAM_BITRATE))
    rate = args.rate or int(_cfg_get(cfg, "stream", "rate", DEFAULT_SAMPLE_RATE))
    wait_mode = args.wait if args.wait is not None else bool(_cfg_get(cfg, "stream", "wait", False))

    initial_source = source_override or _detect_bluez_source(exit_on_error=not wait_mode)

    broadcaster = _AudioBroadcaster()
    bt_stats = _BluetoothStatsCache(initial_source)
    state: dict[str, Any] = {
        "source": initial_source,
        "capture_restarts": 0,
        "has_captured_once": False,
    }

    stop_event = threading.Event()
    active_proc_lock = threading.Lock()
    active_proc: list[subprocess.Popen[bytes] | None] = [None]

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
                try:
                    out = subprocess.run(
                        ["pw-cli", "ls", "Node"],
                        check=False,
                        text=True,
                        capture_output=True,
                        timeout=3,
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
            if state["has_captured_once"]:
                state["capture_restarts"] = int(state.get("capture_restarts") or 0) + 1
            state["has_captured_once"] = True
            state["source"] = src
            bt_stats.set_source(src)
            print(f"Capturing {src} via PyAV (MP3 {bitrate}, {rate} Hz)")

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

            encoder = Mp3Encoder(
                on_chunk=broadcaster.broadcast,
                rate=rate,
                channels=DEFAULT_CHANNELS,
                bitrate=bitrate,
            )
            pw_proc = subprocess.Popen(pw_cmd, stdout=subprocess.PIPE, start_new_session=True)
            assert pw_proc.stdout is not None
            with active_proc_lock:
                active_proc[0] = pw_proc

            fd = pw_proc.stdout.fileno()
            try:
                while not stop_event.is_set():
                    chunk = os.read(fd, 4096)
                    if not chunk:
                        break
                    broadcaster.update_levels(compute_pcm_levels(chunk, DEFAULT_CHANNELS))
                    encoder.feed(chunk)
            except OSError:
                pass
            finally:
                broadcaster.reset_levels()
                _terminate_proc(pw_proc)
                with active_proc_lock:
                    active_proc[0] = None
                try:
                    encoder.close()
                except Exception:
                    pass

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
        handler = _make_stream_handler(
            broadcaster, state, bt_stats, bitrate, rate, display_host, cfg, stop_event
        )
        server = http.server.ThreadingHTTPServer((host, port), handler)
        server.daemon_threads = True

        capture_thread = threading.Thread(target=run_capture_loop, daemon=True)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        capture_thread.start()
        server_thread.start()

        mode_label = "wait/auto-reconnect" if wait_mode else "single-session"
        print(f"bluestreamer stream ready ({mode_label}, PyAV MP3 {bitrate}, {rate} Hz)")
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
        with active_proc_lock:
            _terminate_proc(active_proc[0])
        signal.signal(signal.SIGINT, prev_sigint)
        signal.signal(signal.SIGTERM, prev_sigterm)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bluestreamer",
        description="BlueZ D-Bus + PipeWire + PyAV tool to receive Bluetooth audio and stream it.",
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
        help="Enable A2DP Sink discovery and run a persistent NoInputNoOutput D-Bus pairing agent.",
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
        help="Reconnect to an already-paired Bluetooth device via BlueZ D-Bus.",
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
        help="Stream the active bluez_input.* PipeWire node over LAN as MP3 HTTP (via PyAV).",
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
        help=f"Port to serve on (default: config.toml or {DEFAULT_STREAM_PORT}).",
    )
    stream_parser.add_argument(
        "--bitrate",
        default=None,
        help=f"MP3 bitrate (default: config.toml or {DEFAULT_STREAM_BITRATE}).",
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
    except bluez.BlueZError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as exc:
        print(f"Error: command failed ({' '.join(exc.cmd)}) with exit code {exc.returncode}.", file=sys.stderr)
        return exc.returncode or 1


if __name__ == "__main__":
    raise SystemExit(main())
