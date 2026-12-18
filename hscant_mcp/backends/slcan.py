"""Cross-platform SLCAN (USB CDC-ACM) backend for HScanT."""

from __future__ import annotations

import threading
import time
from typing import Dict, List, Optional

from ..model import (
    Frame,
    HscantError,
    MODE_SLCAN,
    UnsupportedError,
    dlc_to_len,
)
from .base import BaseBackend

try:
    import serial
    from serial.tools import list_ports

    SERIAL_AVAILABLE = True
except Exception:
    serial = None
    list_ports = None
    SERIAL_AVAILABLE = False

DLC_CHARS = "0123456789ABCDEF"
BAUD_TO_INDEX = {
    10_000: "0",
    20_000: "1",
    50_000: "2",
    100_000: "3",
    125_000: "4",
    250_000: "5",
    500_000: "6",
    800_000: "7",
    1_000_000: "8",
}
DATA_BAUD_TO_MBPS = {
    2_000_000: "2",
    4_000_000: "4",
    5_000_000: "5",
    8_000_000: "8",
}


def _decode_dlc_char(ch: str) -> int:
    ch = ch.upper()
    if "0" <= ch <= "8":
        return int(ch)
    if ch == "9":
        return 9
    if ch in "ABCDEF":
        return 10 + (ord(ch) - ord("A"))
    return -1


def _port_parent(port) -> str:
    location = getattr(port, "location", None)
    if location:
        return location.split(":", 1)[0]
    hwid = getattr(port, "hwid", "") or ""
    return hwid.split(" LOCATION=")[0].split(" SER=")[0]


def enumerate_devices() -> List[Dict]:
    if not SERIAL_AVAILABLE:
        return []
    ports = []
    try:
        for port in list_ports.comports():
            if getattr(port, "vid", None) == 0x34B7 and getattr(port, "pid", None) == 0xFFFF:
                ports.append(port)
    except Exception:
        return []

    groups: Dict[str, List] = {}
    for port in ports:
        parent = _port_parent(port)
        key = parent or getattr(port, "serial_number", "") or port.device
        groups.setdefault(key, []).append(port)

    devices = []
    for parent_key, group in groups.items():
        group.sort(key=lambda p: (getattr(p, "location", "") or "", p.device))
        serial_number = getattr(group[0], "serial_number", "") or ""
        devices.append(
            {
                "id": serial_number or f"slcan-{parent_key}",
                "serial": serial_number,
                "product": "HScanT SLCAN",
                "manufacturer": "HPMicro",
                "firmware": None,
                "mode": MODE_SLCAN,
                "backend": "slcan",
                "channels": len(group),
                "interfaces": len(group),
                "serial_ports": [p.device for p in group],
                "location": parent_key,
                "paths": [p.device for p in group],
                "supported": len(group) > 0,
                "hint": None
                if len(group) == 4
                else f"Expected 4 CDC-ACM serial ports, found {len(group)}",
                "requires_root": False,
            }
        )
    return devices


class SlcanBackend(BaseBackend):
    backend_name = "slcan"
    mode = MODE_SLCAN

    def __init__(self, descriptor: Dict) -> None:
        if not SERIAL_AVAILABLE:
            raise UnsupportedError(
                "pyserial is not installed; install it with: pip install pyserial"
            )
        super().__init__(descriptor)
        self._ports: List[str] = list(descriptor.get("serial_ports", []))
        if not self._ports:
            # Some callers may pass 'paths' directly.
            self._ports = list(descriptor.get("paths", []))
        self._ser: Dict[int, "serial.Serial"] = {}
        self._threads: Dict[int, threading.Thread] = {}
        self._stops: Dict[int, threading.Event] = {}
        self._locks: Dict[int, threading.Lock] = {}
        self.channel_count = max(1, len(self._ports))

    def open(self) -> None:
        if not SERIAL_AVAILABLE:
            raise UnsupportedError("pyserial is not installed")
        if not self._ports:
            raise HscantError("no SLCAN serial ports found for this device")

    def _port(self, channel: int) -> str:
        if channel < 0 or channel >= len(self._ports):
            raise HscantError(
                f"SLCAN serial port for channel {channel} is missing; found {len(self._ports)} ports"
            )
        return self._ports[channel]

    def _open_serial(self, port: str):
        try:
            return serial.Serial(port=port, baudrate=115200, timeout=0.05, write_timeout=1.0)
        except Exception as exc:
            raise HscantError(f"cannot open SLCAN serial port {port}: {exc}") from exc

    def _drain(self, ser) -> None:
        try:
            waiting = ser.in_waiting
            if waiting:
                ser.read(waiting)
        except Exception:
            pass

    def open_channel(self, channel: int, config: Dict) -> Dict:
        self._check_channel(channel)
        if channel in self._ser:
            self.close_channel(channel)
        port = self._port(channel)
        bitrate = int(config["bitrate"])
        if bitrate not in BAUD_TO_INDEX:
            raise UnsupportedError(
                f"SLCAN supports bitrate in {sorted(BAUD_TO_INDEX)}; got {bitrate}"
            )
        sample_point = config.get("sample_point")
        data_bitrate = config.get("data_bitrate")
        fd = bool(config.get("fd", False))
        mode = config.get("mode", "normal")
        if mode not in ("normal", "listen_only"):
            raise HscantError("mode must be 'normal' or 'listen_only'")
        if mode == "listen_only":
            raise UnsupportedError("SLCAN mode listen-only is not supported by this firmware")
        if fd:
            if data_bitrate is None:
                raise HscantError(
                    "SLCAN CAN FD requires data_bitrate (supported: 2000000, 4000000, 5000000, 8000000)"
                )
            data_bitrate = int(data_bitrate)
            if data_bitrate not in DATA_BAUD_TO_MBPS:
                raise UnsupportedError(
                    f"SLCAN CAN FD data_bitrate must be one of {sorted(DATA_BAUD_TO_MBPS)}; got {data_bitrate}"
                )
        ser = self._open_serial(port)
        try:
            # Bind this CDC port to its CAN channel for vendor config commands.
            ser.write(f"r_can{channel}".encode("ascii"))
            time.sleep(0.03)
            self._drain(ser)
            ser.write(f"S{BAUD_TO_INDEX[bitrate]}\r".encode("ascii"))
            time.sleep(0.02)
            if fd:
                ser.write(f"Y{DATA_BAUD_TO_MBPS[int(data_bitrate)]}\r".encode("ascii"))
                time.sleep(0.02)
            ser.write(b"O\r")
            time.sleep(0.03)
            self._drain(ser)
            if config.get("termination") is not None:
                ser.write(
                    f"hpm_cfg_s_120r_{1 if config['termination'] else 0}".encode("ascii")
                )
                time.sleep(0.03)
        except Exception as exc:
            try:
                ser.close()
            except Exception:
                pass
            raise HscantError(f"failed to configure SLCAN port {port}: {exc}") from exc

        self._ser[channel] = ser
        self._locks[channel] = threading.Lock()
        stop = threading.Event()
        self._stops[channel] = stop
        thread = threading.Thread(target=self._reader_loop, args=(channel, ser, stop), daemon=True)
        thread.start()
        self._threads[channel] = thread
        state = self._states[channel]
        applied = {
            "backend": self.backend_name,
            "mode": mode,
            "interface": port,
            "bitrate": bitrate,
            "data_bitrate": int(data_bitrate) if fd else None,
            "fd": fd,
            "sample_point": None,
            "note": "SLCAN timing/sample point is fixed by firmware; values are not host-configurable",
        }
        if sample_point is not None:
            applied["ignored_sample_point"] = sample_point
        if config.get("termination") is not None:
            applied["termination"] = bool(config["termination"])
        with state.lock:
            state.open = True
            state.config = applied
            state.clear_frames()
        return {"channel": channel, "config": applied}

    def _reader_loop(self, channel: int, ser, stop: threading.Event) -> None:
        buffer = bytearray()
        while not stop.is_set():
            try:
                data = ser.read(256)
            except Exception:
                if stop.is_set():
                    break
                self._inc(channel, "rx_errors")
                time.sleep(0.02)
                continue
            if not data:
                continue
            buffer.extend(data)
            while True:
                idx = buffer.find(b"\r")
                if idx < 0:
                    if len(buffer) > 4096:
                        del buffer[:-1024]
                    break
                line = bytes(buffer[:idx]).strip()
                del buffer[: idx + 1]
                if line:
                    self._parse_line(channel, line)

    def _parse_line(self, channel: int, line: bytes) -> None:
        try:
            text = line.decode("ascii", errors="ignore").strip()
        except Exception:
            return
        if not text:
            return
        cmd = text[0]
        if cmd not in "tTrRdDbB":
            return
        ext = cmd in "TRDB"
        fd = cmd in "dDbB"
        brs = cmd in "bB"
        rtr = cmd in "rR"
        id_len = 8 if ext else 3
        if len(text) < 1 + id_len + 1:
            return
        try:
            can_id = int(text[1 : 1 + id_len], 16)
        except ValueError:
            return
        dlc = _decode_dlc_char(text[1 + id_len])
        if dlc < 0:
            return
        length = dlc_to_len(dlc)
        data_start = 2 + id_len
        data = b""
        if not rtr and length > 0:
            data_hex = text[data_start : data_start + 2 * length]
            if len(data_hex) < 2 * length:
                return
            try:
                data = bytes.fromhex(data_hex)
            except ValueError:
                return
        frame = Frame(
            channel=channel,
            can_id=can_id,
            ext=ext,
            rtr=rtr,
            fd=fd,
            brs=brs,
            dlc=dlc,
            data=data,
            direction="rx",
            host_time=time.monotonic(),
        )
        self._push_frame(frame)

    def send_frame(self, channel: int, frame: Frame) -> Dict:
        self._require_open(channel)
        ser = self._ser.get(channel)
        if ser is None:
            raise HscantError(f"channel {channel} serial port is not open")
        if frame.ext:
            id_text = f"{frame.can_id:08X}"
            if frame.rtr:
                cmd = "R"
            elif frame.fd:
                cmd = "B" if frame.brs else "D"
            else:
                cmd = "T"
        else:
            id_text = f"{frame.can_id:03X}"
            if frame.rtr:
                cmd = "r"
            elif frame.fd:
                cmd = "b" if frame.brs else "d"
            else:
                cmd = "t"
        dlc_char = DLC_CHARS[frame.dlc]
        length = dlc_to_len(frame.dlc)
        payload = frame.data[:length].ljust(length, b"\x00")
        data_text = "" if frame.rtr else payload.hex().upper()
        command = f"{cmd}{id_text}{dlc_char}{data_text}\r".encode("ascii")
        lock = self._locks.get(channel)
        if lock is None:
            raise HscantError(f"channel {channel} write lock missing")
        try:
            with lock:
                written = ser.write(command)
        except Exception as exc:
            self._inc(channel, "tx_errors")
            raise HscantError(f"SLCAN write failed: {exc}") from exc
        if written != len(command):
            self._inc(channel, "tx_errors")
            raise HscantError(f"SLCAN short write {written}/{len(command)}")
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
        ser = self._ser.pop(channel, None)
        lock = self._locks.pop(channel, None)
        if ser is not None:
            if was_open:
                try:
                    with lock:
                        ser.write(b"C\r")
                except Exception:
                    pass
            try:
                ser.close()
            except Exception:
                pass
        return {"channel": channel, "closed": was_open}

    def set_termination(self, channel: int, enabled: bool) -> Dict:
        self._check_channel(channel)
        port = self._port(channel)
        command = f"hpm_cfg_s_120r_{1 if enabled else 0}".encode("ascii")
        ser = self._ser.get(channel)
        temporary = False
        lock = self._locks.get(channel)
        if ser is None:
            ser = self._open_serial(port)
            temporary = True
            lock = threading.Lock()
        try:
            with lock:
                ser.write(f"r_can{channel}".encode("ascii"))
                time.sleep(0.02)
                ser.write(command)
                time.sleep(0.05)
        finally:
            if temporary:
                try:
                    ser.close()
                except Exception:
                    pass
        self._states[channel].config["termination"] = bool(enabled)
        return {
            "channel": channel,
            "enabled": bool(enabled),
            "supported": True,
            "note": "SLCAN vendor command sent",
        }

    def close(self) -> None:
        if self._closed:
            return
        for channel in list(self._ser.keys()):
            try:
                self.close_channel(channel)
            except Exception:
                pass
        super().close()
