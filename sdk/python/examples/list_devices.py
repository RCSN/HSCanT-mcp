"""List connected HScanT devices."""

import sys

from hscant import list_devices


def main() -> int:
    devices = list_devices()
    if not devices:
        print("no HScanT device found")
        return 1
    for info in devices:
        print(f"serial: {info.serial}")
        print(f"  id: {info.id}")
        print(f"  product: {info.product}")
        print(f"  firmware: {info.firmware}")
        print(f"  mode: {info.mode} ({info.mode_label})")
        print(f"  channels: {info.channels}, interfaces: {info.interfaces}")
        if info.error:
            print(f"  error: {info.error}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
