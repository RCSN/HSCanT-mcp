"""Exception types for the HScanT SDK."""


class HscantError(RuntimeError):
    """Base error raised by the HScanT SDK."""


class UnsupportedError(HscantError):
    """The device or firmware does not support the requested operation."""


class DeviceBusyError(HscantError):
    """The device interface is already opened by another program."""
