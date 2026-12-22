"""High-level WinUSB gs_usb API for HScanT."""

from __future__ import annotations

from dataclasses import dataclass, field
import queue
import struct
import threading
import time
from typing import Dict, List, Optional, Sequence, Union

from ._constants import (
    BATCH_CAP_VALUE,
    BATCH_MAGIC,
    BREQ_BATCH_CAP,
    BREQ_BITTIMING,
    BREQ_BT_CONST,
    BREQ_BT_CONST_EXT,
    BREQ_DATA_BITTIMING,
    BREQ_GET_TERMINATION,
    BREQ_HOST_FORMAT,
    BREQ_MODE,
    BREQ_SET_TERMINATION,
    CAN_EFF_FLAG,
    CAN_RTR_FLAG,
    DEVMODE_RESET,
    DEVMODE_START,
    DLC_TO_LEN,
    FEATURE_FD,
    FEATURE_TERMINATION,
    FLAG_BRS,
    FLAG_FD,
    LEN_TO_DLC,
    MODE_FD,
    MODE_GS_USB_1IF,
    MODE_GS_USB_4IF,
    MODE_HW_TIMESTAMP,
    MODE_LABELS,
    MODE_LISTEN_ONLY,
)
from ._errors import DeviceBusyError, HscantError, UnsupportedError
from ._timing import (
    BitTimingConst,
    DEFAULT_DATA_BTC,
    DEFAULT_NOMINAL_BTC,
    calc_bittiming,
)
from . import _winusb

DataLike = Union[bytes, bytearray, List[int], str, None]


def dlc_to_len(dlc: int) -> int:
    return DLC_TO_LEN[dlc] if 0 <= dlc < len(DLC_TO_LEN) else 0


def len_to_dlc(length: int, fd: bool = False) -> int:
    limit = 64 if fd else 8
    if length < 0 or length > limit:
        raise HscantError(f"invalid payload length {length} for {'CAN FD' if fd else 'classic CAN'}")
    if length <= 8:
        return length
    if not fd or length not in LEN_TO_DLC:
        raise HscantError(f"invalid CAN FD payload length {length}; allowed: 0-8,12,16,20,24,32,48,64")
    return LEN_TO_DLC[length]


def _parse_data(data: DataLike) -> bytes:
    if data is None:
        return b""
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    if isinstance(data, str):
        text = "".join(data.split()).replace(",", "").replace(":", "")
        if text.lower().startswith("0x"):
            text = text[2:]
        if len(text) % 2:
            raise HscantError("hex data must have an even number of digits")
        try:
            return bytes.fromhex(text)
        except ValueError as exc:
            raise HscantError(f"invalid hex data: {exc}") from exc
    if isinstance(data, (list, tuple)):
        try:
            return bytes(int(x) & 0xFF for x in data)
        except (TypeError, ValueError) as exc:
            raise HscantError(f"invalid data list: {exc}") from exc
    raise HscantError("data must be bytes, a byte list or a hex string")


@dataclass
class DeviceInfo:
    id: str
    serial: str
    product: str
    manufacturer: str
    firmware: Optional[str]
    hardware_version: Optional[str]
    mode: str
    channels: int
    interfaces: int
    paths: List[str]
    location: str
    error: Optional[str] = None

    @property
    def mode_label(self) -> str:
        return MODE_LABELS.get(self.mode, self.mode)

    @property
    def path(self) -> str:
        return self.paths[0] if self.paths else ""


@dataclass
class Frame:
    can_id: int
    data: DataLike = b""
    ext: Optional[bool] = None
    rtr: bool = False
    fd: bool = False
    brs: bool = False
    dlc: Optional[int] = None
    channel: int = 0
    echo_id: int = 0xFFFFFFFF
    timestamp_us: Optional[int] = None
    host_time: float = field(default_factory=time.monotonic)

    def __post_init__(self) -> None:
        if isinstance(self.can_id, bool) or not isinstance(self.can_id, int) or self.can_id < 0:
            raise HscantError("can_id must be a non-negative integer")
        if self.can_id > 0x1FFFFFFF:
            raise HscantError("can_id exceeds 29 bits")
        if self.ext is None:
            self.ext = self.can_id > 0x7FF
        elif not self.ext and self.can_id > 0x7FF:
            raise HscantError("standard ID exceeds 11 bits")
        if self.rtr and self.fd:
            raise HscantError("CAN FD does not support RTR")
        if self.brs and not self.fd:
            raise HscantError("brs requires fd=True")
        data = _parse_data(self.data)
        if self.rtr:
            data = b""
        if self.dlc is None:
            self.dlc = len_to_dlc(len(data), self.fd)
        else:
            if isinstance(self.dlc, bool) or not isinstance(self.dlc, int):
                raise HscantError("dlc must be an integer")
            if not 0 <= self.dlc <= (15 if self.fd else 8):
                raise HscantError("invalid dlc for frame type")
            if not self.rtr and len(data) > dlc_to_len(self.dlc):
                raise HscantError("data length exceeds DLC payload length")
        if not self.rtr:
            data = data.ljust(dlc_to_len(self.dlc), b"\x00")
        self.data = data

    @property
    def is_echo(self) -> bool:
        return self.echo_id != 0xFFFFFFFF


class Channel:
    def __init__(self, device: "Device", index: int) -> None:
        self._device = device
        self.index = index
        self._queue: "queue.Queue[Frame]" = queue.Queue(maxsize=4096)
        self._lock = threading.Lock()
        self._open = False
        self.config: Dict = {}
        self.rx_dropped = 0

    @property
    def is_open(self) -> bool:
        return self._open

    def send(self, frame: Frame) -> int:
        if not self._open:
            raise HscantError(f"channel {self.index} is not open")
        if self.config.get("mode") == "listen_only":
            raise HscantError(f"channel {self.index} is listen-only")
        if frame.fd and not self.config.get("fd"):
            raise HscantError(f"channel {self.index} is not configured for CAN FD")
        frame.channel = self.index
        return self._device._send_frame(frame)

    def send_frames(self, frames: Sequence[Frame], batch_size: int = 2) -> Dict:
        items = list(frames)
        for frame in items:
            frame.channel = self.index
        return self._device.send_frames(items, batch_size)

    def recv(self, timeout: float = 0.5, max_frames: int = 100) -> List[Frame]:
        if not self._open:
            raise HscantError(f"channel {self.index} is not open")
        if timeout < 0:
            raise HscantError("timeout must be non-negative")
        if max_frames <= 0:
            raise HscantError("max_frames must be positive")
        frames: List[Frame] = []
        deadline = time.monotonic() + timeout
        while len(frames) < max_frames:
            remaining = max(0.0, deadline - time.monotonic())
            try:
                if frames:
                    frame = self._queue.get_nowait()
                else:
                    frame = self._queue.get(timeout=remaining)
            except queue.Empty:
                break
            frames.append(frame)
        return frames

    def recv_one(self, timeout: float = 0.5) -> Optional[Frame]:
        frames = self.recv(timeout=timeout, max_frames=1)
        return frames[0] if frames else None

    def set_termination(self, enabled: bool) -> None:
        self._device.set_termination(self.index, enabled)

    def get_termination(self) -> bool:
        return self._device.get_termination(self.index)

    def close(self) -> None:
        self._device.close_channel(self.index)

    def _push(self, frame: Frame) -> None:
        try:
            self._queue.put_nowait(frame)
        except queue.Full:
            self.rx_dropped += 1
            try:
                self._queue.get_nowait()
                self._queue.put_nowait(frame)
            except (queue.Empty, queue.Full):
                pass


class Device:
    def __init__(self, info: DeviceInfo) -> None:
        self.info = info
        self.mode = info.mode
        self.channel_count = info.channels
        self._interfaces: List[_winusb.WinUsbInterface] = []
        self._channels: List[Channel] = [Channel(self, i) for i in range(info.channels)]
        self._threads: List[threading.Thread] = []
        self._stop = threading.Event()
        self._opened = False
        self._echo_lock = threading.Lock()
        self._next_echo = 0
        self._batch_limit: Optional[int] = None
        self.features = 0
        self.bt_const = DEFAULT_NOMINAL_BTC
        self.bt_const_ext = DEFAULT_DATA_BTC

    def open(self) -> "Device":
        if self._opened:
            return self
        interfaces: List[_winusb.WinUsbInterface] = []
        try:
            for path in self.info.paths:
                interfaces.append(_winusb.WinUsbInterface.open(path))
            if not interfaces:
                raise HscantError("device has no WinUSB interfaces")
            self._interfaces = interfaces
            first = interfaces[0]
            first.control_out(BREQ_HOST_FORMAT, 1, struct.pack("<I", 0x0000BEEF))
            try:
                raw = first.control_in(BREQ_BT_CONST, 0, 40)
                values = struct.unpack("<10I", raw)
                self.features = values[0]
                self.bt_const = BitTimingConst(*values)
            except Exception:
                self.bt_const = DEFAULT_NOMINAL_BTC
                self.bt_const_ext = DEFAULT_DATA_BTC
            try:
                raw = first.control_in(BREQ_BT_CONST_EXT, 0, 72)
                values = struct.unpack("<18I", raw)
                self.features = values[0]
                self.bt_const = BitTimingConst(*values[0:10])
                self.bt_const_ext = BitTimingConst(values[0], values[1], *values[10:18])
            except Exception:
                pass
            self._stop.clear()
            self._threads = []
            for idx, iface in enumerate(interfaces):
                hint = idx if self.mode == MODE_GS_USB_4IF else 0
                thread = threading.Thread(
                    target=self._reader_loop, args=(iface, hint), daemon=True
                )
                thread.start()
                self._threads.append(thread)
            self._batch_limit = None
            self._opened = True
            return self
        except Exception:
            for iface in interfaces:
                try:
                    iface.close()
                except Exception:
                    pass
            self._interfaces = []
            raise

    def close(self) -> None:
        if not self._opened and not self._interfaces:
            return
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=1.0)
        self._threads = []
        for ch in self._channels:
            with ch._lock:
                was_open = ch._open
                ch._open = False
                ch.config = {}
            if was_open and self._interfaces:
                try:
                    self._iface_for_channel(ch.index).control_out(
                        BREQ_MODE, ch.index, struct.pack("<II", DEVMODE_RESET, 0)
                    )
                except Exception:
                    pass
        for iface in self._interfaces:
            try:
                iface.close()
            except Exception:
                pass
        self._interfaces = []
        self._opened = False
        self._batch_limit = None

    def __enter__(self) -> "Device":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _channel(self, channel: int) -> Channel:
        if isinstance(channel, bool) or not isinstance(channel, int):
            raise HscantError("channel must be an integer")
        if not 0 <= channel < self.channel_count:
            raise HscantError(f"invalid channel {channel}; expected 0..{self.channel_count - 1}")
        return self._channels[channel]

    def _iface_for_channel(self, channel: int) -> _winusb.WinUsbInterface:
        if self.mode == MODE_GS_USB_4IF:
            if channel < len(self._interfaces):
                return self._interfaces[channel]
        elif self._interfaces:
            return self._interfaces[0]
        raise HscantError(f"no WinUSB interface for channel {channel}")

    def channel(self, index: int) -> Channel:
        return self._channel(index)

    def open_channel(
        self,
        channel: int,
        bitrate: int = 500000,
        data_bitrate: Optional[int] = None,
        sample_point: Optional[float] = None,
        data_sample_point: Optional[float] = None,
        fd: Optional[bool] = None,
        mode: str = "normal",
        termination: Optional[bool] = None,
    ) -> Channel:
        if not self._opened:
            self.open()
        ch = self._channel(channel)
        if mode not in ("normal", "listen_only"):
            raise HscantError("mode must be 'normal' or 'listen_only'")
        if fd is None:
            fd = data_bitrate is not None
        if data_bitrate is not None and not fd:
            raise HscantError("data_bitrate was provided but fd is False")
        if bitrate <= 0:
            raise HscantError("bitrate must be positive")
        if fd and (self.features & FEATURE_FD) == 0:
            raise UnsupportedError("firmware does not report CAN FD support")
        if termination is not None and (self.features & FEATURE_TERMINATION) == 0:
            raise UnsupportedError("firmware does not report termination control support")

        nom = calc_bittiming(self.bt_const, bitrate, sample_point, data_phase=False)
        data_timing = None
        if fd:
            data_bitrate = int(data_bitrate) if data_bitrate is not None else bitrate
            data_timing = calc_bittiming(
                self.bt_const_ext, data_bitrate, data_sample_point, data_phase=True
            )
        iface = self._iface_for_channel(channel)
        if ch._open:
            iface.control_out(BREQ_MODE, channel, struct.pack("<II", DEVMODE_RESET, 0))
        iface.control_out(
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
            iface.control_out(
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
        flags = MODE_HW_TIMESTAMP
        if fd:
            flags |= MODE_FD
        if mode == "listen_only":
            flags |= MODE_LISTEN_ONLY
        iface.control_out(BREQ_MODE, channel, struct.pack("<II", DEVMODE_START, flags))

        config = {
            "mode": mode,
            "bitrate": bitrate,
            "data_bitrate": data_bitrate if fd else None,
            "fd": bool(fd),
            "sample_point": nom["actual_sample_point"],
            "data_sample_point": data_timing["actual_sample_point"] if data_timing else None,
            "actual_bitrate": nom["actual_bitrate"],
            "actual_data_bitrate": data_timing["actual_bitrate"] if data_timing else None,
            "nominal_timing": {
                k: nom[k] for k in ("prop_seg", "phase_seg1", "phase_seg2", "sjw", "brp")
            },
            "data_timing": (
                {k: data_timing[k] for k in ("prop_seg", "phase_seg1", "phase_seg2", "sjw", "brp")}
                if data_timing
                else None
            ),
        }
        if termination is not None:
            config["termination"] = bool(termination)
        with ch._lock:
            ch._open = True
            ch.config = config
            while True:
                try:
                    ch._queue.get_nowait()
                except queue.Empty:
                    break
        if termination is not None:
            self.set_termination(channel, bool(termination))
        return ch

    def close_channel(self, channel: int) -> None:
        ch = self._channel(channel)
        with ch._lock:
            was_open = ch._open
            ch._open = False
            ch.config = {}
        if was_open and self._opened:
            try:
                self._iface_for_channel(channel).control_out(
                    BREQ_MODE, channel, struct.pack("<II", DEVMODE_RESET, 0)
                )
            except Exception:
                pass

    def set_termination(self, channel: int, enabled: bool) -> None:
        if not self._opened:
            self.open()
        self._channel(channel)
        if (self.features & FEATURE_TERMINATION) == 0:
            raise UnsupportedError("firmware does not report termination control support")
        self._iface_for_channel(channel).control_out(
            BREQ_SET_TERMINATION, channel, struct.pack("<I", 1 if enabled else 0)
        )
        with self._channels[channel]._lock:
            self._channels[channel].config["termination"] = bool(enabled)

    def get_termination(self, channel: int) -> bool:
        if not self._opened:
            self.open()
        self._channel(channel)
        if (self.features & FEATURE_TERMINATION) == 0:
            raise UnsupportedError("firmware does not report termination control support")
        raw = self._iface_for_channel(channel).control_in(BREQ_GET_TERMINATION, channel, 4)
        return int.from_bytes(raw[:4], "little") != 0

    def max_batch_frames(self) -> int:
        if self.mode != MODE_GS_USB_1IF:
            return 1
        if not self._opened:
            self.open()
        if self._batch_limit is None:
            iface = self._interfaces[0]
            try:
                reply = iface.control_in(BREQ_BATCH_CAP, BATCH_CAP_VALUE, 8)
            except (HscantError, OSError):
                reply = b""
            if len(reply) == 8 and reply[:4] == BATCH_MAGIC:
                capacity = int.from_bytes(reply[4:], "little")
                self._batch_limit = capacity if 2 <= capacity <= 4 else 1
            else:
                self._batch_limit = 1
        return self._batch_limit

    def _next_echo_id(self) -> int:
        with self._echo_lock:
            echo = self._next_echo
            self._next_echo = (echo + 1) % 0xFFFFFFFF
            return echo

    def _encode_frame(self, frame: Frame, echo_id: int) -> bytes:
        can_id = frame.can_id
        if frame.ext:
            can_id |= CAN_EFF_FLAG
        if frame.rtr:
            can_id |= CAN_RTR_FLAG
        flags = (FLAG_FD if frame.fd else 0) | (FLAG_BRS if frame.brs and frame.fd else 0)
        payload = frame.data[:64].ljust(64 if frame.fd else 8, b"\x00")
        return struct.pack("<IIBBBB", echo_id, can_id, frame.dlc, frame.channel, flags, 0) + payload

    def _send_frame(self, frame: Frame) -> int:
        if not self._opened:
            raise HscantError("device is closed")
        self._channel(frame.channel)
        iface = self._iface_for_channel(frame.channel)
        echo = self._next_echo_id()
        iface.write(self._encode_frame(frame, echo))
        return echo

    def _send_batch(self, frames: List[Frame]) -> None:
        header = struct.pack("<4s4xBB2x", BATCH_MAGIC, len(frames), 0xFF)
        parts = [header]
        for frame in frames:
            parts.append(self._encode_frame(frame, self._next_echo_id()))
        self._interfaces[0].write(b"".join(parts))

    def send_frames(self, frames: Sequence[Frame], batch_size: int = 2) -> Dict:
        if not self._opened:
            raise HscantError("device is closed")
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or not 1 <= batch_size <= 4:
            raise HscantError("batch_size must be an integer within 1..4")
        items = list(frames)
        for frame in items:
            ch = self._channel(frame.channel)
            if not ch._open:
                raise HscantError(f"channel {frame.channel} is not open")
            if ch.config.get("mode") == "listen_only":
                raise HscantError(f"channel {frame.channel} is listen-only")
            if frame.fd and not ch.config.get("fd"):
                raise HscantError(f"channel {frame.channel} is not configured for CAN FD")

        limit = min(batch_size, self.max_batch_frames()) if batch_size > 1 else 1
        sent = batches = singles = 0
        while sent < len(items):
            end = sent
            for frame in items[sent : sent + limit]:
                if not (frame.fd and frame.brs) or frame.rtr:
                    break
                end += 1
            try:
                if end - sent >= 2:
                    self._send_batch(items[sent:end])
                    batches += 1
                    sent = end
                else:
                    self._send_frame(items[sent])
                    singles += 1
                    sent += 1
            except (HscantError, OSError) as exc:
                raise HscantError(
                    f"{sent}/{len(items)} submitted before failure; no retry: {exc}"
                ) from exc
        return {
            "submitted": sent,
            "batch_limit": limit,
            "batch_writes": batches,
            "single_writes": singles,
        }

    def _reader_loop(self, iface: _winusb.WinUsbInterface, channel_hint: int) -> None:
        while not self._stop.is_set():
            try:
                raw = iface.read(512)
            except DeviceBusyError:
                break
            except (HscantError, OSError):
                if self._stop.is_set():
                    break
                time.sleep(0.02)
                continue
            if raw:
                self._parse_frame(raw, channel_hint)

    def _parse_frame(self, raw: bytes, channel_hint: int) -> None:
        if len(raw) < 12:
            return
        echo_id, can_id, dlc, frame_ch, flags, _ = struct.unpack_from("<IIBBBB", raw, 0)
        if dlc > 15:
            return
        fd = bool(flags & FLAG_FD)
        brs = bool(flags & FLAG_BRS)
        base = 12 + (64 if fd else 8)
        if len(raw) < base:
            return
        length = dlc_to_len(dlc)
        if not fd and length > 8:
            length = 8
        data = bytes(raw[12 : 12 + length])
        ts_size = 8 if self.mode == MODE_GS_USB_4IF else 4
        timestamp = None
        if len(raw) >= base + ts_size:
            if ts_size == 8:
                timestamp = struct.unpack_from("<Q", raw, base)[0]
            else:
                timestamp = struct.unpack_from("<I", raw, base)[0]
            if not timestamp:
                timestamp = None
        if self.mode == MODE_GS_USB_4IF:
            channel = channel_hint
        else:
            channel = frame_ch if 0 <= frame_ch < self.channel_count else channel_hint
        if not 0 <= channel < self.channel_count:
            return
        frame = Frame(
            can_id=can_id & 0x1FFFFFFF,
            data=data,
            ext=bool(can_id & CAN_EFF_FLAG),
            rtr=bool(can_id & CAN_RTR_FLAG),
            fd=fd,
            brs=brs,
            dlc=dlc,
            channel=channel,
            echo_id=echo_id,
            timestamp_us=timestamp,
        )
        self._channels[channel]._push(frame)


def list_devices() -> List[DeviceInfo]:
    return [DeviceInfo(**raw) for raw in _winusb.enumerate_devices()]


def open_device(
    serial: Optional[str] = None,
    path: Optional[str] = None,
    auto_open: bool = True,
) -> Device:
    infos = list_devices()
    selected: Optional[DeviceInfo] = None
    if path:
        for info in infos:
            if path in info.paths or info.path == path:
                selected = info
                break
        if selected is None:
            raise HscantError(f"no HScanT device at path {path!r}")
    elif serial:
        text = serial.strip().lower()
        matches = [
            info
            for info in infos
            if info.serial.lower() == text or info.id.lower() == text
        ]
        if not matches:
            matches = [info for info in infos if info.serial.lower().startswith(text)]
        if len(matches) > 1:
            raise HscantError("serial prefix matches multiple devices; use the full serial")
        if not matches:
            raise HscantError(f"no HScanT device with serial {serial!r}")
        selected = matches[0]
    else:
        if not infos:
            raise HscantError("no HScanT device found")
        if len(infos) > 1:
            raise HscantError("multiple HScanT devices found; pass serial or path")
        selected = infos[0]
    device = Device(selected)
    if auto_open:
        device.open()
    return device
