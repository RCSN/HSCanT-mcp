"""Base classes for HSCanT MCP device backends."""

from __future__ import annotations

from collections import deque
import threading
import time
from typing import Deque, Dict, List, Optional, Tuple

from ..model import Frame, HscantError, UnsupportedError


class ChannelState:
    def __init__(self, capacity: int = 4096) -> None:
        self.lock = threading.Lock()
        self.open = False
        self.config: Dict = {}
        self.frames: Deque[Tuple[int, Frame]] = deque(maxlen=capacity)
        self.counters = {
            "tx": 0,
            "rx": 0,
            "echo": 0,
            "tx_errors": 0,
            "rx_errors": 0,
            "buffer_dropped": 0,
        }
        self.capture_rx_cursor = 0
        self.capture_echo_cursor = 0

    def clear_frames(self) -> None:
        self.frames.clear()
        self.capture_rx_cursor = self.counters["rx"]
        self.capture_echo_cursor = self.counters["echo"]


class BaseBackend:
    backend_name = "base"
    mode = ""

    def __init__(self, descriptor: Dict) -> None:
        self.descriptor = descriptor
        self.device_id = descriptor["id"]
        self.channel_count = int(descriptor.get("channels", 4))
        self._states: List[ChannelState] = [ChannelState() for _ in range(self.channel_count)]
        self._closed = False

    def _check_channel(self, channel: int) -> ChannelState:
        if not isinstance(channel, int) or channel < 0 or channel >= self.channel_count:
            raise HscantError(
                f"invalid channel {channel}; this device has channels 0..{self.channel_count - 1}"
            )
        return self._states[channel]

    def _require_open(self, channel: int) -> ChannelState:
        state = self._check_channel(channel)
        if not state.open:
            raise HscantError(f"channel {channel} is not open; call open_channel first")
        return state

    def _push_frame(self, frame: Frame) -> None:
        if frame.channel < 0 or frame.channel >= self.channel_count:
            return
        state = self._states[frame.channel]
        with state.lock:
            if frame.direction == "echo":
                state.counters["echo"] += 1
                return
            state.counters["rx"] += 1
            if len(state.frames) == state.frames.maxlen:
                state.counters["buffer_dropped"] += 1
            state.frames.append((state.counters["rx"], frame))

    def _inc(self, channel: int, field: str, amount: int = 1) -> None:
        if 0 <= channel < self.channel_count:
            with self._states[channel].lock:
                self._states[channel].counters[field] += amount

    def open_channel(self, channel: int, config: Dict) -> Dict:
        raise NotImplementedError

    def close_channel(self, channel: int) -> Dict:
        state = self._check_channel(channel)
        with state.lock:
            was_open = state.open
            state.open = False
            state.config = {}
        return {"channel": channel, "closed": bool(was_open)}

    def send_frame(self, channel: int, frame: Frame) -> Dict:
        raise NotImplementedError

    def max_batch_frames(self) -> int:
        """Maximum number of CAN FD BRS frames per backend write."""
        return 1

    def _send_batch(self, frames: List[Frame]) -> None:
        raise UnsupportedError("USB batch transmission unavailable")

    def send_frames(self, frames: List[Frame], batch_size: int) -> Dict:
        # Validate the entire request before the first write.
        for frame in frames:
            config = self._require_open(frame.channel).config
            if config.get("mode") == "listen_only":
                raise HscantError(f"channel {frame.channel} is listen-only")
            if frame.fd and not config.get("fd"):
                raise HscantError(f"channel {frame.channel} is not configured for CAN FD")

        limit = min(batch_size, self.max_batch_frames()) if batch_size > 1 else 1
        sent = batches = singles = 0
        while sent < len(frames):
            end = sent
            for frame in frames[sent:sent + limit]:
                if not (frame.fd and frame.brs) or frame.rtr:
                    break
                end += 1
            try:
                if end - sent >= 2:
                    self._send_batch(frames[sent:end])
                    batches += 1
                    sent = end
                else:
                    frame = frames[sent]
                    self.send_frame(frame.channel, frame)
                    singles += 1
                    sent += 1
            except (HscantError, OSError) as exc:
                # A failed write may still reach the bus. Never replay it.
                raise HscantError(
                    f"{sent}/{len(frames)} submitted before failure; "
                    f"delivery of the failed write is unknown, no retry: {exc}"
                ) from exc
        return {
            "submitted": sent, "batch_limit": limit,
            "batch_writes": batches, "single_writes": singles,
        }

    def set_termination(self, channel: int, enabled: bool) -> Dict:
        raise UnsupportedError(f"{self.backend_name} backend does not support termination control")

    def capture_frames(
        self,
        channel: int,
        duration_ms: float,
        max_frames: int = 100,
        id_filter: Optional[List[int]] = None,
    ) -> Dict:
        state = self._require_open(channel)
        if duration_ms <= 0 or duration_ms > 60_000:
            raise HscantError("duration_ms must be within 1..60000")
        if max_frames <= 0 or max_frames > 2000:
            raise HscantError("max_frames must be within 1..2000")

        t0 = time.monotonic()
        time.sleep(duration_ms / 1000.0)
        t1 = time.monotonic()
        with state.lock:
            start_rx = state.capture_rx_cursor
            start_echo = state.capture_echo_cursor
            rx_now = state.counters["rx"]
            echo_now = state.counters["echo"]
            buffered = [frame for seq, frame in state.frames if seq > start_rx]
            state.capture_rx_cursor = rx_now
            state.capture_echo_cursor = echo_now

        received = max(0, rx_now - start_rx)
        echo_delta = max(0, echo_now - start_echo)
        if id_filter:
            wanted = set(id_filter)
            matched = [f for f in buffered if f.can_id in wanted]
        else:
            matched = buffered
        returned = matched[:max_frames]
        missing = max(0, received - len(buffered))
        return {
            "channel": channel,
            "duration_ms": round((t1 - t0) * 1000.0, 1),
            "received": received,
            "echo": echo_delta,
            "bounded": len(buffered),
            "matched": len(matched),
            "returned": len(returned),
            "truncated": len(matched) > len(returned),
            "lost": missing,
            "frames": returned,
            "base_time": t0,
        }

    def status(self) -> Dict:
        channels = []
        for idx, state in enumerate(self._states):
            with state.lock:
                channels.append(
                    {
                        "channel": idx,
                        "open": state.open,
                        "config": dict(state.config),
                        "counters": dict(state.counters),
                        "buffered": len(state.frames),
                    }
                )
        return {
            "id": self.device_id,
            "backend": self.backend_name,
            "mode": self.mode,
            "channels": channels,
        }

    def close(self) -> None:
        self._closed = True
