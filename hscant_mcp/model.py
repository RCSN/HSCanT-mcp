"""Common data models and CAN bit-timing helpers for hscant-mcp."""

from __future__ import annotations

from dataclasses import dataclass, field
import time
from typing import Dict, Optional, Tuple


MODE_GS_USB_4IF = "gs_usb_4if"
MODE_GS_USB_1IF = "gs_usb_1if"
MODE_SLCAN = "slcan"

MODE_LABELS = {
    MODE_GS_USB_4IF: "gs_usb 4 路 WinUSB（自检黄灯）",
    MODE_GS_USB_1IF: "gs_usb Linux 单接口（自检绿灯）",
    MODE_SLCAN: "SLCAN 4 路串口（自检蓝灯）",
}


class HscantError(RuntimeError):
    """Base error for MCP tool failures."""


class UnsupportedError(HscantError):
    """Requested operation is not supported by the selected backend/mode."""


class DeviceBusyError(HscantError):
    """The device or interface is already opened by another process."""


# Feature flags reported by gs_usb firmware.
GS_CAN_FEATURE_LISTEN_ONLY = 1 << 0
GS_CAN_FEATURE_LOOP_BACK = 1 << 1
GS_CAN_FEATURE_ONE_SHOT = 1 << 3
GS_CAN_FEATURE_HW_TIMESTAMP = 1 << 4
GS_CAN_FEATURE_IDENTIFY = 1 << 5
GS_CAN_FEATURE_USER_ID = 1 << 6
GS_CAN_FEATURE_PAD_PKTS = 1 << 7
GS_CAN_FEATURE_FD = 1 << 8
GS_CAN_FEATURE_BT_CONST_EXT = 1 << 10
GS_CAN_FEATURE_TERMINATION = 1 << 11

# gs_usb CAN frame header flags.
GS_CAN_FLAG_FD = 0x02
GS_CAN_FLAG_BRS = 0x04

# gs_usb host frame can_id flags.
CAN_EFF_FLAG = 0x80000000
CAN_RTR_FLAG = 0x40000000

# gs_usb device mode flags.
GS_CAN_MODE_LISTEN_ONLY = 0x01
GS_CAN_MODE_LOOP_BACK = 0x02
GS_CAN_MODE_HW_TIMESTAMP = 0x10
GS_CAN_MODE_PAD_PKTS = 0x80
GS_CAN_MODE_FD = 0x100


class BitTimingConst:
    def __init__(
        self,
        feature: int,
        fclk_can: int,
        tseg1_min: int,
        tseg1_max: int,
        tseg2_min: int,
        tseg2_max: int,
        sjw_max: int,
        brp_min: int,
        brp_max: int,
        brp_inc: int = 1,
    ) -> None:
        self.feature = feature
        self.fclk_can = fclk_can
        self.tseg1_min = tseg1_min
        self.tseg1_max = tseg1_max
        self.tseg2_min = tseg2_min
        self.tseg2_max = tseg2_max
        self.sjw_max = sjw_max
        self.brp_min = brp_min
        self.brp_max = brp_max
        self.brp_inc = brp_inc or 1

    def to_dict(self) -> Dict[str, int]:
        return {
            "feature": self.feature,
            "clock_hz": self.fclk_can,
            "tseg1_min": self.tseg1_min,
            "tseg1_max": self.tseg1_max,
            "tseg2_min": self.tseg2_min,
            "tseg2_max": self.tseg2_max,
            "sjw_max": self.sjw_max,
            "brp_min": self.brp_min,
            "brp_max": self.brp_max,
            "brp_inc": self.brp_inc,
        }


DEFAULT_NOMINAL_BTC = BitTimingConst(0, 80_000_000, 2, 256, 2, 128, 128, 1, 512, 1)
DEFAULT_DATA_BTC = BitTimingConst(0, 80_000_000, 1, 32, 2, 16, 16, 1, 32, 1)


def default_sample_point(bitrate: int, data_phase: bool = False) -> float:
    if data_phase:
        return 0.75 if bitrate >= 1_000_000 else 0.8
    if bitrate >= 800_000:
        return 0.75
    if bitrate > 500_000:
        return 0.8
    return 0.875


def calc_bittiming(
    btc: BitTimingConst,
    bitrate: int,
    sample_point: Optional[float] = None,
    data_phase: bool = False,
) -> Dict[str, int]:
    """Calculate gs_usb bittiming values for the requested bitrate/sample point."""
    if bitrate <= 0:
        raise HscantError("bitrate must be positive")
    target = default_sample_point(bitrate, data_phase) if sample_point is None else float(sample_point)
    if not (0.1 <= target <= 0.95):
        raise HscantError("sample_point must be between 0.1 and 0.95")

    best_candidate = None
    for brp in range(btc.brp_min, btc.brp_max + 1, btc.brp_inc):
        total = round(btc.fclk_can / (brp * bitrate))
        if total < 1 + btc.tseg1_min + btc.tseg2_min:
            continue
        if total > 1 + btc.tseg1_max + btc.tseg2_max:
            continue
        actual = btc.fclk_can / (brp * total)
        rate_err = abs(actual - bitrate) / bitrate
        if rate_err > 0.02:
            continue
        for seg2 in range(btc.tseg2_min, btc.tseg2_max + 1):
            seg1 = total - 1 - seg2
            if seg1 < btc.tseg1_min or seg1 > btc.tseg1_max:
                continue
            sp = (1 + seg1) / total
            sp_err = abs(sp - target)
            # Prefer exact sample point match, then exact bitrate, then more quanta.
            rank = (round(sp_err, 6), round(rate_err, 6), -total)
            if best_candidate is None or rank < best_candidate[0]:
                best_candidate = (rank, seg1, seg2, brp, actual, sp)

    if best_candidate is None:
        raise HscantError(
            f"cannot calculate timing for bitrate={bitrate} with constraints {btc.to_dict()}"
        )

    _, seg1, seg2, brp, actual, actual_sp = best_candidate
    sjw = max(1, min(seg2, btc.sjw_max, 4))
    # gs_usb bittiming: bit time = 1 + (prop_seg + phase_seg1) + phase_seg2.
    return {
        "prop_seg": 1,
        "phase_seg1": seg1 - 1,
        "phase_seg2": seg2,
        "sjw": sjw,
        "brp": brp,
        "actual_bitrate": int(round(actual)),
        "actual_sample_point": round(actual_sp, 4),
        "tseg1": seg1,
        "tseg2": seg2,
    }


DLC_TO_LEN = (0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64)
LEN_TO_DLC = {length: dlc for dlc, length in enumerate(DLC_TO_LEN)}


def dlc_to_len(dlc: int) -> int:
    if 0 <= dlc < len(DLC_TO_LEN):
        return DLC_TO_LEN[dlc]
    return 0


def len_to_dlc(length: int, fd: bool) -> int:
    limit = 64 if fd else 8
    if length < 0 or length > limit:
        raise HscantError(f"invalid payload length {length} for {'CAN FD' if fd else 'classic CAN'}")
    if length <= 8:
        return length
    if not fd or length not in LEN_TO_DLC:
        raise HscantError(
            f"invalid CAN FD payload length {length}; allowed: 0-8,12,16,20,24,32,48,64"
        )
    return LEN_TO_DLC[length]


@dataclass
class Frame:
    channel: int
    can_id: int
    ext: bool
    rtr: bool
    fd: bool
    brs: bool
    dlc: int
    data: bytes
    direction: str = "rx"
    host_time: float = field(default_factory=time.monotonic)
    hw_timestamp_us: Optional[int] = None

    def to_dict(self, base_time: float) -> Dict:
        result = {
            "channel": self.channel,
            "id": f"0x{self.can_id:X}",
            "id_int": self.can_id,
            "ext": self.ext,
            "rtr": self.rtr,
            "fd": self.fd,
            "brs": self.brs,
            "dlc": self.dlc,
            "len": len(self.data),
            "data": self.data.hex().upper(),
            "timestamp_ms": round((self.host_time - base_time) * 1000.0, 3),
        }
        if self.hw_timestamp_us is not None:
            result["hw_timestamp_us"] = self.hw_timestamp_us
        return result


def parse_id(value) -> Tuple[int, bool]:
    """Parse a CAN ID from int or string; returns (id, ext)."""
    if isinstance(value, str):
        text = value.strip().lower()
        num = int(text, 16) if text.startswith("0x") else int(text, 0)
    elif isinstance(value, int):
        num = value
    else:
        raise HscantError("id must be integer or string")
    if num < 0:
        raise HscantError("id must be non-negative")
    ext = num > 0x7FF
    if ext and num > 0x1FFFFFFF:
        raise HscantError("extended ID exceeds 29 bits")
    if not ext and num > 0x7FF:
        raise HscantError("standard ID exceeds 11 bits")
    return num, ext


def parse_data(value) -> bytes:
    if value is None:
        return b""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, list):
        try:
            return bytes(int(x) & 0xFF for x in value)
        except Exception as exc:
            raise HscantError(f"invalid data list: {exc}") from exc
    if isinstance(value, str):
        text = "".join(value.split())
        if text.startswith("0x"):
            text = text[2:]
        text = text.replace(",", "").replace(":", "")
        if len(text) % 2 != 0:
            text = "0" + text
        try:
            return bytes.fromhex(text)
        except ValueError as exc:
            raise HscantError(f"invalid hex data: {value!r}") from exc
    raise HscantError("data must be hex string or list of bytes")
