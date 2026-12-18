"""Linux SocketCAN backend for HScanT single-interface gs_usb mode."""

from __future__ import annotations

import glob
import os
import socket
import struct
import subprocess
import sys
import threading
import time
from typing import Dict, List, Optional

from ..model import (
    CAN_EFF_FLAG,
    CAN_RTR_FLAG,
    Frame,
    HscantError,
    MODE_GS_USB_1IF,
    MODE_GS_USB_4IF,
    UnsupportedError,
    dlc_to_len,
    len_to_dlc,
)
from .base import BaseBackend

IS_LINUX = sys.platform.startswith("linux")
SOL_CAN_RAW = getattr(socket, "SOL_CAN_RAW", 101)
CAN_RAW_FD_FRAMES = getattr(socket, "CAN_RAW_FD_FRAMES", 5)
CANFD_BRS = 0x01


def _read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def _usb_devices() -> List[Dict]:
    if not IS_LINUX:
        return []
    found = []
    for path in glob.glob("/sys/bus/usb/devices/*"):
        if _read_text(os.path.join(path, "idVendor")).lower() != "1d50":
            continue
        if _read_text(os.path.join(path, "idProduct")).lower() != "606f":
            continue
        devname = os.path.basename(path)
        num_ifaces = _read_text(os.path.join(path, "bNumInterfaces"))
        try:
            iface_count = int(num_ifaces)
        except ValueError:
            iface_count = len(glob.glob(os.path.join(path, f"{devname}:*")))
        serial = _read_text(os.path.join(path, "serial"))
        product = _read_text(os.path.join(path, "product")) or "HScanT"
        can_ifaces = []
        real_usb = os.path.realpath(path)
        for netdir in glob.glob("/sys/class/net/*"):
            iface_name = os.path.basename(netdir)
            dev_link = os.path.join(netdir, "device")
            if not os.path.exists(dev_link):
                continue
            real_dev = os.path.realpath(dev_link)
            if real_dev == real_usb or real_dev.startswith(real_usb + os.sep):
                can_ifaces.append(iface_name)

        def net_sort_key(name: str):
            digits = "".join(ch for ch in name if ch.isdigit())
            return (int(digits) if digits else 0, name)

        can_ifaces.sort(key=net_sort_key)
        found.append(
            {
                "id": serial or f"linux-{devname}",
                "serial": serial,
                "product": product,
                "manufacturer": "HScanT",
                "firmware": None,
                "mode": MODE_GS_USB_1IF if iface_count == 1 else MODE_GS_USB_4IF,
                "interfaces": iface_count,
                "interfaces_available": can_ifaces,
                "location": devname,
                "paths": [path],
            }
        )
    return found


def enumerate_devices() -> List[Dict]:
    devices = []
    for item in _usb_devices():
        if item["mode"] == MODE_GS_USB_4IF:
            item.update(
                {
                    "backend": "unsupported",
                    "channels": 4,
                    "supported": False,
                    "hint": "Linux 下请双击按键切换到 gs_usb Linux 单接口模式（自检绿灯），"
                    "或切到 SLCAN（自检蓝灯）；当前 4 路 WinUSB 模式未在 Linux 提供后端。",
                }
            )
            devices.append(item)
            continue
        ifaces = item.get("interfaces_available", [])
        hint = None
        if len(ifaces) < 4:
            hint = (
                "未发现 4 个 SocketCAN 接口（当前: "
                + (", ".join(ifaces) if ifaces else "无")
                + "）。请确认内核 gs_usb 驱动已加载且支持多通道、设备处于自检绿灯模式。"
            )
        devices.append(
            {
                "id": item["id"],
                "serial": item["serial"],
                "product": item["product"],
                "manufacturer": item["manufacturer"],
                "firmware": None,
                "mode": MODE_GS_USB_1IF,
                "backend": "socketcan",
                "channels": 4,
                "interfaces": 1,
                "interfaces_available": ifaces,
                "location": item["location"],
                "paths": ifaces,
                "supported": True,
                "hint": hint,
            }
        )
    return devices


def _run_ip(args: List[str]) -> None:
    try:
        proc = subprocess.run(["ip", *args], capture_output=True, text=True, timeout=10)
    except FileNotFoundError as exc:
        raise HscantError("`ip` command not found; install iproute2") from exc
    except subprocess.TimeoutExpired as exc:
        raise HscantError(f"`ip {' '.join(args)}` timed out") from exc
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        low = err.lower()
        if "operation not permitted" in low or "permission denied" in low:
            raise HscantError(
                "SocketCAN configuration requires root or CAP_NET_ADMIN: "
                f"{err}. Start MCP with sudo or grant CAP_NET_ADMIN."
            )
        raise HscantError(f"`ip {' '.join(args)}` failed: {err}")


class SocketCanBackend(BaseBackend):
    backend_name = "socketcan"
    mode = MODE_GS_USB_1IF

    def __init__(self, descriptor: Dict) -> None:
        if not IS_LINUX:
            raise UnsupportedError("SocketCAN backend is only available on Linux")
        super().__init__(descriptor)
        self._ifnames: List[str] = list(descriptor.get("interfaces_available", []))
        self._socks: Dict[int, socket.socket] = {}
        self._threads: Dict[int, threading.Thread] = {}
        self._stops: Dict[int, threading.Event] = {}
        self._write_locks: Dict[int, threading.Lock] = {}

    def open(self) -> None:
        if len(self._ifnames) < self.channel_count:
            hint = self.descriptor.get("hint") or "SocketCAN interfaces are missing"
            raise HscantError(
                f"{hint} Expected can interfaces {self.channel_count}, found {len(self._ifnames)}"
            )

    def _ifname(self, channel: int) -> str:
        if channel < 0 or channel >= len(self._ifnames):
            hint = self.descriptor.get("hint") or f"SocketCAN interface for channel {channel} is missing"
            raise HscantError(hint)
        return self._ifnames[channel]

    def open_channel(self, channel: int, config: Dict) -> Dict:
        self._check_channel(channel)
        ifname = self._ifname(channel)
        if channel in self._socks:
            self.close_channel(channel)
        bitrate = int(config["bitrate"])
        sample_point = config.get("sample_point")
        data_bitrate = config.get("data_bitrate")
        data_sample_point = config.get("data_sample_point")
        fd = bool(config.get("fd", False))
        mode = config.get("mode", "normal")
        if mode not in ("normal", "listen_only"):
            raise HscantError("mode must be 'normal' or 'listen_only'")
        if fd and data_bitrate is None:
            data_bitrate = bitrate

        _run_ip(["link", "set", "dev", ifname, "down"])
        type_args = ["link", "set", "dev", ifname, "type", "can", "bitrate", str(bitrate)]
        if sample_point is not None:
            type_args += ["sample-point", f"{float(sample_point):.4f}"]
        if fd:
            type_args += [
                "dbitrate",
                str(int(data_bitrate)),
                "dsample-point",
                f"{float(data_sample_point if data_sample_point is not None else 0.75):.4f}",
                "fd",
                "on",
            ]
        else:
            type_args += ["fd", "off"]
        if mode == "listen_only":
            type_args += ["listen-only", "on"]
        if config.get("termination") is not None:
            type_args += ["termination", "120" if config["termination"] else "0"]
        _run_ip(type_args)
        if fd:
            _run_ip(["link", "set", "dev", ifname, "mtu", "72"])
        _run_ip(["link", "set", "dev", ifname, "up"])

        sock = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
        if fd:
            sock.setsockopt(SOL_CAN_RAW, CAN_RAW_FD_FRAMES, 1)
        sock.bind((ifname,))
        sock.settimeout(0.1)
        self._socks[channel] = sock
        self._write_locks[channel] = threading.Lock()
        stop = threading.Event()
        self._stops[channel] = stop
        thread = threading.Thread(target=self._reader_loop, args=(channel, sock, stop), daemon=True)
        thread.start()
        self._threads[channel] = thread

        state = self._states[channel]
        applied = {
            "backend": self.backend_name,
            "mode": mode,
            "interface": ifname,
            "bitrate": bitrate,
            "data_bitrate": int(data_bitrate) if fd else None,
            "fd": fd,
            "sample_point": sample_point,
            "data_sample_point": data_sample_point,
        }
        if config.get("termination") is not None:
            applied["termination"] = bool(config["termination"])
        with state.lock:
            state.open = True
            state.config = applied
            state.clear_frames()
        return {"channel": channel, "config": applied}

    def _reader_loop(self, channel: int, sock: socket.socket, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                raw = sock.recv(72)
            except socket.timeout:
                continue
            except OSError:
                if stop.is_set():
                    break
                self._inc(channel, "rx_errors")
                time.sleep(0.01)
                continue
            if raw:
                self._parse_frame(channel, raw)

    def _parse_frame(self, channel: int, raw: bytes) -> None:
        if len(raw) == 16:
            can_id, dlc = struct.unpack_from("<IB", raw, 0)
            if can_id & 0x20000000:
                return
            ext = bool(can_id & CAN_EFF_FLAG)
            rtr = bool(can_id & CAN_RTR_FLAG)
            can_id &= 0x1FFFFFFF
            length = min(dlc, 8)
            data = bytes(raw[8 : 8 + length])
            frame = Frame(
                channel=channel,
                can_id=can_id,
                ext=ext,
                rtr=rtr,
                fd=False,
                brs=False,
                dlc=length,
                data=data,
                direction="rx",
                host_time=time.monotonic(),
            )
            self._push_frame(frame)
        elif len(raw) == 72:
            can_id, length, flags, _, _ = struct.unpack_from("<IBBBB", raw, 0)
            if can_id & 0x20000000:
                return
            ext = bool(can_id & CAN_EFF_FLAG)
            rtr = bool(can_id & CAN_RTR_FLAG)
            can_id &= 0x1FFFFFFF
            if length > 64:
                return
            data = bytes(raw[8 : 8 + length])
            try:
                dlc = len_to_dlc(length, True)
            except HscantError:
                return
            frame = Frame(
                channel=channel,
                can_id=can_id,
                ext=ext,
                rtr=rtr,
                fd=True,
                brs=bool(flags & CANFD_BRS),
                dlc=dlc,
                data=data,
                direction="rx",
                host_time=time.monotonic(),
            )
            self._push_frame(frame)

    def send_frame(self, channel: int, frame: Frame) -> Dict:
        self._require_open(channel)
        sock = self._socks.get(channel)
        if sock is None:
            raise HscantError(f"channel {channel} socket is not open")
        can_id = frame.can_id | (CAN_EFF_FLAG if frame.ext else 0) | (CAN_RTR_FLAG if frame.rtr else 0)
        length = dlc_to_len(frame.dlc)
        payload = frame.data[:length].ljust(length, b"\x00")
        if frame.fd:
            data64 = payload.ljust(64, b"\x00")
            flags = CANFD_BRS if frame.brs else 0
            packet = struct.pack("<IBBBB64s", can_id, length, flags, 0, 0, data64)
        else:
            data8 = payload.ljust(8, b"\x00")
            packet = struct.pack("<IB3x8s", can_id, length, data8)
        lock = self._write_locks.get(channel)
        if lock is None:
            raise HscantError(f"channel {channel} write lock missing")
        try:
            with lock:
                sent = sock.send(packet)
        except OSError as exc:
            self._inc(channel, "tx_errors")
            raise HscantError(f"SocketCAN send failed: {exc}") from exc
        if sent != len(packet):
            self._inc(channel, "tx_errors")
            raise HscantError(f"SocketCAN short send {sent}/{len(packet)}")
        self._inc(channel, "tx")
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

    def close_channel(self, channel: int) -> Dict:
        state = self._check_channel(channel)
        with state.lock:
            was_open = state.open
            state.open = False
            state.config = {}
        stop = self._stops.pop(channel, None)
        if stop is not None:
            stop.set()
        thread = self._threads.pop(channel, None)
        if thread is not None:
            thread.join(timeout=1.0)
        sock = self._socks.pop(channel, None)
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        self._write_locks.pop(channel, None)
        if was_open and channel < len(self._ifnames):
            try:
                _run_ip(["link", "set", "dev", self._ifnames[channel], "down"])
            except HscantError:
                pass
        return {"channel": channel, "closed": was_open}

    def set_termination(self, channel: int, enabled: bool) -> Dict:
        self._check_channel(channel)
        ifname = self._ifname(channel)
        value = "120" if enabled else "0"
        try:
            _run_ip(["link", "set", "dev", ifname, "type", "can", "termination", value])
        except HscantError as exc:
            raise UnsupportedError(
                f"SocketCAN termination control failed (kernel/iproute2 may not support it): {exc}"
            ) from exc
        self._states[channel].config["termination"] = bool(enabled)
        return {"channel": channel, "enabled": bool(enabled), "supported": True}

    def close(self) -> None:
        if self._closed:
            return
        for channel in list(self._socks.keys()):
            try:
                self.close_channel(channel)
            except Exception:
                pass
        super().close()
