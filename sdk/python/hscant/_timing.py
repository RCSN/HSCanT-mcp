"""gs_usb bit-timing helpers."""

from __future__ import annotations

from typing import Dict, Optional

from ._errors import HscantError


class BitTimingConst:
    __slots__ = (
        "feature",
        "fclk_can",
        "tseg1_min",
        "tseg1_max",
        "tseg2_min",
        "tseg2_max",
        "sjw_max",
        "brp_min",
        "brp_max",
        "brp_inc",
    )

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
    if bitrate <= 0:
        raise HscantError("bitrate must be positive")
    target = default_sample_point(bitrate, data_phase) if sample_point is None else float(sample_point)
    if not (0.1 <= target <= 0.95):
        raise HscantError("sample_point must be between 0.1 and 0.95")

    best = None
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
            rank = (round(sp_err, 6), round(rate_err, 6), -total)
            if best is None or rank < best[0]:
                best = (rank, seg1, seg2, brp, actual, sp)

    if best is None:
        raise HscantError(f"cannot calculate timing for bitrate={bitrate}")

    _, seg1, seg2, brp, actual, actual_sp = best
    sjw = max(1, min(seg2, btc.sjw_max, 4))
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
