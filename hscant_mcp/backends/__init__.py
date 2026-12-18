"""Backend package for hscant-mcp."""

from .detect import create_backend, discover_devices

__all__ = ["create_backend", "discover_devices"]
