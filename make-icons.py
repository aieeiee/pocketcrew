#!/usr/bin/env python3
"""Generate PocketCrew PWA icons (stdlib only, no binary assets in git)."""
import os
import struct
import sys
import zlib


def png(size, rgb):
    raw = b"".join(b"\x00" + bytes(rgb) * size for _ in range(size))

    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def generate_icons(base_dir=".", *, web_only=False):
    targets = [(192, "icon-192.png"), (512, "icon-512.png")]
    if not web_only:
        targets.extend([
            (192, "android/res/mipmap-xxhdpi/ic_launcher.png"),
            (512, "android/res/mipmap-xxxhdpi/ic_launcher.png"),
        ])
    written = []
    for size, rel in targets:
        path = os.path.join(base_dir, rel)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "wb") as f:
            f.write(png(size, (37, 99, 235)))
        written.append(path)
    return written


if __name__ == "__main__":
    web_only = "--web-only" in sys.argv[1:]
    generate_icons(".", web_only=web_only)
    print("icons written")
