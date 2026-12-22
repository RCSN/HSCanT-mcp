"""WinUSB transport and device discovery for HScanT (Windows only)."""

from __future__ import annotations

import ctypes as c
import re
import struct
import sys
import threading
import uuid
from ctypes import wintypes as w
from typing import Dict, List, Optional

from ._constants import (
    BREQ_DEVICE_CONFIG,
    MODE_GS_USB_1IF,
    MODE_GS_USB_4IF,
)
from ._errors import DeviceBusyError, HscantError

IS_WINDOWS = sys.platform == "win32"

CANDLE_IF_GUID = uuid.UUID("c15b4308-04d3-11e6-b3ea-6057189e6443").bytes_le
PIPE_TRANSFER_TIMEOUT = 3
RAW_IO = 7
INVALID_HANDLE = w.HANDLE(-1).value
ERROR_SEM_TIMEOUT = 121
ERROR_TIMEOUT = 1460
ERROR_OPERATION_ABORTED = 995
RE_PATH = re.compile(r"(?i)^\\\\\?\\usb#vid_1d50&pid_606f&mi_([0-9a-f]{2})#([^#]+)#")


class USB_INTERFACE_DESCRIPTOR(c.Structure):
    _fields_ = [
        ("bLength", c.c_ubyte),
        ("bDescriptorType", c.c_ubyte),
        ("bInterfaceNumber", c.c_ubyte),
        ("bAlternateSetting", c.c_ubyte),
        ("bNumEndpoints", c.c_ubyte),
        ("bInterfaceClass", c.c_ubyte),
        ("bInterfaceSubClass", c.c_ubyte),
        ("bInterfaceProtocol", c.c_ubyte),
        ("iInterface", c.c_ubyte),
    ]


class WINUSB_PIPE_INFORMATION(c.Structure):
    _fields_ = [
        ("PipeType", c.c_uint),
        ("PipeId", c.c_ubyte),
        ("MaximumPacketSize", c.c_ushort),
        ("Interval", c.c_ubyte),
    ]


kernel = winusb = cfgmgr = None
if IS_WINDOWS:
    kernel = c.WinDLL("kernel32", use_last_error=True)
    winusb = c.WinDLL("winusb", use_last_error=True)
    cfgmgr = c.WinDLL("cfgmgr32")

    kernel.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, c.c_void_p, w.DWORD, w.DWORD, w.HANDLE]
    kernel.CreateFileW.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.CloseHandle.restype = w.BOOL

    winusb.WinUsb_Initialize.argtypes = [w.HANDLE, c.POINTER(w.HANDLE)]
    winusb.WinUsb_Initialize.restype = w.BOOL
    winusb.WinUsb_Free.argtypes = [w.HANDLE]
    winusb.WinUsb_Free.restype = w.BOOL
    winusb.WinUsb_QueryInterfaceSettings.argtypes = [w.HANDLE, c.c_ubyte, c.POINTER(USB_INTERFACE_DESCRIPTOR)]
    winusb.WinUsb_QueryInterfaceSettings.restype = w.BOOL
    winusb.WinUsb_QueryPipe.argtypes = [w.HANDLE, c.c_ubyte, c.c_ubyte, c.POINTER(WINUSB_PIPE_INFORMATION)]
    winusb.WinUsb_QueryPipe.restype = w.BOOL
    winusb.WinUsb_SetPipePolicy.argtypes = [w.HANDLE, c.c_ubyte, w.ULONG, w.ULONG, c.c_void_p]
    winusb.WinUsb_SetPipePolicy.restype = w.BOOL
    winusb.WinUsb_ControlTransfer.restype = w.BOOL
    winusb.WinUsb_GetDescriptor.argtypes = [
        w.HANDLE,
        c.c_ubyte,
        c.c_ubyte,
        w.USHORT,
        c.c_void_p,
        w.ULONG,
        c.POINTER(w.ULONG),
    ]
    winusb.WinUsb_GetDescriptor.restype = w.BOOL
    winusb.WinUsb_ReadPipe.argtypes = [w.HANDLE, c.c_ubyte, c.c_void_p, w.ULONG, c.POINTER(w.ULONG), c.c_void_p]
    winusb.WinUsb_ReadPipe.restype = w.BOOL
    winusb.WinUsb_WritePipe.argtypes = [w.HANDLE, c.c_ubyte, c.c_void_p, w.ULONG, c.POINTER(w.ULONG), c.c_void_p]
    winusb.WinUsb_WritePipe.restype = w.BOOL

    cfgmgr.CM_Get_Device_Interface_List_SizeW.argtypes = [c.POINTER(w.ULONG), c.c_void_p, c.c_void_p, w.ULONG]
    cfgmgr.CM_Get_Device_Interface_List_SizeW.restype = w.ULONG
    cfgmgr.CM_Get_Device_Interface_ListW.argtypes = [c.c_void_p, c.c_void_p, w.LPWSTR, w.ULONG, w.ULONG]
    cfgmgr.CM_Get_Device_Interface_ListW.restype = w.ULONG
    cfgmgr.CM_Locate_DevNodeW.argtypes = [c.POINTER(w.ULONG), w.LPCWSTR, w.ULONG]
    cfgmgr.CM_Locate_DevNodeW.restype = w.ULONG
    cfgmgr.CM_Get_Parent.argtypes = [c.POINTER(w.ULONG), w.ULONG, w.ULONG]
    cfgmgr.CM_Get_Parent.restype = w.ULONG
    cfgmgr.CM_Get_Device_IDW.argtypes = [w.ULONG, w.LPWSTR, w.ULONG, w.ULONG]
    cfgmgr.CM_Get_Device_IDW.restype = w.ULONG


def _check(ok: bool, what: str = "") -> None:
    if not ok:
        raise HscantError(f"{what} failed: {c.WinError(c.get_last_error())}")


def list_winusb_paths() -> List[str]:
    if not IS_WINDOWS:
        return []
    guid_buf = c.create_string_buffer(CANDLE_IF_GUID, len(CANDLE_IF_GUID))
    guid_ptr = c.cast(guid_buf, c.c_void_p)
    size = w.ULONG(0)
    if cfgmgr.CM_Get_Device_Interface_List_SizeW(c.byref(size), guid_ptr, None, 0) != 0:
        return []
    buf = c.create_unicode_buffer(size.value)
    if cfgmgr.CM_Get_Device_Interface_ListW(guid_ptr, None, buf, size, 0) != 0:
        return []
    return [p for p in buf[:].split("\0") if p.lower().startswith(r"\\?\usb#vid_1d50&pid_606f")]


def _resolve_parent(path: str) -> Optional[str]:
    if not IS_WINDOWS:
        return None
    try:
        child_id = path[4:].rsplit("#", 1)[0].replace("#", "\\")
        child, parent = w.ULONG(), w.ULONG()
        if cfgmgr.CM_Locate_DevNodeW(c.byref(child), child_id, 0):
            return None
        if cfgmgr.CM_Get_Parent(c.byref(parent), child, 0):
            return None
        name = c.create_unicode_buffer(512)
        if cfgmgr.CM_Get_Device_IDW(parent, name, len(name), 0):
            return None
        text = name.value
        if not text.upper().startswith("USB\\VID_1D50&PID_606F\\"):
            return None
        return text
    except Exception:
        return None


def parse_groups(paths: List[str]) -> List[Dict]:
    groups: Dict[str, List[Dict]] = {}
    for path in paths:
        match = RE_PATH.match(path)
        if not match:
            continue
        mi = int(match.group(1), 16)
        instance = match.group(2)
        parent_key = _resolve_parent(path) or instance.rsplit("&", 1)[0]
        groups.setdefault(parent_key, []).append({"path": path, "mi": mi})

    result = []
    for parent_key, items in groups.items():
        items.sort(key=lambda item: item["mi"])
        if len(items) == 4:
            mode = MODE_GS_USB_4IF
        elif len(items) == 1:
            mode = MODE_GS_USB_1IF
        else:
            continue
        result.append({"location": parent_key, "items": items, "mode": mode})
    return result


def _format_sw_version(value: int) -> str:
    return f"{(value >> 16) & 0xFF}.{(value >> 8) & 0xFF}.{value & 0xFF}"


class WinUsbInterface:
    def __init__(
        self,
        path: str,
        file_handle: int,
        iface_handle: int,
        interface_number: int,
        bulk_in: int,
        bulk_out: int,
    ) -> None:
        self.path = path
        self.file = file_handle
        self.iface = iface_handle
        self.interface_number = interface_number
        self.bulk_in = bulk_in
        self.bulk_out = bulk_out
        self.write_lock = threading.Lock()

    @classmethod
    def open(cls, path: str) -> "WinUsbInterface":
        file_handle = kernel.CreateFileW(path, 0xC0000000, 3, None, 3, 0x40000000, None)
        if not file_handle or file_handle == INVALID_HANDLE:
            err = c.get_last_error()
            raise DeviceBusyError(
                f"cannot open WinUSB interface {path[-64:]} (WinError {err}); "
                "close other programs using the device"
            )
        iface_handle = w.HANDLE()
        if not winusb.WinUsb_Initialize(file_handle, c.byref(iface_handle)):
            err = c.get_last_error()
            kernel.CloseHandle(file_handle)
            raise HscantError(f"WinUsb_Initialize failed: {c.WinError(err)}")
        desc = USB_INTERFACE_DESCRIPTOR()
        if not winusb.WinUsb_QueryInterfaceSettings(iface_handle, 0, c.byref(desc)):
            err = c.get_last_error()
            winusb.WinUsb_Free(iface_handle)
            kernel.CloseHandle(file_handle)
            raise HscantError(f"WinUsb_QueryInterfaceSettings failed: {c.WinError(err)}")
        bulk_in = bulk_out = None
        for i in range(desc.bNumEndpoints):
            pipe = WINUSB_PIPE_INFORMATION()
            if not winusb.WinUsb_QueryPipe(iface_handle, 0, i, c.byref(pipe)):
                continue
            if pipe.PipeType != 2:
                continue
            if pipe.PipeId & 0x80:
                bulk_in = pipe.PipeId
            else:
                bulk_out = pipe.PipeId
        if bulk_in is None or bulk_out is None:
            winusb.WinUsb_Free(iface_handle)
            kernel.CloseHandle(file_handle)
            raise HscantError("unexpected WinUSB endpoint layout")
        timeout_in = w.ULONG(200)
        winusb.WinUsb_SetPipePolicy(iface_handle, bulk_in, PIPE_TRANSFER_TIMEOUT, 4, c.byref(timeout_in))
        timeout_out = w.ULONG(1000)
        winusb.WinUsb_SetPipePolicy(iface_handle, bulk_out, PIPE_TRANSFER_TIMEOUT, 4, c.byref(timeout_out))
        raw = c.c_ubyte(1)
        winusb.WinUsb_SetPipePolicy(iface_handle, bulk_in, RAW_IO, 1, c.byref(raw))
        return cls(path, file_handle, iface_handle, desc.bInterfaceNumber, bulk_in, bulk_out)

    def close(self) -> None:
        if self.iface is not None:
            winusb.WinUsb_Free(self.iface)
            self.iface = None
        if self.file is not None:
            kernel.CloseHandle(self.file)
            self.file = None

    def control_out(self, request: int, value: int, data: bytes = b"") -> None:
        setup = c.c_uint64.from_buffer_copy(
            struct.pack("<BBHHH", 0x41, request, value, self.interface_number, len(data))
        )
        buf = c.create_string_buffer(data, len(data)) if data else None
        done = w.ULONG(0)
        ok = winusb.WinUsb_ControlTransfer(
            self.iface, setup, buf if buf is not None else None, len(data), c.byref(done), None
        )
        if not ok:
            raise HscantError(
                f"control out req={request} value={value} failed: {c.WinError(c.get_last_error())}"
            )

    def control_in(self, request: int, value: int, length: int) -> bytes:
        setup = c.c_uint64.from_buffer_copy(
            struct.pack("<BBHHH", 0xC1, request, value, self.interface_number, length)
        )
        buf = c.create_string_buffer(length)
        done = w.ULONG(0)
        ok = winusb.WinUsb_ControlTransfer(self.iface, setup, buf, length, c.byref(done), None)
        if not ok:
            raise HscantError(
                f"control in req={request} value={value} failed: {c.WinError(c.get_last_error())}"
            )
        if done.value != length:
            raise HscantError(f"short control transfer {done.value}/{length} for req={request}")
        return buf.raw[:length]

    def read_string(self, index: int) -> str:
        buf = c.create_string_buffer(254)
        done = w.ULONG()
        if not winusb.WinUsb_GetDescriptor(self.iface, 3, index, 0x0409, buf, len(buf), c.byref(done)):
            return ""
        if done.value <= 2:
            return ""
        try:
            return buf.raw[2 : done.value].decode("utf-16-le", errors="ignore")
        except Exception:
            return ""

    def device_config(self) -> Dict:
        data = self.control_in(BREQ_DEVICE_CONFIG, 1, 12)
        _, _, _, icount, sw_version, hw_version = struct.unpack("<BBBBII", data)
        return {"icount": icount, "sw_version": sw_version, "hw_version": hw_version}

    def read(self, length: int = 512) -> bytes:
        buf = (c.c_ubyte * length)()
        got = w.ULONG(0)
        ok = winusb.WinUsb_ReadPipe(self.iface, self.bulk_in, buf, length, c.byref(got), None)
        if ok:
            return bytes(buf[: got.value])
        err = c.get_last_error()
        if err in (ERROR_SEM_TIMEOUT, ERROR_TIMEOUT):
            return b""
        if err == ERROR_OPERATION_ABORTED:
            raise DeviceBusyError("USB read aborted")
        raise HscantError(f"USB read failed: {c.WinError(err)}")

    def write(self, data: bytes) -> None:
        buf = (c.c_ubyte * len(data))(*data)
        done = w.ULONG(0)
        with self.write_lock:
            ok = winusb.WinUsb_WritePipe(
                self.iface, self.bulk_out, buf, len(data), c.byref(done), None
            )
        if not ok or done.value != len(data):
            raise HscantError(f"USB write failed: {c.WinError(c.get_last_error())}")


def _probe_group(group: Dict) -> Dict:
    first = group["items"][0]
    serial = product = manufacturer = ""
    icount = 0
    sw_version = 0
    hw_version = 0
    error: Optional[str] = None
    iface = None
    try:
        iface = WinUsbInterface.open(first["path"])
        manufacturer = iface.read_string(1)
        product = iface.read_string(2)
        serial = iface.read_string(3)
        cfg = iface.device_config()
        icount = cfg["icount"]
        sw_version = cfg["sw_version"]
        hw_version = cfg["hw_version"]
    except Exception as exc:
        error = str(exc)
    finally:
        if iface is not None:
            iface.close()

    is_4if = group["mode"] == MODE_GS_USB_4IF
    channels = 4
    if not is_4if and icount:
        channels = max(1, min(4, icount + 1))
    return {
        "id": serial or group["location"],
        "serial": serial,
        "product": product or "HScanT",
        "manufacturer": manufacturer or "HScanT",
        "firmware": _format_sw_version(sw_version) if sw_version else None,
        "hardware_version": f"0x{hw_version:08X}" if hw_version else None,
        "mode": group["mode"],
        "channels": channels,
        "interfaces": len(group["items"]),
        "paths": [item["path"] for item in group["items"]],
        "location": group["location"],
        "error": error,
    }


def enumerate_devices() -> List[Dict]:
    if not IS_WINDOWS:
        return []
    return [_probe_group(group) for group in parse_groups(list_winusb_paths())]
