"""Device discovery and backend selection for hscant-mcp."""

from __future__ import annotations

# Importing backends may fail on non-matching platforms; each module guards its platform code.
from . import slcan, socketcan, winusb_gsusb
from ..model import MODE_LABELS, HscantError, UnsupportedError


def discover_devices():
    devices = []
    warnings = []
    try:
        if winusb_gsusb.IS_WINDOWS:
            devices.extend(winusb_gsusb.enumerate_devices())
        elif socketcan.IS_LINUX:
            devices.extend(socketcan.enumerate_devices())
    except Exception as exc:
        warnings.append(f"gs_usb device scan failed: {exc}")

    if slcan.SERIAL_AVAILABLE:
        try:
            devices.extend(slcan.enumerate_devices())
        except Exception as exc:
            warnings.append(f"SLCAN device scan failed: {exc}")
    else:
        warnings.append("pyserial is not installed; SLCAN serial ports were not scanned")

    # De-duplicate IDs (SLCAN firmware uses a fixed serial per CDC port).
    used = {}
    for dev in devices:
        base = dev.get("id") or dev.get("location") or "hscant"
        ident = base
        if ident in used:
            suffix = dev.get("location") or dev.get("serial") or str(used[ident])
            ident = f"{base}@{suffix}"
            n = 2
            while ident in used:
                ident = f"{base}@{suffix}-{n}"
                n += 1
        used[ident] = base
        dev["id"] = ident
        dev["mode_label"] = MODE_LABELS.get(dev.get("mode", ""), dev.get("mode", "unknown"))
    return devices, warnings


def create_backend(descriptor):
    if not descriptor.get("supported", True):
        raise UnsupportedError(descriptor.get("hint") or "device mode is not supported on this platform")
    backend_name = descriptor.get("backend")
    if backend_name == "winusb_gsusb":
        backend = winusb_gsusb.WinUsbGsUsbBackend(descriptor)
    elif backend_name == "socketcan":
        backend = socketcan.SocketCanBackend(descriptor)
    elif backend_name == "slcan":
        backend = slcan.SlcanBackend(descriptor)
    else:
        raise HscantError(f"unknown backend {backend_name!r} for device {descriptor.get('id')}")
    return backend
