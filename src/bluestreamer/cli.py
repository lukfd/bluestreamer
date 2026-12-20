#!/usr/bin/env python3
"""CLI wrapper around BlueZ to configure a Linux host as an A2DP Audio Sink."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Sequence

DEFAULT_CLASS = "0x240414"  # Audio/Video — Loudspeaker
DEVICE_CLASS_MASK = 0x001FFF  # Major + Minor device class bits (ignores dynamic service bits)
DEFAULT_MAIN_CONF = Path("/etc/bluetooth/main.conf")
AUDIO_SINK_UUID = "0000110b"

CLASS_LINE_RE = re.compile(r"^\s*Class:\s*(0x[0-9a-fA-F]+)", re.MULTILINE)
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
