"""BlueZ D-Bus client and NoInputNoOutput pairing agent powered by dbus-fast."""

import asyncio
import signal
from typing import Any

from dbus_fast import BusType, Variant
from dbus_fast.aio import MessageBus
from dbus_fast.errors import DBusError
from dbus_fast.service import ServiceInterface, method

BLUEZ_SERVICE = "org.bluez"
OBJ_MANAGER_IFACE = "org.freedesktop.DBus.ObjectManager"
PROPS_IFACE = "org.freedesktop.DBus.Properties"
ADAPTER_IFACE = "org.bluez.Adapter1"
DEVICE_IFACE = "org.bluez.Device1"
TRANSPORT_IFACE = "org.bluez.MediaTransport1"
AGENT_MGR_IFACE = "org.bluez.AgentManager1"
AGENT_IFACE = "org.bluez.Agent1"
AGENT_PATH = "/org/bluestreamer/agent"

A2DP_CODEC_NAMES: dict[int, str] = {
    0x00: "SBC",
    0x01: "MPEG-1/2",
    0x02: "AAC",
    0x04: "ATRAC",
    0xFF: "Vendor",
}


class BlueZError(RuntimeError):
    """Raised when a BlueZ D-Bus operation fails."""


def _unwrap(val: Any) -> Any:
    return val.value if isinstance(val, Variant) else val


def _unwrap_dict(raw: dict[str, Any]) -> dict[str, Any]:
    return {k: _unwrap(v) for k, v in raw.items()}


def _normalize_mac(mac: str) -> str:
    return mac.strip().upper()


async def _get_managed_objects(bus: MessageBus) -> dict[str, dict[str, dict[str, Any]]]:
    intro = await bus.introspect(BLUEZ_SERVICE, "/")
    proxy = bus.get_proxy_object(BLUEZ_SERVICE, "/", intro)
    mgr = proxy.get_interface(OBJ_MANAGER_IFACE)
    return await mgr.call_get_managed_objects()


def _pick_adapter(
    objects: dict[str, dict[str, dict[str, Any]]],
) -> tuple[str, dict[str, Any]]:
    for path in sorted(objects):
        ifaces = objects[path]
        if ADAPTER_IFACE in ifaces:
            return path, _unwrap_dict(ifaces[ADAPTER_IFACE])
    raise BlueZError("No default Bluetooth adapter found via BlueZ D-Bus.")


async def _connect_system_bus() -> MessageBus:
    try:
        return await MessageBus(bus_type=BusType.SYSTEM).connect()
    except Exception as exc:
        raise BlueZError(f"Could not connect to system D-Bus (is BlueZ running?): {exc}") from exc


async def _async_get_adapter() -> dict[str, Any]:
    bus = await _connect_system_bus()
    try:
        objects = await _get_managed_objects(bus)
        path, props = _pick_adapter(objects)
        props["_path"] = path
        return props
    finally:
        bus.disconnect()


def get_adapter() -> dict[str, Any]:
    """Return properties of the default BlueZ adapter."""
    return asyncio.run(_async_get_adapter())


async def _async_list_devices(
    *, paired_only: bool = False, connected_only: bool = False
) -> list[dict[str, Any]]:
    bus = await _connect_system_bus()
    try:
        objects = await _get_managed_objects(bus)
        devices: list[dict[str, Any]] = []
        for path in sorted(objects):
            raw = objects[path].get(DEVICE_IFACE)
            if not raw:
                continue
            props = _unwrap_dict(raw)
            if paired_only and not props.get("Paired", False):
                continue
            if connected_only and not props.get("Connected", False):
                continue
            props["_path"] = path
            devices.append(props)
        return devices
    finally:
        bus.disconnect()


def list_devices(*, paired_only: bool = False, connected_only: bool = False) -> list[dict[str, Any]]:
    """Return BlueZ devices matching the requested filter."""
    return asyncio.run(_async_list_devices(paired_only=paired_only, connected_only=connected_only))


async def _async_get_device_info(mac: str) -> dict[str, Any]:
    target = _normalize_mac(mac)
    bus = await _connect_system_bus()
    try:
        objects = await _get_managed_objects(bus)
        dev_path: str | None = None
        dev_props: dict[str, Any] = {}
        for path, ifaces in objects.items():
            raw = ifaces.get(DEVICE_IFACE)
            if not raw:
                continue
            props = _unwrap_dict(raw)
            if _normalize_mac(str(props.get("Address", ""))) == target:
                dev_path = path
                dev_props = props
                break

        if dev_path is None:
            return {"bt_mac": target}

        codec_name: str | None = None
        for path, ifaces in objects.items():
            if not path.startswith(dev_path + "/"):
                continue
            raw_t = ifaces.get(TRANSPORT_IFACE)
            if not raw_t:
                continue
            t_props = _unwrap_dict(raw_t)
            codec_byte = t_props.get("Codec")
            if isinstance(codec_byte, int):
                codec_name = A2DP_CODEC_NAMES.get(codec_byte, f"0x{codec_byte:02x}")
                break

        rssi = dev_props.get("RSSI")
        return {
            "bt_mac": target,
            "bt_name": dev_props.get("Name") or dev_props.get("Alias"),
            "bt_connected": bool(dev_props.get("Connected", False)),
            "bt_trusted": bool(dev_props.get("Trusted", False)),
            "bt_paired": bool(dev_props.get("Paired", False)),
            "bt_rssi": int(rssi) if isinstance(rssi, int) else None,
            "bt_codec": codec_name,
        }
    finally:
        bus.disconnect()


def get_device_info(mac: str) -> dict[str, Any]:
    """Read live device state and A2DP codec directly from BlueZ D-Bus."""
    return asyncio.run(_async_get_device_info(mac))


async def _set_prop(bus: MessageBus, path: str, iface: str, name: str, variant: Variant) -> None:
    intro = await bus.introspect(BLUEZ_SERVICE, path)
    proxy = bus.get_proxy_object(BLUEZ_SERVICE, path, intro)
    props = proxy.get_interface(PROPS_IFACE)
    await props.call_set(iface, name, variant)


async def _async_set_adapter_props(
    *,
    powered: bool | None = None,
    pairable: bool | None = None,
    discoverable: bool | None = None,
) -> dict[str, Any]:
    bus = await _connect_system_bus()
    try:
        objects = await _get_managed_objects(bus)
        path, props = _pick_adapter(objects)
        if powered is not None:
            await _set_prop(bus, path, ADAPTER_IFACE, "Powered", Variant("b", powered))
            props["Powered"] = powered
        if pairable is not None:
            await _set_prop(bus, path, ADAPTER_IFACE, "Pairable", Variant("b", pairable))
            props["Pairable"] = pairable
        if discoverable is not None:
            await _set_prop(bus, path, ADAPTER_IFACE, "Discoverable", Variant("b", discoverable))
            props["Discoverable"] = discoverable
        props["_path"] = path
        return props
    except DBusError as exc:
        raise BlueZError(f"Failed to update Bluetooth adapter properties: {exc}") from exc
    finally:
        bus.disconnect()


def set_adapter_props(
    *,
    powered: bool | None = None,
    pairable: bool | None = None,
    discoverable: bool | None = None,
) -> dict[str, Any]:
    return asyncio.run(
        _async_set_adapter_props(powered=powered, pairable=pairable, discoverable=discoverable)
    )


async def _async_connect_device(mac: str, *, trust: bool = False) -> None:
    target = _normalize_mac(mac)
    bus = await _connect_system_bus()
    try:
        objects = await _get_managed_objects(bus)
        adapter_path, _ = _pick_adapter(objects)
        await _set_prop(bus, adapter_path, ADAPTER_IFACE, "Powered", Variant("b", True))

        dev_path: str | None = None
        for path, ifaces in objects.items():
            raw = ifaces.get(DEVICE_IFACE)
            if raw and _normalize_mac(str(_unwrap(raw.get("Address", "")))) == target:
                dev_path = path
                break
        if dev_path is None:
            raise BlueZError(f"Device {target} not known to BlueZ.")

        if trust:
            await _set_prop(bus, dev_path, DEVICE_IFACE, "Trusted", Variant("b", True))

        intro = await bus.introspect(BLUEZ_SERVICE, dev_path)
        proxy = bus.get_proxy_object(BLUEZ_SERVICE, dev_path, intro)
        device = proxy.get_interface(DEVICE_IFACE)
        await device.call_connect()
    except DBusError as exc:
        raise BlueZError(f"BlueZ failed to connect to {target}: {exc}") from exc
    finally:
        bus.disconnect()


def connect_device(mac: str, *, trust: bool = False) -> None:
    asyncio.run(_async_connect_device(mac, trust=trust))


class _NoInputNoOutputAgent(ServiceInterface):
    """BlueZ org.bluez.Agent1 implementation for headless SSP Just Works pairing."""

    def __init__(self) -> None:
        super().__init__(AGENT_IFACE)

    @method()
    def Release(self) -> None:
        print("[agent] Released by BlueZ")

    @method()
    def RequestPinCode(self, device: "o") -> "s":  # noqa: F821
        print(f"[agent] RequestPinCode for {device} -> 0000")
        return "0000"

    @method()
    def DisplayPinCode(self, device: "o", pincode: "s") -> None:  # noqa: F821
        print(f"[agent] DisplayPinCode {device}: {pincode}")

    @method()
    def RequestPasskey(self, device: "o") -> "u":  # noqa: F821
        print(f"[agent] RequestPasskey for {device} -> 0")
        return 0

    @method()
    def DisplayPasskey(self, device: "o", passkey: "u", entered: "q") -> None:  # noqa: F821
        print(f"[agent] DisplayPasskey {device}: {passkey:06d} (entered {entered})")

    @method()
    def RequestConfirmation(self, device: "o", passkey: "u") -> None:  # noqa: F821
        print(f"[agent] Auto-confirming passkey {passkey:06d} for {device}")

    @method()
    def RequestAuthorization(self, device: "o") -> None:  # noqa: F821
        print(f"[agent] Auto-authorizing device {device}")

    @method()
    def AuthorizeService(self, device: "o", uuid: "s") -> None:  # noqa: F821
        print(f"[agent] Auto-authorizing service {uuid} for {device}")

    @method()
    def Cancel(self) -> None:
        print("[agent] Pairing request canceled")


async def _async_run_agent(timeout: int | None) -> int:
    bus = await _connect_system_bus()
    agent = _NoInputNoOutputAgent()
    bus.export(AGENT_PATH, agent)

    intro = await bus.introspect(BLUEZ_SERVICE, "/org/bluez")
    proxy = bus.get_proxy_object(BLUEZ_SERVICE, "/org/bluez", intro)
    agent_mgr = proxy.get_interface(AGENT_MGR_IFACE)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    registered = False
    try:
        await agent_mgr.call_register_agent(AGENT_PATH, "NoInputNoOutput")
        registered = True
        await agent_mgr.call_request_default_agent(AGENT_PATH)
        print("D-Bus pairing agent registered as default (NoInputNoOutput).")
        print("Server is now discoverable. Put your record player into pairing mode now.")
        if timeout is not None:
            print(f"Keeping pairing agent active for {timeout}s (press Ctrl+C to stop early).")
        else:
            print("Keeping pairing agent active (press Ctrl+C to stop).")

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=timeout)
            print("\nStopping pairing agent.")
        except asyncio.TimeoutError:
            print(f"Timeout of {timeout}s reached; stopping pairing agent.")
        return 0
    except DBusError as exc:
        raise BlueZError(f"Failed to register BlueZ D-Bus agent: {exc}") from exc
    finally:
        if registered:
            try:
                await agent_mgr.call_unregister_agent(AGENT_PATH)
            except Exception:
                pass
        bus.disconnect()


def run_agent(timeout: int | None = None) -> int:
    """Register and run a persistent NoInputNoOutput BlueZ D-Bus pairing agent."""
    return asyncio.run(_async_run_agent(timeout))
