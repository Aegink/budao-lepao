"""Passive map-marker candidates from the supplied 运动世界 7.4.01 APK.

The detector reads bitmap resources in memory. A match describes pixels only:
it does not establish position, distance, bearing, or completion of a run.
"""
from __future__ import annotations

from dataclasses import dataclass
import io
import math
from pathlib import Path
import zipfile

import cv2
import numpy as np
from PIL import Image


# Exact resources.arsc mapping from the supplied versionCode=409 APK.
TEMPLATE_RESOURCES = (
    ("mandatory", False, "res/vaw.png"),
    ("mandatory", False, "res/BK9.png"),
    ("mandatory", True, "res/wMG.png"),
    ("mandatory", True, "res/8CL.png"),
    ("ordinary", False, "res/O_T.png"),
    ("ordinary", False, "res/jXk.png"),
    ("ordinary", True, "res/ZGU.png"),
    ("ordinary", True, "res/lD3.png"),
    ("location", False, "res/mkA.png"),
    ("location", False, "res/-DG.png"),
)


@dataclass(frozen=True)
class MapMarker:
    kind: str
    passed: bool
    bounds: tuple[int, int, int, int]
    score: float


@dataclass(frozen=True)
class _Template:
    kind: str
    passed: bool
    source: str
    scale: float
    rotation: int
    image: np.ndarray
    mask: np.ndarray
    offset: tuple[int, int]
    full_size: tuple[int, int]


def _overlap(a, b):
    x1, y1 = max(a[0], b[0]), max(a[1], b[1])
    x2, y2 = min(a[2], b[2]), min(a[3], b[3])
    intersection = max(0, x2 - x1) * max(0, y2 - y1)
    if not intersection:
        return False
    area_a = (a[2] - a[0]) * (a[3] - a[1])
    area_b = (b[2] - b[0]) * (b[3] - b[1])
    # The smaller coverage test also removes a small-scale match fully inside
    # a larger match. This is deliberately conservative for overlapping pins.
    return (intersection / (area_a + area_b - intersection) >= 0.35 or
            intersection / min(area_a, area_b) >= 0.7)


class SportsWorldMapVision:
    """Locate known marker artwork without interacting with any device.

    `threshold` is 1 minus OpenCV's normalized squared pixel difference.
    It is a similarity score, not a probability. DPI, themes, rotation,
    animation, or occlusion may cause missed matches and need calibration.
    """

    def __init__(self, apk_path, *, scales=(0.6, 0.75, 1.0, 1.25, 1.5), threshold=0.985,
                 location_rotations=(0, 90, 180, 270)):
        if not math.isfinite(threshold) or not 0 < threshold <= 1:
            raise ValueError("threshold must be finite and between 0 and 1")
        scales = tuple(scales)
        if not scales or any(not math.isfinite(scale) or scale <= 0 for scale in scales):
            raise ValueError("scales must contain positive finite values")
        location_rotations = tuple(location_rotations)
        if not location_rotations or any(angle not in (0, 90, 180, 270) for angle in location_rotations):
            raise ValueError("location_rotations must contain cardinal rotations in degrees")
        self.apk_path = Path(apk_path)
        self.threshold = float(threshold)
        templates = []
        seen = set()
        with zipfile.ZipFile(self.apk_path) as apk:
            for kind, passed, source in TEMPLATE_RESOURCES:
                try:
                    data = apk.read(source)
                except KeyError as exc:
                    raise ValueError("APK 缺少已校对的运动世界图标资源：" + source) from exc
                with Image.open(io.BytesIO(data)) as image:
                    rgba = np.asarray(image.convert("RGBA"))
                for angle in (location_rotations if kind == "location" else (0,)):
                    rotated = np.rot90(rgba, k=angle // 90).copy()
                    for scale in scales:
                        width = max(1, round(rotated.shape[1] * scale))
                        height = max(1, round(rotated.shape[0] * scale))
                        scaled = cv2.resize(rotated, (width, height), interpolation=cv2.INTER_LINEAR)
                        bgr = cv2.cvtColor(scaled[:, :, :3], cv2.COLOR_RGB2BGR)
                        # Semitransparent outlines blend with map tiles. Match
                        # opaque artwork without unknown map background pixels.
                        mask = np.where(scaled[:, :, 3] >= 240, 255, 0).astype(np.uint8)
                        ys, xs = np.where(mask)
                        if len(xs) < 8:
                            raise ValueError("图标缺少足够的不透明像素：" + source)
                        # Transparent padding may be outside the screenshot even
                        # when every visible artwork pixel is present. Trim the
                        # matcher, retain its offset and original sprite bounds.
                        x1, y1, x2, y2 = int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1
                        bgr = np.ascontiguousarray(bgr[y1:y2, x1:x2])
                        mask = np.ascontiguousarray(mask[y1:y2, x1:x2])
                        key = (kind, passed, bgr.shape, bgr.tobytes(), mask.tobytes())
                        if key in seen:
                            continue
                        seen.add(key)
                        bgr.setflags(write=False)
                        mask.setflags(write=False)
                        templates.append(_Template(kind, passed, source, float(scale), angle,
                                                   bgr, mask, (x1, y1), (width, height)))
        self.templates = tuple(templates)

    def detect(self, image: Image.Image, region=None) -> list[MapMarker]:
        """Return deduplicated marker candidates with global image bounds.

        `region`, when given, is a pixel rectangle `(left, top, right, bottom)`.
        Rectangles are clipped to the image; an empty region returns no matches.
        Returned bounds describe the complete source sprite. Transparent padding
        can extend outside the screenshot; bounds are not GPS/map anchor points.
        No template images, screenshots, or extracted APK contents are written.
        """
        width, height = image.size
        if region is None:
            left, top, right, bottom = 0, 0, width, height
        else:
            if len(region) != 4 or any(not math.isfinite(v) for v in region):
                raise ValueError("region must contain four finite coordinates")
            left, top, right, bottom = map(int, region)
            left, top = max(0, left), max(0, top)
            right, bottom = min(width, right), min(height, bottom)
        if right <= left or bottom <= top:
            return []
        rgb = np.asarray(image.crop((left, top, right, bottom)).convert("RGB"))
        frame = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
        candidates = []
        for template in self.templates:
            th, tw = template.image.shape[:2]
            if th > frame.shape[0] or tw > frame.shape[1]:
                continue
            difference = cv2.matchTemplate(frame, template.image, cv2.TM_SQDIFF_NORMED,
                                           mask=template.mask)
            # A zero-energy patch can produce NaN/Inf in normalized matching.
            # Never let it become a successful or best-scoring detection.
            difference = np.where(np.isfinite(difference), np.maximum(difference, 0), np.inf)
            local_minimum = cv2.erode(difference, np.ones((5, 5), dtype=np.uint8))
            ys, xs = np.where((difference <= 1 - self.threshold) & (difference == local_minimum))
            # A route has only a handful of points. Bound work on pathological
            # repeated patterns while preserving the strongest candidates.
            order = np.argsort(difference[ys, xs], kind="stable")[:64]
            for index in order:
                x, y = int(xs[index]), int(ys[index])
                score = float(np.clip(1.0 - difference[y, x], 0.0, 1.0))
                if not math.isfinite(score):
                    continue
                original_x = left + x - template.offset[0]
                original_y = top + y - template.offset[1]
                candidates.append(MapMarker(template.kind, template.passed,
                                            (original_x, original_y,
                                             original_x + template.full_size[0],
                                             original_y + template.full_size[1]), score))
        kept = []
        for marker in sorted(candidates, key=lambda candidate: candidate.score, reverse=True):
            if not any(_overlap(marker.bounds, previous.bounds) for previous in kept):
                kept.append(marker)
        return kept
