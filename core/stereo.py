"""Stereo frame timestamps and point disparity for rectified image pairs."""

import re
import struct


def stereo_sei(annex_b: bytes) -> dict | None:
    for nal in re.split(rb"\x00\x00(?:\x00)?\x01", annex_b):
        if len(nal) < 3 or ((nal[0] >> 1) & 63) != 39:
            continue
        rbsp = nal[2:].replace(b"\x00\x00\x03", b"\x00\x00")
        offset = 0
        while offset + 2 <= len(rbsp):
            values = []
            for _ in range(2):
                value = 0
                while offset < len(rbsp) and rbsp[offset] == 255:
                    value += 255
                    offset += 1
                if offset == len(rbsp):
                    return None
                values.append(value + rbsp[offset])
                offset += 1
            kind, size = values
            data = rbsp[offset:offset + size]
            offset += size
            if kind == 5 and len(data) == 50 and data.startswith(b"MDSTEREOPAIRV1\0\1"):
                version, layout, *values = struct.unpack("<BBIIQQQ", data[16:])
                if (version, layout) == (1, 1):
                    return dict(zip(("left_seq", "right_seq", "left_mono_ns", "right_mono_ns", "unix_ns"), values))
    return None


def point_match(image, x: int, y: int) -> dict:
    import cv2
    import numpy as np

    left, right = np.split(np.asarray(image.convert("L")), 2)
    height, width = left.shape
    radius, vertical = 12, 10
    if not (radius + 3 <= x < width - radius and radius + vertical <= y < height - radius - vertical):
        raise ValueError("请点画面内部有纹理的位置")
    patch = left[y-radius:y+radius+1, x-radius:x+radius+1]
    if patch.std() < 8:
        raise ValueError("这个位置纹理太少，请点物体边缘或图案")
    first = max(0, x - radius - 192)
    if x - radius - first < 3:
        raise ValueError("请点离画面左边缘更远的位置")
    def match(source, template, x0, x1, y0, y1):
        scores = cv2.matchTemplate(source[y0:y1, x0:x1], template, cv2.TM_CCOEFF_NORMED)
        _, score, _, (col, row) = cv2.minMaxLoc(scores)
        scores[max(0, row-3):row+4, max(0, col-3):col+4] = -1
        if score < 0.76 or score - scores.max() < 0.055:
            raise ValueError("左右眼找不到唯一匹配，请点静止物体上的清晰图案")
        return x0 + col + radius, y0 + row + radius

    rx, ry = match(right, patch, first, x+radius-1, y-radius-vertical, y+radius+vertical+1)
    if rx - radius == first or abs(ry-y) == vertical:
        raise ValueError("匹配点到达搜索边界，请换一个较远的目标或检查双目校正")
    template = right[ry-radius:ry+radius+1, rx-radius:rx+radius+1]
    bx, by = match(left, template, rx-radius+2, min(width, rx+192+radius+1),
                   max(0, ry-radius-vertical), min(height, ry+radius+vertical+1))
    if abs(bx-x) > 2 or abs(by-y) > 2:
        raise ValueError("左右眼往返匹配不一致，请换一个纹理清晰的点")
    return {"disparity_px": float(x-rx), "right_x": rx, "right_y": ry, "vertical_px": ry-y}


def point_disparity(image, x: int, y: int) -> float:
    return point_match(image, x, y)["disparity_px"]
