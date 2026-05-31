"""Helpers for the image (vision) channel.

The browser sends an image as base64; Bedrock Converse wants raw bytes plus a
format string ("png" | "jpeg" | "gif" | "webp"). decode_image normalizes a
data-URL or bare base64 string into (bytes, format).
"""

from __future__ import annotations

import base64

_SUPPORTED = {"png", "jpeg", "jpg", "gif", "webp"}


def decode_image(b64: str, fmt: str | None = None) -> tuple[bytes, str]:
    if b64.startswith("data:"):
        header, _, payload = b64.partition(",")
        # header looks like: data:image/png;base64
        mime = header.split(";")[0].removeprefix("data:")
        fmt = fmt or mime.split("/")[-1]
        b64 = payload
    fmt = (fmt or "png").lower()
    if fmt == "jpg":
        fmt = "jpeg"
    if fmt not in _SUPPORTED:
        raise ValueError(f"unsupported image format: {fmt}")
    return base64.b64decode(b64), fmt
