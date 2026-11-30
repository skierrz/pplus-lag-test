"""Minimal stdlib-only PNG reader and region luminance helpers for lag-test verification."""
import struct
import zlib


def read_png(path):
    """Return (width, height, channels, rows) for an 8-bit RGB or RGBA PNG.

    rows[y] is a bytes object of length width * channels.
    """
    with open(path, "rb") as f:
        data = f.read()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError(f"{path} is not a PNG")
    pos, idat, width = 8, [], None
    while pos < len(data):
        length, kind = struct.unpack_from(">I4s", data, pos)
        body = data[pos + 8:pos + 8 + length]
        if kind == b"IHDR":
            width, height, depth, color, _, _, interlace = struct.unpack(">IIBBBBB", body)
            if depth != 8 or color not in (2, 6) or interlace:
                raise ValueError(f"{path}: only 8-bit RGB/RGBA, non-interlaced PNGs are supported")
            channels = 3 if color == 2 else 4
        elif kind == b"IDAT":
            idat.append(body)
        elif kind == b"IEND":
            break
        pos += 12 + length
    if width is None:
        raise ValueError(f"{path}: missing IHDR chunk")
    raw = zlib.decompress(b"".join(idat))
    stride = width * channels
    rows, prev, i = [], bytearray(stride), 0
    for _ in range(height):
        kind, line = raw[i], bytearray(raw[i + 1:i + 1 + stride])
        i += 1 + stride
        for x in range(stride):
            a = line[x - channels] if x >= channels else 0
            b = prev[x]
            c = prev[x - channels] if x >= channels else 0
            if kind == 1:
                line[x] = (line[x] + a) & 0xFF
            elif kind == 2:
                line[x] = (line[x] + b) & 0xFF
            elif kind == 3:
                line[x] = (line[x] + (a + b) // 2) & 0xFF
            elif kind == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[x] = (line[x] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 0xFF
        rows.append(bytes(line))
        prev = line
    return width, height, channels, rows


def mean_luma(path, box=(0.25, 0.25, 0.75, 0.75)):
    """Mean BT.709 relative luma (0.0 .. 255.0) inside normalized box (x0, y0, x1, y1)."""
    width, height, channels, rows = read_png(path)
    x0 = max(0, min(width, int(box[0] * width)))
    y0 = max(0, min(height, int(box[1] * height)))
    x1 = max(x0 + 1, min(width, int(box[2] * width)))
    y1 = max(y0 + 1, min(height, int(box[3] * height)))
    acc = 0.0
    count = 0
    for y in range(y0, y1):
        row = rows[y]
        for x in range(x0, x1):
            p = x * channels
            acc += 0.2126 * row[p] + 0.7152 * row[p + 1] + 0.0722 * row[p + 2]
            count += 1
    return acc / count if count else 0.0
