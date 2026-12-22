"""Send one frame and print received frames.

Usage:
    python send_receive.py [serial] [channel] [bitrate] [data_bitrate]

Examples:
    python send_receive.py
    python send_receive.py 0123456789ABCDEF 0 500000
    python send_receive.py 0123456789ABCDEF 1 1000000 8000000
"""

import sys
import time

from hscant import Frame, open_device


def main() -> int:
    serial = sys.argv[1] if len(sys.argv) > 1 else None
    channel = int(sys.argv[2]) if len(sys.argv) > 2 else 0
    bitrate = int(sys.argv[3]) if len(sys.argv) > 3 else 500000
    data_bitrate = int(sys.argv[4]) if len(sys.argv) > 4 else None
    fd = data_bitrate is not None

    with open_device(serial) as device:
        print(f"device: {device.info.serial} mode={device.info.mode}")
        ch = device.open_channel(
            channel,
            bitrate=bitrate,
            data_bitrate=data_bitrate,
            fd=fd,
        )
        print(f"channel {channel}: {ch.config}")
        print(f"termination: {ch.get_termination()}")

        frame = Frame(can_id=0x123, data=b"\x11\x22\x33\x44", fd=fd, brs=fd)
        echo_id = ch.send(frame)
        print(f"sent id=0x{frame.can_id:X} dlc={frame.dlc} echo_id={echo_id}")

        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            for item in ch.recv(timeout=0.2, max_frames=32):
                kind = "echo" if item.is_echo else "rx"
                print(
                    f"{kind}: ch={item.channel} id=0x{item.can_id:X} "
                    f"dlc={item.dlc} data={item.data.hex().upper()} "
                    f"fd={item.fd} brs={item.brs} ts={item.timestamp_us}"
                )
        ch.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
