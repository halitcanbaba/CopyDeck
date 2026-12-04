"""Draws the app icon (no third-party libraries) into assets/icon.ico."""
import math
import os
import struct
import zlib

BLUE, INK = (76, 154, 255), (6, 18, 31)
# Arrow strokes in the 26-unit grid of the in-app logo.
SEGMENTS = [((7, 10.5), (16.5, 10.5)), ((16.5, 10.5), (13.5, 7.5)),
            ((16.5, 10.5), (13.5, 13.5)), ((19, 15.5), (9.5, 15.5)),
            ((9.5, 15.5), (12.5, 12.5)), ((9.5, 15.5), (12.5, 18.5))]


def seg_dist(px, py, a, b):
    (ax, ay), (bx, by) = a, b
    dx, dy = bx - ax, by - ay
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    return math.hypot(px - ax - t * dx, py - ay - t * dy)


def rect_dist(px, py):  # signed distance to the rounded square
    qx, qy = abs(px - 13) - 12 + 7, abs(py - 13) - 12 + 7
    return math.hypot(max(qx, 0), max(qy, 0)) + min(max(qx, qy), 0) - 7


def render(size):
    scale = 26 / size
    rows = bytearray()
    for y in range(size):
        rows.append(0)
        for x in range(size):
            px, py = (x + 0.5) * scale, (y + 0.5) * scale
            cover = max(0.0, min(1.0, 0.5 - rect_dist(px, py) / scale))
            d = min(seg_dist(px, py, a, b) for a, b in SEGMENTS)
            ink = max(0.0, min(1.0, 0.5 + (1.0 - d) / scale))
            rgb = [round(BLUE[i] * (1 - ink) + INK[i] * ink) for i in range(3)]
            rows += bytes(rgb + [round(255 * cover)])
    def chunk(tag, data):
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(
            ">I", zlib.crc32(body))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(rows), 9))
            + chunk(b"IEND", b""))


def main():
    sizes = [16, 24, 32, 48, 64, 256]
    images = [render(s) for s in sizes]
    out = struct.pack("<HHH", 0, 1, len(sizes))
    offset = 6 + 16 * len(sizes)
    for s, img in zip(sizes, images):
        out += struct.pack("<BBBBHHII", s % 256, s % 256, 0, 0, 1, 32,
                           len(img), offset)
        offset += len(img)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    os.makedirs(os.path.join(root, "assets"), exist_ok=True)
    with open(os.path.join(root, "assets", "icon.ico"), "wb") as f:
        f.write(out + b"".join(images))


if __name__ == "__main__":
    main()
