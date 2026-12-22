"""Windows WinUSB gs_usb backend for HScanT (4-interface or 1-interface mode)."""

from __future__ import annotations

import ctypes as c
import re
import struct
import sys
import threading
import time
import uuid
from ctypes import wintypes as w
from typing import Dict, List, Optional

from ..model import (
    BitTimingConst,
    DeviceBusyError,
    Frame,
    GS_CAN_FEATURE_FD,
    GS_CAN_FEATURE_TERMINATION,
    GS_CAN_MODE_FD,
    GS_CAN_MODE_HW_TIMESTAMP,
    GS_CAN_MODE_LISTEN_ONLY,
    GS_CAN_FLAG_BRS,
    GS_CAN_FLAG_FD,
    CAN_EFF_FLAG,
    CAN_RTR_FLAG,
    HscantError,
    MODE_GS_USB_1IF,
    MODE_GS_USB_4IF,
    UnsupportedError,
    DEFAULT_DATA_BTC,
    DEFAULT_NOMINAL_BTC,
    calc_bittiming,
    dlc_to_len,
)
from .base import BaseBackend

IS_WINDOWS = sys.platform == "win32"

CANDLE_IF_GUID = uuid.UUID("c15b4308-04d3-11e6-b3ea-6057189e6443").bytes_le

BREQ_HOST_FORMAT = 0
BREQ_BITTIMING = 1
BREQ_MODE = 2
BREQ_BT_CONST = 4
BREQ_DEVICE_CONFIG = 5
BREQ_DATA_BITTIMING = 10
BREQ_BT_CONST_EXT = 11
BREQ_SET_TERMINATION = 12
BREQ_GET_TERMINATION = 13

DEVMODE_RESET = 0
DEVMODE_START = 1

PIPE_TRANSFER_TIMEOUT = 3
RAW_IO = 7

ERROR_SEM_TIMEOUT = 121
ERROR_TIMEOUT = 1460
ERROR_OPERATION_ABORTED = 995
ERROR_GEN_FAILURE = 31

INVALID_HANDLE = w.HANDLE(-1).value
RE_PATH = re.compile(
    r"(?i)^\\\\\?\\usb#vid_1d50&pid_606f&mi_([0-9a-f]{2})#([^#]+)#"
)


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


class WINUSB_SETUP_PACKET(c.Structure):
    _pack_ = 1
    _fields_ = [
        ("RequestType", c.c_ubyte),
        ("Request", c.c_ubyte),
        ("Value", w.USHORT),
        ("Index", w.USHORT),
        ("Length", w.USHORT),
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

    cfgmgr.CM_Get_Device_Interface_List_SizeW.argtypes = [
        c.POINTER(w.ULONG),
        c.c_void_p,
        c.c_void_p,
        w.ULONG,
    ]
    cfgmgr.CM_Get_Device_Interface_List_SizeW.restype = w.ULONG
    cfgmgr.CM_Get_Device_Interface_ListW.argtypes = [
        c.c_void_p,
        c.c_void_p,
        w.LPWSTR,
        w.ULONG,
        w.ULONG,
    ]
    cfgmgr.CM_Get_Device_Interface_ListW.restype = w.ULONG
    cfgmgr.CM_Locate_DevNodeW.argtypes = [c.POINTER(w.ULONG), w.LPCWSTR, w.ULONG]
    cfgmgr.CM_Locate_DevNodeW.restype = w.ULONG
    cfgmgr.CM_Get_Parent.argtypes = [c.POINTER(w.ULONG), w.ULONG, w.ULONG]
    cfgmgr.CM_Get_Parent.restype = w.ULONG
    cfgmgr.CM_Get_Device_IDW.argtypes = [w.ULONG, w.LPWSTR, w.ULONG, w.ULONG]
    cfgmgr.CM_Get_Device_IDW.restype = w.ULONG


def _check(ok: bool, what: str = "") -> None:
    if not ok:
        err = c.get_last_error()
        raise HscantError(f"{what} failed: {c.WinError(err)}")


def list_winusb_paths() -> List[str]:
    if not IS_WINDOWS:
        return []
    guid_buf = c.create_string_buffer(CANDLE_IF_GUID, len(CANDLE_IF_GUID))
    guid_ptr = c.cast(guid_buf, c.c_void_p)
    size = w.ULONG(0)
    rc = cfgmgr.CM_Get_Device_Interface_List_SizeW(c.byref(size), guid_ptr, None, 0)
    if rc != 0:
        return []
    buf = c.create_unicode_buffer(size.value)
    rc = cfgmgr.CM_Get_Device_Interface_ListW(guid_ptr, None, buf, size, 0)
    if rc != 0:
        return []
    return [
        p
        for p in buf[:].split("\0")
        if p.lower().startswith(r"\\?\usb#vid_1d50&pid_606f")
    ]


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


def _parse_paths(paths: List[str]) -> List[Dict]:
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


def _read_string(handle, index: int) -> str:
    buf = c.create_string_buffer(254)
    done = w.ULONG()
    if not winusb.WinUsb_GetDescriptor(handle, 3, index, 0x0409, buf, len(buf), c.byref(done)):
        return ""
    if done.value <= 2:
        return ""
    try:
        return buf.raw[2 : done.value].decode("utf-16-le", errors="ignore")
    except Exception:
        return ""


def _format_sw_version(value: int) -> str:
    return f"{(value >> 16) & 0xFF}.{(value >> 8) & 0xFF}.{value & 0xFF}"


def _open_raw_interface(path: str):
    file_handle = kernel.CreateFileW(path, 0xC0000000, 3, None, 3, 0x40000000, None)
    if not file_handle or file_handle == INVALID_HANDLE:
        err = c.get_last_error()
        raise DeviceBusyError(
            f"cannot open WinUSB interface {path[-64:]} (WinError {err}); "
            "make sure no other HScanT software is using the device"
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
    timeout_out = w.ULONG(500)
    winusb.WinUsb_SetPipePolicy(iface_handle, bulk_out, PIPE_TRANSFER_TIMEOUT, 4, c.byref(timeout_out))
    raw = c.c_ubyte(1)
    winusb.WinUsb_SetPipePolicy(iface_handle, bulk_in, RAW_IO, 1, c.byref(raw))
    return {
        "path": path,
        "file": file_handle,
        "iface": iface_handle,
        "interface_number": desc.bInterfaceNumber,
        "bulk_in": bulk_in,
        "bulk_out": bulk_out,
        "write_lock": threading.Lock(),
    }


def _probe_group(group: Dict) -> Dict:
    first = group["items"][0]
    info = {
        "serial": "",
        "product": "",
        "manufacturer": "",
        "sw_version": 0,
        "hw_version": 0,
        "icount": 0,
        "error": None,
    }
    raw = None
    try:
        raw = _open_raw_interface(first["path"])
        info["manufacturer"] = _read_string(raw["iface"], 1)
        info["product"] = _read_string(raw["iface"], 2)
        info["serial"] = _read_string(raw["iface"], 3)
        setup = c.c_uint64.from_buffer_copy(
            struct.pack("<BBHHH", 0xC1, BREQ_DEVICE_CONFIG, 1, raw["interface_number"], 12)
        )
        buf = c.create_string_buffer(12)
        done = w.ULONG(0)
        if winusb.WinUsb_ControlTransfer(raw["iface"], setup, buf, 12, c.byref(done), None):
            _, _, _, icount, sw, hw = struct.unpack("<BBBBII", buf.raw[:12])
            info["icount"] = icount
            info["sw_version"] = sw
            info["hw_version"] = hw
    except Exception as exc:
        info["error"] = str(exc)
    finally:
        if raw is not None:
            winusb.WinUsb_Free(raw["iface"])
            kernel.CloseHandle(raw["file"])

    is_4if = group["mode"] == MODE_GS_USB_4IF
    channels = 4
    if not is_4if and info["icount"]:
        channels = max(1, min(4, info["icount"] + 1))
    serial = info["serial"] or group["location"]
    if not is_4if:
        channels = max(channels, 1)
    return {
        "id": serial,
        "serial": info["serial"],
        "product": info["product"] or "HScanT",
        "manufacturer": info["manufacturer"] or "HScanT",
        "firmware": _format_sw_version(info["sw_version"]) if info["sw_version"] else None,
        "hardware_version": f"0x{info['hw_version']:08X}" if info["hw_version"] else None,
        "mode": group["mode"],
        "backend": "winusb_gsusb",
        "channels": channels,
        "interfaces": len(group["items"]),
        "paths": [item["path"] for item in group["items"]],
        "location": group["location"],
        "supported": True,
        "error": info["error"],
    }


def enumerate_devices() -> List[Dict]:
    if not IS_WINDOWS:
        return []
    groups = _parse_paths(list_winusb_paths())
    return [_probe_group(group) for group in groups]


class _Interface:
    def __init__(self, info: Dict, channel: int) -> None:
        self.path = info["path"]
        self.file = info["file"]
        self.iface = info["iface"]
        self.interface_number = info["interface_number"]
        self.bulk_in = info["bulk_in"]
        self.bulk_out = info["bulk_out"]
        self.write_lock = info["write_lock"]
        self.channel = channel


class WinUsbGsUsbBackend(BaseBackend):
    backend_name = "winusb_gsusb"
    mode = MODE_GS_USB_4IF

    def __init__(self, descriptor: Dict) -> None:
        if not IS_WINDOWS:
            raise UnsupportedError("WinUSB backend is only available on Windows")
        super().__init__(descriptor)
        self.mode = descriptor.get("mode", MODE_GS_USB_4IF)
        self._batch_limit: Optional[int] = None
        self._next_echo = 0
        self._paths = list(descriptor.get("paths", []))
        self._interfaces: List[_Interface] = []
        self._stop = threading.Event()
        self._threads: List[threading.Thread] = []
        self._opened = False
        self.bt_const = DEFAULT_NOMINAL_BTC
        self.bt_const_ext = DEFAULT_DATA_BTC
        self._feature = 0

    def open(self) -> None:
        if self._opened:
            return
        interfaces = []
        try:
            for idx, path in enumerate(self._paths):
                raw = _open_raw_interface(path)
                channel = idx if self.mode == MODE_GS_USB_4IF else 0
                interfaces.append(_Interface(raw, channel))
            if not interfaces:
                raise HscantError("device has no WinUSB interfaces")
            self._interfaces = interfaces
            first = self._interfaces[0]
            self._ctrl_out(first, BREQ_HOST_FORMAT, 1, struct.pack("<I", 0x0000BEEF))
            try:
                raw_bt = self._ctrl_in(first, BREQ_BT_CONST, 0, 40)
                values = struct.unpack("<10I", raw_bt)
                self._feature = values[0]
                self.bt_const = BitTimingConst(*values)
                self.bt_const_ext = BitTimingConst(values[0], values[1], 1, 32, 2, 16, 16, 1, 32, 1)
            except Exception:
                self.bt_const = DEFAULT_NOMINAL_BTC
                self.bt_const_ext = DEFAULT_DATA_BTC
            try:
                raw_ext = self._ctrl_in(first, BREQ_BT_CONST_EXT, 0, 72)
                values = struct.unpack("<18I", raw_ext)
                self._feature = values[0]
                self.bt_const = BitTimingConst(*values[0:10])
                self.bt_const_ext = BitTimingConst(*values[0:2], *values[10:18])
            except Exception:
                pass
            self._stop.clear()
            self._threads = []
            for iface in self._interfaces:
                thread = threading.Thread(target=self._reader_loop, args=(iface,), daemon=True)
                thread.start()
                self._threads.append(thread)
            self._batch_limit = None
            self._opened = True
        except Exception:
            for iface in interfaces:
                try:
                    winusb.WinUsb_Free(iface.iface)
                finally:
                    kernel.CloseHandle(iface.file)
            self._interfaces = []
            raise

    def _iface_for_channel(self, channel: int) -> _Interface:
        if self.mode == MODE_GS_USB_4IF:
            if channel < len(self._interfaces):
                return self._interfaces[channel]
        elif self._interfaces:
            return self._interfaces[0]
        raise HscantError(f"no WinUSB interface for channel {channel}")

    def _ctrl_out(self, iface: _Interface, request: int, value: int, data: bytes = b"") -> None:
        setup = c.c_uint64.from_buffer_copy(
            struct.pack("<BBHHH", 0x41, request, value, iface.interface_number, len(data))
        )
        buf = c.create_string_buffer(data, len(data)) if data else None
        done = w.ULONG(0)
        ok = winusb.WinUsb_ControlTransfer(
            iface.iface,
            setup,
            buf if buf is not None else None,
            len(data),
            c.byref(done),
            None,
        )
        if not ok:
            raise HscantError(
                f"control out req={request} ch/value={value} failed: {c.WinError(c.get_last_error())}"
            )

    def _ctrl_in(self, iface: _Interface, request: int, value: int, length: int) -> bytes:
        setup = c.c_uint64.from_buffer_copy(
            struct.pack("<BBHHH", 0xC1, request, value, iface.interface_number, length)
        )
        buf = c.create_string_buffer(length)
        done = w.ULONG(0)
        ok = winusb.WinUsb_ControlTransfer(
            iface.iface,
            setup,
            buf,
            length,
            c.byref(done),
            None,
        )
        if not ok:
            raise HscantError(
                f"control in req={request} ch/value={value} failed: {c.WinError(c.get_last_error())}"
            )
        if done.value != length:
            raise HscantError(f"short control transfer {done.value}/{length} for req={request}")
        return buf.raw[:length]

    def _reader_loop(self, iface: _Interface) -> None:
        buf = (c.c_ubyte * 512)()
        got = w.ULONG(0)
        while not self._stop.is_set():
            got.value = 0
            ok = winusb.WinUsb_ReadPipe(iface.iface, iface.bulk_in, buf, 512, c.byref(got), None)
            if ok:
                if got.value:
                    self._parse_frame(bytes(buf[: got.value]), iface.channel)
                continue
            err = c.get_last_error()
            if self._stop.is_set():
                break
            if err in (ERROR_SEM_TIMEOUT, ERROR_TIMEOUT):
                continue
            if err == ERROR_OPERATION_ABORTED:
                break
            self._inc(iface.channel, "rx_errors")
            time.sleep(0.02)

    def _parse_frame(self, raw: bytes, channel_hint: int) -> None:
        if len(raw) < 12:
            return
        echo_id, can_id, dlc, frame_ch, flags, _ = struct.unpack_from("<IIBBBB", raw, 0)
        if dlc > 15:
            return
        fd = bool(flags & GS_CAN_FLAG_FD)
        brs = bool(flags & GS_CAN_FLAG_BRS)
        base_size = 12 + (64 if fd else 8)
        if len(raw) < base_size:
            return
        length = dlc_to_len(dlc)
        if not fd and length > 8:
            length = 8
        data = bytes(raw[12 : 12 + length])
        hw_ts: Optional[int] = None
        if len(raw) >= base_size + 8:
            ts = struct.unpack_from("<Q", raw, base_size)[0]
            if ts:
                hw_ts = ts
        elif len(raw) >= base_size + 4:
            ts = struct.unpack_from("<I", raw, base_size)[0]
            if ts:
                hw_ts = ts
        ext = bool(can_id & CAN_EFF_FLAG)
        rtr = bool(can_id & CAN_RTR_FLAG)
        can_id &= 0x1FFFFFFF
        ch = frame_ch if 0 <= frame_ch < self.channel_count else channel_hint
        direction = "echo" if echo_id != 0xFFFFFFFF else "rx"
        frame = Frame(
            channel=ch,
            can_id=can_id,
            ext=ext,
            rtr=rtr,
            fd=fd,
            brs=brs,
            dlc=dlc,
            data=data,
            direction=direction,
            host_time=time.monotonic(),
            hw_timestamp_us=hw_ts,
        )
        self._push_frame(frame)

    def open_channel(self, channel: int, config: Dict) -> Dict:
        if not self._opened:
            self.open()
        state = self._check_channel(channel)
        iface = self._iface_for_channel(channel)
        bitrate = int(config["bitrate"])
        sample_point = config.get("sample_point")
        fd = bool(config.get("fd", False))
        mode = config.get("mode", "normal")
        if mode not in ("normal", "listen_only"):
            raise HscantError("mode must be 'normal' or 'listen_only'")
        nom = calc_bittiming(self.bt_const, bitrate, sample_point, data_phase=False)
        data_timing = None
        data_bitrate = config.get("data_bitrate")
        if fd:
            if data_bitrate is None:
                data_bitrate = bitrate
            data_bitrate = int(data_bitrate)
            data_timing = calc_bittiming(
                self.bt_const_ext, data_bitrate, config.get("data_sample_point"), data_phase=True
            )
        if (self._feature & GS_CAN_FEATURE_FD) == 0 and fd:
            raise UnsupportedError("this firmware does not report CAN FD support")
        if config.get("termination") is not None and (self._feature & GS_CAN_FEATURE_TERMINATION) == 0:
            raise UnsupportedError("this firmware does not report termination control support")

        if state.open:
            self._ctrl_out(iface, BREQ_MODE, channel, struct.pack("<II", DEVMODE_RESET, 0))
        self._ctrl_out(
            iface,
            BREQ_BITTIMING,
            channel,
            struct.pack(
                "<5I",
                nom["prop_seg"],
                nom["phase_seg1"],
                nom["phase_seg2"],
                nom["sjw"],
                nom["brp"],
            ),
        )
        if data_timing is not None:
            self._ctrl_out(
                iface,
                BREQ_DATA_BITTIMING,
                channel,
                struct.pack(
                    "<5I",
                    data_timing["prop_seg"],
                    data_timing["phase_seg1"],
                    data_timing["phase_seg2"],
                    data_timing["sjw"],
                    data_timing["brp"],
                ),
            )
        flags = GS_CAN_MODE_HW_TIMESTAMP
        if fd:
            flags |= GS_CAN_MODE_FD
        if mode == "listen_only":
            flags |= GS_CAN_MODE_LISTEN_ONLY
        self._ctrl_out(iface, BREQ_MODE, channel, struct.pack("<II", DEVMODE_START, flags))

        applied = {
            "backend": self.backend_name,
            "mode": mode,
            "bitrate": bitrate,
            "data_bitrate": data_bitrate,
            "fd": fd,
            "sample_point": nom["actual_sample_point"],
            "data_sample_point": data_timing["actual_sample_point"] if data_timing else None,
            "nominal_timing": {k: nom[k] for k in ("prop_seg", "phase_seg1", "phase_seg2", "sjw", "brp")},
            "data_timing": (
                {k: data_timing[k] for k in ("prop_seg", "phase_seg1", "phase_seg2", "sjw", "brp")}
                if data_timing
                else None
            ),
            "actual_bitrate": nom["actual_bitrate"],
            "actual_data_bitrate": data_timing["actual_bitrate"] if data_timing else None,
        }
        if config.get("termination") is not None:
            applied["termination"] = bool(config["termination"])
        with state.lock:
            state.open = True
            state.config = applied
            state.clear_frames()
        if config.get("termination") is not None:
            self.set_termination(channel, bool(config["termination"]))
        return {"channel": channel, "config": applied}

    def close_channel(self, channel: int) -> Dict:
        state = self._check_channel(channel)
        with state.lock:
            was_open = state.open
            state.open = False
            state.config = {}
        if was_open and self._opened:
            try:
                self._ctrl_out(self._iface_for_channel(channel), BREQ_MODE, channel, struct.pack("<II", DEVMODE_RESET, 0))
            except Exception:
                pass
        return {"channel": channel, "closed": bool(was_open)}

    def _query_batch_limit(self, iface: _Interface) -> int:
        if iface.interface_number != 0:
            return 1
        try:
            reply = self._ctrl_in(iface, 0x50, 9, 8)
        except (HscantError, OSError):
            # Legacy firmware can stall an unsupported control request.
            return 1
        if len(reply) != 8 or reply[:4] != b"HGB1":
            return 1
        capacity = int.from_bytes(reply[4:], "little")
        return capacity if 2 <= capacity <= 4 else 1

    def max_batch_frames(self) -> int:
        if self.mode != MODE_GS_USB_1IF:
            return 1
        if self._opened:
            if self._batch_limit is None:
                self._batch_limit = self._query_batch_limit(self._interfaces[0])
            return self._batch_limit

        # A capability query alone must not start a reader or open CAN channels.
        raw = _open_raw_interface(self._paths[0])
        try:
            return self._query_batch_limit(_Interface(raw, 0))
        finally:
            winusb.WinUsb_Free(raw["iface"])
            kernel.CloseHandle(raw["file"])

    def _encode_frame(self, frame: Frame) -> bytes:
        can_id = frame.can_id | (CAN_EFF_FLAG if frame.ext else 0) | (CAN_RTR_FLAG if frame.rtr else 0)
        length = dlc_to_len(frame.dlc)
        payload = frame.data[:length].ljust(length, b"\x00")
        if frame.fd:
            payload = payload.ljust(64, b"\x00")
        else:
            payload = payload.ljust(8, b"\x00")
        flags = (GS_CAN_FLAG_FD if frame.fd else 0) | (GS_CAN_FLAG_BRS if frame.brs and frame.fd else 0)
        # Keep each transmission distinct, reserving 0xffffffff for RX.
        echo = self._next_echo
        self._next_echo = (echo + 1) % 0xFFFFFFFF
        return struct.pack("<IIBBBB", echo, can_id, frame.dlc, frame.channel, flags, 0) + payload

    @staticmethod
    def _write_packet(iface: _Interface, packet: bytes) -> None:
        buf = (c.c_ubyte * len(packet))(*packet)
        done = w.ULONG(0)
        with iface.write_lock:
            ok = winusb.WinUsb_WritePipe(
                iface.iface, iface.bulk_out, buf, len(packet), c.byref(done), None
            )
        if not ok or done.value != len(packet):
            err = c.get_last_error()
            raise HscantError(f"USB write failed: {c.WinError(err)}")

    def _submit(self, iface: _Interface, frames: List[Frame]) -> None:
        header = b""
        if len(frames) > 1:
            header = struct.pack("<4s4xBB2x", b"HGB1", len(frames), 0xFF)
        packet = header + b"".join(self._encode_frame(frame) for frame in frames)
        try:
            self._write_packet(iface, packet)
        except (HscantError, OSError):
            for frame in frames:
                self._inc(frame.channel, "tx_errors")
            raise
        for frame in frames:
            self._inc(frame.channel, "tx")

    def _send_batch(self, frames: List[Frame]) -> None:
        self._submit(self._interfaces[0], frames)

    def send_frame(self, channel: int, frame: Frame) -> Dict:
        self._require_open(channel)
        if not self._opened:
            raise HscantError("device is closed")
        self._submit(self._iface_for_channel(channel), [frame])
        length = dlc_to_len(frame.dlc)
        return {
            "channel": channel,
            "id": f"0x{frame.can_id:X}",
            "ext": frame.ext,
            "rtr": frame.rtr,
            "fd": frame.fd,
            "brs": frame.brs,
            "dlc": frame.dlc,
            "len": length,
            "sent": True,
        }

    def set_termination(self, channel: int, enabled: bool) -> Dict:
        if not self._opened:
            self.open()
        self._check_channel(channel)
        if self._feature & GS_CAN_FEATURE_TERMINATION == 0:
            raise UnsupportedError("firmware does not report termination control support")
        iface = self._iface_for_channel(channel)
        self._ctrl_out(iface, BREQ_SET_TERMINATION, channel, struct.pack("<I", 1 if enabled else 0))
        state = self._states[channel]
        state.config["termination"] = bool(enabled)
        return {"channel": channel, "enabled": bool(enabled), "supported": True}

    def close(self) -> None:
        if self._closed:
            return
        for idx, state in enumerate(self._states):
            with state.lock:
                was_open = state.open
                state.open = False
                state.config = {}
            if was_open:
                try:
                    self._ctrl_out(
                        self._iface_for_channel(idx),
                        BREQ_MODE,
                        idx,
                        struct.pack("<II", DEVMODE_RESET, 0),
                    )
                except Exception:
                    pass
        self._stop.set()
        threads = self._threads
        self._threads = []
        for thread in threads:
            thread.join(timeout=1.0)
        for iface in self._interfaces:
            try:
                winusb.WinUsb_Free(iface.iface)
            except Exception:
                pass
            try:
                kernel.CloseHandle(iface.file)
            except Exception:
                pass
        self._interfaces = []
        self._opened = False
        super().close()
