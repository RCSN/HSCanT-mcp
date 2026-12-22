"""HScanT Windows WinUSB SDK (gs_usb protocol)."""

from ._constants import MODE_GS_USB_1IF, MODE_GS_USB_4IF
from ._errors import DeviceBusyError, HscantError, UnsupportedError
from .core import (
    Channel,
    Device,
    DeviceInfo,
    Frame,
    dlc_to_len,
    len_to_dlc,
    list_devices,
    open_device,
)

__version__ = "0.1.0"

__all__ = [
    "Channel",
    "Device",
    "DeviceInfo",
    "Frame",
    "DeviceBusyError",
    "HscantError",
    "UnsupportedError",
    "dlc_to_len",
    "len_to_dlc",
    "list_devices",
    "open_device",
    "MODE_GS_USB_4IF",
    "MODE_GS_USB_1IF",
]
