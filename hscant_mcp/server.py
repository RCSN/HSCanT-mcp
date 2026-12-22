"""Minimal MCP stdio JSON-RPC 2.0 server for HScanT."""

from __future__ import annotations

import argparse
import json
import sys
import traceback
from typing import Any, Dict, List, Optional

from . import __version__
from .backends import create_backend, discover_devices
from .model import (
    MODE_LABELS,
    DeviceBusyError,
    Frame,
    HscantError,
    UnsupportedError,
    dlc_to_len,
    len_to_dlc,
    parse_data,
    parse_id,
)


ID_SCHEMA = {
    "anyOf": [{"type": "string"}, {"type": "integer"}],
    "description": "CAN ID，例如 \"0x123\" 或 \"0x1234567\"（也接受十进制整数）",
}
DATA_SCHEMA = {
    "anyOf": [
        {"type": "string"},
        {"type": "array", "items": {"type": "integer", "minimum": 0, "maximum": 255}},
    ],
    "description": "CAN 数据，16 进制字符串（如 \"010203\"）或字节数组",
}


MAX_FRAMES = 64
FRAME_FIELDS = {
    "channel": {"type": "integer", "minimum": 0, "maximum": 3, "default": 0},
    "id": ID_SCHEMA,
    "data": DATA_SCHEMA,
    "ext": {"type": "boolean", "description": "扩展帧（29 位 ID），默认按 ID 大小自动判断"},
    "rtr": {"type": "boolean", "description": "远程帧 RTR，默认 false"},
    "fd": {"type": "boolean", "description": "CAN FD 帧，默认 false"},
    "brs": {"type": "boolean", "description": "CAN FD 比特率切换 BRS，默认 false"},
    "dlc": {
        "type": "integer",
        "minimum": 0,
        "maximum": 15,
        "description": "可选 DLC（0~8 或 FD 9~15）；不填按 data 长度推导",
    },
}


TOOLS: List[Dict[str, Any]] = [
    {
        "name": "list_devices",
        "description": (
            "枚举当前电脑上连接的 HScanT 设备，自动识别其当前 USB 协议模式"
            "（gs_usb 4 路 WinUSB、gs_usb Linux 单接口 SocketCAN、SLCAN 串口）以及可用后端。"
            "当有多台设备或需要确认设备 ID/模式时先调用此工具。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "open_channel",
        "description": (
            "按设备当前 USB 模式自动选择后端并打开一个 CAN 通道。"
            "Windows 的 gs_usb 4 路 WinUSB 与 Linux 的 gs_usb 单接口 SocketCAN 使用 gs_usb 后端，"
            "SLCAN 使用串口后端。打开成功后会返回实际波特率和采样点。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "device": {
                    "type": "string",
                    "description": "设备 ID（list_devices 返回值）；不填时要求只有一台设备或被 MCP 打开的设备唯一",
                },
                "channel": {"type": "integer", "minimum": 0, "maximum": 3, "default": 0},
                "bitrate": {
                    "type": "integer",
                    "description": "仲裁段波特率 bit/s，默认 500000；SLCAN 仅支持 10k/20k/50k/100k/125k/250k/500k/800k/1000k",
                    "default": 500000,
                },
                "data_bitrate": {
                    "type": "integer",
                    "description": "CAN FD 数据段波特率 bit/s；提供该字段时默认启用 fd",
                },
                "sample_point": {
                    "type": "number",
                    "minimum": 0.1,
                    "maximum": 0.95,
                    "description": "仲裁段采样点（0.1~0.95），不填按波特率默认",
                },
                "data_sample_point": {
                    "type": "number",
                    "minimum": 0.1,
                    "maximum": 0.95,
                    "description": "CAN FD 数据段采样点",
                },
                "fd": {"type": "boolean", "description": "是否启用 CAN FD，默认 false"},
                "mode": {
                    "type": "string",
                    "enum": ["normal", "listen_only"],
                    "description": "工作模式：normal 正常收发；listen_only 只听不发；SLCAN 不支持 listen_only",
                    "default": "normal",
                },
                "termination": {
                    "type": "boolean",
                    "description": "可选：打开后设置 120Ω 终端电阻开关（SLCAN 使用厂商扩展命令）",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "close_channel",
        "description": "关闭一个已打开的 CAN 通道，释放该通道的 SocketCAN/串口资源并停止接收。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "device": {"type": "string", "description": "设备 ID，可选"},
                "channel": {"type": "integer", "minimum": 0, "maximum": 3, "default": 0},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_capabilities",
        "description": "查询当前设备和后端的多帧发送与 USB 合包能力，无需打开 CAN 通道。",
        "inputSchema": {
            "type": "object",
            "properties": {"device": {"type": "string", "description": "设备 ID，可选"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "send_frames",
        "description": (
            "按顺序提交同一设备上已打开通道的多条报文，需要 --allow-tx。"
            "支持时合并相邻 CAN FD BRS 帧，否则逐帧发送。提交成功不代表对端已接收。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "device": {"type": "string", "description": "设备 ID，可选"},
                "batch_size": {
                    "type": "integer", "minimum": 1, "maximum": 4, "default": 2,
                    "description": "每次 USB 写入的帧数上限，1 禁用合包",
                },
                "frames": {
                    "type": "array", "minItems": 1, "maxItems": MAX_FRAMES,
                    "items": {
                        "type": "object", "properties": FRAME_FIELDS,
                        "required": ["id"], "additionalProperties": False,
                    },
                },
            },
            "required": ["frames"],
            "additionalProperties": False,
        },
    },
    {
        "name": "send_frame",
        "description": (
            "通过已打开的通道发送一帧 CAN/CAN FD 数据。"
            "注意：此工具需要以 --allow-tx 启动 hscant-mcp，否则会拒绝发送。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "device": {"type": "string", "description": "设备 ID，可选"},
                **FRAME_FIELDS,
            },
            "required": ["id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "capture_frames",
        "description": (
            "在已打开的通道上等待 duration_ms 后，返回自上次 capture_frames 以来接收到的帧"
            "（包含两次工具调用之间后台已经缓冲的帧，因此可以先 send_frame/send_frames 再 capture_frames）。"
            "返回样本帧及统计（received/bounded/echo/lost/truncated），采集进度按通道自动推进。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "device": {"type": "string", "description": "设备 ID，可选"},
                "channel": {"type": "integer", "minimum": 0, "maximum": 3, "default": 0},
                "duration_ms": {
                    "type": "number",
                    "minimum": 1,
                    "maximum": 60000,
                    "description": "采集持续时间毫秒，默认 1000",
                    "default": 1000,
                },
                "max_frames": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 2000,
                    "description": "最多返回帧数，默认 100",
                    "default": 100,
                },
                "id_filter": {
                    "type": "array",
                    "items": {"anyOf": [{"type": "string"}, {"type": "integer"}]},
                    "description": "可选：只返回指定 CAN ID 的帧（精确匹配）",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_status",
        "description": "查询设备/MCP 后端状态：已打开通道、配置、收发计数、echo 计数和缓冲丢弃数。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "device": {"type": "string", "description": "设备 ID，可选"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "set_termination",
        "description": "设置指定通道的 120Ω 终端电阻开关（gs_usb 使用厂商控制请求；SLCAN 使用扩展命令）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "device": {"type": "string", "description": "设备 ID，可选"},
                "channel": {"type": "integer", "minimum": 0, "maximum": 3, "default": 0},
                "enabled": {"type": "boolean", "description": "true 接入 120Ω，false 断开"},
            },
            "required": ["enabled"],
            "additionalProperties": False,
        },
    },
    {
        "name": "reset_device",
        "description": "关闭 MCP 持有的设备后端与所有通道句柄（可用于释放 WinUSB/串口占用）。不发送固件复位命令。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "device": {"type": "string", "description": "设备 ID，可选"},
            },
            "additionalProperties": False,
        },
    },
]


def _arg_bool(args: Dict, key: str, default=None):
    value = args.get(key, default)
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _arg_int(args: Dict, key: str, default=None):
    value = args.get(key, default)
    if value is None:
        return default
    if isinstance(value, bool):
        raise HscantError(f"{key} must be an integer")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise HscantError(f"{key} must be an integer: {value!r}") from exc


def _arg_float(args: Dict, key: str, default=None):
    value = args.get(key, default)
    if value is None:
        return default
    if isinstance(value, bool):
        raise HscantError(f"{key} must be a number")
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise HscantError(f"{key} must be a number: {value!r}") from exc


def _parse_tx_frame(args: Dict) -> Frame:
    channel = _arg_int(args, "channel", 0)
    if isinstance(args.get("id"), bool):
        raise HscantError("id must be a CAN ID")
    if "id" not in args:
        raise HscantError("missing required argument: id")
    can_id, ext = parse_id(args["id"])
    if args.get("ext") is not None:
        ext_flag = _arg_bool(args, "ext", False)
        if not ext_flag and can_id > 0x7FF:
            raise HscantError("ext is false but ID exceeds 11 bits")
        ext = ext_flag
    rtr = _arg_bool(args, "rtr", False)
    fd = _arg_bool(args, "fd", False)
    brs = _arg_bool(args, "brs", False)
    if rtr and fd:
        raise HscantError("CAN FD does not support RTR")
    if brs and not fd:
        raise HscantError("brs requires fd=true")
    data = parse_data(args.get("data"))
    if rtr:
        data = b""
    dlc_arg = _arg_int(args, "dlc", None)
    if dlc_arg is None:
        dlc = len_to_dlc(len(data), fd)
        expected_len = dlc_to_len(dlc)
        if not rtr:
            data = data.ljust(expected_len, b"\x00")
    else:
        if not 0 <= dlc_arg <= (15 if fd else 8):
            raise HscantError("invalid DLC for selected frame type")
        dlc = dlc_arg
        expected_len = dlc_to_len(dlc)
        if not rtr:
            if len(data) > expected_len:
                raise HscantError(
                    f"data length {len(data)} exceeds DLC {dlc} payload length {expected_len}"
                )
            data = data.ljust(expected_len, b"\x00")
    if not rtr and len(data) > (64 if fd else 8):
        raise HscantError("payload too long for selected frame type")
    return Frame(
        channel=channel,
        can_id=can_id,
        ext=ext,
        rtr=rtr,
        fd=fd,
        brs=brs,
        dlc=dlc,
        data=data,
        direction="tx",
    )


class DeviceManager:
    def __init__(self, allow_tx: bool = False) -> None:
        self.allow_tx = allow_tx
        self._descriptors: Dict[str, Dict] = {}
        self._backends: Dict[str, Any] = {}
        self._warnings: List[str] = []

    def _refresh(self) -> None:
        devices, warnings = discover_devices()
        existing_by_loc = {
            old.get("location"): ident
            for ident, old in self._descriptors.items()
            if old.get("location")
        }
        for dev in devices:
            location = dev.get("location")
            old_id = existing_by_loc.get(location)
            if old_id:
                old = self._descriptors.get(old_id, {})
                dev["id"] = old_id
                for key in ("serial", "product", "firmware", "hardware_version"):
                    if not dev.get(key):
                        dev[key] = old.get(key)
        new_descs = {dev["id"]: dev for dev in devices}
        for ident, old in self._descriptors.items():
            if ident not in new_descs and ident in self._backends:
                kept = dict(old)
                if not kept.get("hint"):
                    kept["hint"] = "device was not found in the latest USB/serial scan"
                new_descs[ident] = kept
        self._descriptors = new_descs
        self._warnings = warnings

    def _public_device(self, desc: Dict) -> Dict:
        backend = self._backends.get(desc["id"])
        opened_channels: List[int] = []
        if backend is not None:
            for idx, state in enumerate(backend._states):
                with state.lock:
                    if state.open:
                        opened_channels.append(idx)
        result = {
            "id": desc.get("id"),
            "serial": desc.get("serial") or "",
            "product": desc.get("product") or "HScanT",
            "manufacturer": desc.get("manufacturer") or "",
            "firmware": desc.get("firmware"),
            "hardware_version": desc.get("hardware_version"),
            "mode": desc.get("mode"),
            "mode_label": MODE_LABELS.get(desc.get("mode", ""), desc.get("mode", "unknown")),
            "backend": desc.get("backend"),
            "channels": desc.get("channels", 4),
            "interfaces": desc.get("interfaces"),
            "serial_ports": desc.get("serial_ports"),
            "interfaces_available": desc.get("interfaces_available"),
            "location": desc.get("location"),
            "supported": bool(desc.get("supported", True)),
            "requires_root": desc.get("backend") == "socketcan",
            "hint": desc.get("hint"),
            "error": desc.get("error"),
            "opened": backend is not None,
            "open_channels": opened_channels,
        }
        return result

    def list_devices(self) -> Dict:
        self._refresh()
        devices = [self._public_device(desc) for desc in self._descriptors.values()]
        return {"tx_enabled": self.allow_tx, "devices": devices, "warnings": self._warnings}

    def select(self, device_ref: Optional[str]) -> Dict:
        if not self._descriptors:
            self._refresh()
        if device_ref:
            text = str(device_ref).strip()
            if text in self._descriptors:
                return self._descriptors[text]
            low = text.lower()
            matches = [
                desc
                for ident, desc in self._descriptors.items()
                if ident.lower().startswith(low)
                or (desc.get("serial") and desc["serial"].lower() == low)
            ]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                ids = ", ".join(m["id"] for m in matches)
                raise HscantError(f"device {text!r} matches multiple devices: {ids}; specify a full ID")
            self._refresh()
            if text in self._descriptors:
                return self._descriptors[text]
            matches = [
                desc
                for ident, desc in self._descriptors.items()
                if ident.lower().startswith(low)
            ]
            if len(matches) == 1:
                return matches[0]
            known = ", ".join(self._descriptors.keys()) or "none"
            raise HscantError(
                f"device {text!r} not found; known devices: {known}. "
                "Use list_devices to check connection and current USB mode."
            )

        descs = list(self._descriptors.values())
        if len(descs) == 1:
            return descs[0]
        if not descs:
            raise HscantError(
                "no HScanT device found. Check USB connection; on Linux check gs_usb/SocketCAN, "
                "or use SLCAN mode without special drivers."
            )
        opened = [desc for desc in descs if desc["id"] in self._backends]
        if len(opened) == 1:
            return opened[0]
        ids = ", ".join(desc["id"] for desc in descs)
        raise HscantError(
            f"multiple HScanT devices detected ({ids}); pass the device parameter to choose one"
        )

    def get_backend(self, desc: Dict, create: bool = False):
        ident = desc["id"]
        backend = self._backends.get(ident)
        if backend is None and create:
            if not desc.get("supported", True):
                raise UnsupportedError(
                    desc.get("hint") or "device mode is not supported on this platform"
                )
            backend = create_backend(desc)
            backend.open()
            self._backends[ident] = backend
        return backend

    def close_all(self) -> None:
        for backend in list(self._backends.values()):
            try:
                backend.close()
            except Exception:
                pass
        self._backends.clear()


class McpServer:
    def __init__(self, manager: DeviceManager) -> None:
        self.manager = manager

    def _dispatch(self, name: str, args: Dict) -> Dict:
        if name == "list_devices":
            return self.manager.list_devices()

        if name == "open_channel":
            desc = self.manager.select(args.get("device"))
            backend = self.manager.get_backend(desc, create=True)
            channel = _arg_int(args, "channel", 0)
            bitrate = _arg_int(args, "bitrate", 500000)
            data_bitrate = _arg_int(args, "data_bitrate", None)
            if "fd" in args and args["fd"] is not None:
                fd = _arg_bool(args, "fd", False)
                if data_bitrate is not None and not fd:
                    raise HscantError("data_bitrate was provided but fd is false")
            else:
                fd = data_bitrate is not None
            config = {
                "bitrate": bitrate,
                "data_bitrate": data_bitrate,
                "sample_point": _arg_float(args, "sample_point", None),
                "data_sample_point": _arg_float(args, "data_sample_point", None),
                "fd": fd,
                "mode": args.get("mode", "normal"),
                "termination": _arg_bool(args, "termination", None),
            }
            result = backend.open_channel(channel, config)
            return {
                "device": desc["id"],
                "mode": desc.get("mode"),
                "mode_label": MODE_LABELS.get(desc.get("mode", ""), desc.get("mode")),
                "backend": desc.get("backend"),
                **result,
            }

        if name == "close_channel":
            desc = self.manager.select(args.get("device"))
            channel = _arg_int(args, "channel", 0)
            backend = self.manager.get_backend(desc, create=False)
            if backend is None:
                return {
                    "device": desc["id"],
                    "channel": channel,
                    "closed": False,
                    "note": "device was not opened by MCP",
                }
            result = backend.close_channel(channel)
            return {"device": desc["id"], "mode": desc.get("mode"), **result}

        if name == "get_capabilities":
            desc = self.manager.select(args.get("device"))
            backend = self.manager.get_backend(desc, create=False) or create_backend(desc)
            limit = backend.max_batch_frames()
            return {
                "device": desc["id"], "mode": desc.get("mode"), "backend": backend.backend_name,
                "firmware": desc.get("firmware"), "channels": backend.channel_count,
                "tx_enabled": self.manager.allow_tx, "max_frames_per_call": MAX_FRAMES,
                "usb_batch_supported": limit > 1, "max_batch_frames": limit,
            }

        if name in ("send_frame", "send_frames"):
            if not self.manager.allow_tx:
                raise HscantError(f"{name} is disabled by default; restart hscant-mcp with --allow-tx to enable TX")
            desc = self.manager.select(args.get("device"))
            backend = self.manager.get_backend(desc, create=False)
            if backend is None:
                raise HscantError("device is not open; call open_channel first")
            if name == "send_frame":
                frame = _parse_tx_frame(args)
                result = backend.send_frame(frame.channel, frame)
            else:
                items = args.get("frames")
                if not isinstance(items, list) or not 1 <= len(items) <= MAX_FRAMES:
                    raise HscantError(f"frames must contain 1..{MAX_FRAMES} items")
                size = args.get("batch_size", 2)
                if type(size) is not int or not 1 <= size <= 4:
                    raise HscantError("batch_size must be an integer within 1..4")
                if set(args) - {"device", "batch_size", "frames"}:
                    raise HscantError("only device, batch_size and frames are allowed at the top level")
                frames = []
                for index, item in enumerate(items):
                    try:
                        if not isinstance(item, dict) or set(item) - FRAME_FIELDS.keys():
                            raise HscantError("expected a frame object with no extra fields")
                        frames.append(_parse_tx_frame(item))
                    except (HscantError, TypeError, ValueError) as exc:
                        raise HscantError(f"frames[{index}]: {exc}") from exc
                result = backend.send_frames(frames, size)
            return {
                "device": desc["id"],
                "mode": desc.get("mode"),
                "backend": desc.get("backend"),
                **result,
            }

        if name == "capture_frames":
            desc = self.manager.select(args.get("device"))
            backend = self.manager.get_backend(desc, create=False)
            channel = _arg_int(args, "channel", 0)
            if backend is None:
                raise HscantError(f"channel {channel} is not open; call open_channel first")
            duration_ms = _arg_float(args, "duration_ms", 1000)
            max_frames = _arg_int(args, "max_frames", 100)
            id_filter_raw = args.get("id_filter")
            id_filter = None
            if id_filter_raw is not None:
                if not isinstance(id_filter_raw, list):
                    raise HscantError("id_filter must be an array of CAN IDs")
                id_filter = [parse_id(item)[0] for item in id_filter_raw]
            result = backend.capture_frames(channel, duration_ms, max_frames, id_filter)
            base_time = result.pop("base_time", 0.0)
            frames = [frame.to_dict(base_time) for frame in result.pop("frames")]
            return {
                "device": desc["id"],
                "mode": desc.get("mode"),
                "backend": desc.get("backend"),
                **result,
                "frames": frames,
            }

        if name == "get_status":
            desc = self.manager.select(args.get("device"))
            backend = self.manager.get_backend(desc, create=False)
            base = {
                "device": desc["id"],
                "serial": desc.get("serial") or "",
                "product": desc.get("product") or "HScanT",
                "firmware": desc.get("firmware"),
                "mode": desc.get("mode"),
                "mode_label": MODE_LABELS.get(desc.get("mode", ""), desc.get("mode")),
                "tx_enabled": self.manager.allow_tx,
            }
            if backend is None:
                channels = []
                for ch in range(int(desc.get("channels", 4))):
                    channels.append(
                        {
                            "channel": ch,
                            "open": False,
                            "config": {},
                            "counters": {
                                "tx": 0,
                                "rx": 0,
                                "echo": 0,
                                "tx_errors": 0,
                                "rx_errors": 0,
                                "buffer_dropped": 0,
                            },
                            "buffered": 0,
                        }
                    )
                base.update(
                    {
                        "backend": desc.get("backend"),
                        "opened": False,
                        "channels": channels,
                        "hint": desc.get("hint"),
                    }
                )
                return base
            status = backend.status()
            base.update(
                {
                    "backend": status.get("backend"),
                    "opened": True,
                    "channels": status.get("channels", []),
                }
            )
            return base

        if name == "set_termination":
            desc = self.manager.select(args.get("device"))
            backend = self.manager.get_backend(desc, create=True)
            channel = _arg_int(args, "channel", 0)
            if "enabled" not in args or args.get("enabled") is None:
                raise HscantError("missing required argument: enabled")
            enabled = _arg_bool(args, "enabled", False)
            result = backend.set_termination(channel, enabled)
            return {
                "device": desc["id"],
                "mode": desc.get("mode"),
                "backend": desc.get("backend"),
                **result,
            }

        if name == "reset_device":
            desc = self.manager.select(args.get("device"))
            ident = desc["id"]
            backend = self.manager._backends.pop(ident, None)
            if backend is None:
                return {
                    "device": ident,
                    "reset": True,
                    "released": False,
                    "note": "device was not opened by MCP",
                }
            open_channels = []
            for idx, state in enumerate(backend._states):
                with state.lock:
                    if state.open:
                        open_channels.append(idx)
            backend.close()
            return {
                "device": ident,
                "reset": True,
                "released": True,
                "open_channels_closed": open_channels,
            }

        raise HscantError(f"unknown tool: {name}")

    def call_tool(self, name: str, args: Optional[Dict]) -> Dict:
        try:
            payload = self._dispatch(name, args or {})
            text = json.dumps(payload, ensure_ascii=False, indent=2)
            return {"content": [{"type": "text", "text": text}]}
        except (HscantError, UnsupportedError, DeviceBusyError) as exc:
            text = json.dumps(
                {"ok": False, "error": str(exc), "error_type": type(exc).__name__},
                ensure_ascii=False,
            )
            return {"content": [{"type": "text", "text": text}], "isError": True}
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            text = json.dumps(
                {"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                ensure_ascii=False,
            )
            return {"content": [{"type": "text", "text": text}], "isError": True}

    def _send(self, out, payload: Dict) -> None:
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        out.write(data)
        out.flush()

    def _handle_message(self, message: Any):
        if not isinstance(message, dict):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
        has_id = "id" in message
        msg_id = message.get("id")
        method = message.get("method")
        params = message.get("params") or {}
        if not isinstance(method, str):
            if has_id:
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32600, "message": "Invalid Request"},
                }
            return None

        if method == "notifications/initialized" or method.startswith("notifications/"):
            if has_id and method == "notifications/initialized":
                return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
            return None

        def ok(result):
            return {"jsonrpc": "2.0", "id": msg_id, "result": result} if has_id else None

        def err(code: int, text: str, data=None):
            if not has_id:
                return None
            error = {"code": code, "message": text}
            if data is not None:
                error["data"] = data
            return {"jsonrpc": "2.0", "id": msg_id, "error": error}

        if method == "initialize":
            version = params.get("protocolVersion") if isinstance(params, dict) else None
            return ok(
                {
                    "protocolVersion": version or "2024-11-05",
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "hscant-mcp", "version": __version__},
                    "instructions": (
                        "HScanT MCP server: use list_devices to detect the current USB mode "
                        "(gs_usb 4-interface WinUSB, gs_usb Linux single-interface SocketCAN, or SLCAN) "
                        "and automatically select the matching backend. TX requires the server to be "
                        "started with --allow-tx."
                    ),
                }
            )

        if method == "ping":
            return ok({})

        if method == "tools/list":
            return ok({"tools": TOOLS})

        if method == "tools/call":
            if not isinstance(params, dict):
                return err(-32602, "Invalid params")
            name = params.get("name")
            arguments = params.get("arguments") or {}
            if not isinstance(name, str) or not isinstance(arguments, dict):
                return err(-32602, "Invalid params: name/arguments required")
            if not any(tool["name"] == name for tool in TOOLS):
                return err(-32602, f"Unknown tool: {name}")
            return ok(self.call_tool(name, arguments))

        return err(-32601, f"Method not found: {method}")

    def run(self) -> int:
        stdin = sys.stdin.buffer
        stdout = sys.stdout.buffer
        try:
            while True:
                line = stdin.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    message = json.loads(text)
                except json.JSONDecodeError as exc:
                    self._send(
                        stdout,
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {"code": -32700, "message": f"Parse error: {exc}"},
                        },
                    )
                    continue
                response = self._handle_message(message)
                if response is not None:
                    self._send(stdout, response)
        except BrokenPipeError:
            pass
        except KeyboardInterrupt:
            pass
        finally:
            self.manager.close_all()
        return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="hscant-mcp", description="HScanT MCP stdio server")
    parser.add_argument(
        "--allow-tx",
        action="store_true",
        help="enable send_frame and send_frames (disabled by default for safety)",
    )
    parser.add_argument(
        "--list-devices",
        action="store_true",
        help="scan and print HScanT devices as JSON, then exit",
    )
    parser.add_argument("--version", action="version", version=f"hscant-mcp {__version__}")
    args = parser.parse_args(argv)
    manager = DeviceManager(allow_tx=args.allow_tx)
    if args.list_devices:
        payload = manager.list_devices()
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    server = McpServer(manager)
    return server.run()
