"""Synthetic RGBA sprites test matching mechanics, not real-screen accuracy."""
import base64
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import numpy as np
from PIL import Image, ImageDraw

from sports_world_vision import SportsWorldMapVision, TEMPLATE_RESOURCES


def sprite(kind, passed):
    image = Image.new("RGBA", (24, 24), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    color = {"mandatory": (255, 140, 0, 255), "ordinary": (80, 170, 30, 255),
             "location": (30, 100, 245, 255)}[kind]
    if kind == "location":
        draw.polygon([(12, 2), (21, 20), (12, 16), (3, 20)], fill=color)
        draw.line([(12, 6), (12, 12)], fill="white", width=2)
    else:
        draw.ellipse((3, 2, 21, 20), fill=color)
        draw.line([(12, 19), (12, 23)], fill=color, width=2)
        if passed:
            draw.line([(6, 11), (10, 15), (17, 7)], fill="white", width=3)
        else:
            draw.rectangle((9, 7, 14, 13), fill="white")
    return image


class VisionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.apk = Path(cls.directory.name) / "synthetic.apk"
        with zipfile.ZipFile(cls.apk, "w") as archive:
            for kind, passed, filename in TEMPLATE_RESOURCES:
                output = io.BytesIO()
                sprite(kind, passed).save(output, format="PNG")
                archive.writestr(filename, output.getvalue())

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def detector(self, **kwargs):
        return SportsWorldMapVision(self.apk, **kwargs)

    def scene(self):
        return Image.new("RGB", (240, 160), (225, 230, 218))

    def test_separate_kinds_and_passed_states(self):
        scene = self.scene()
        expected = [("mandatory", False, (20, 25)), ("ordinary", True, (100, 70)),
                    ("location", False, (175, 30))]
        for kind, passed, position in expected:
            image = sprite(kind, passed)
            scene.paste(image, position, image)
        detected = self.detector().detect(scene)
        self.assertEqual(len(detected), 3)
        self.assertEqual({(m.kind, m.passed) for m in detected}, {(k, p) for k, p, _ in expected})
        for marker in detected:
            self.assertGreaterEqual(marker.score, 0.985)

    def test_both_mandatory_states_are_distinguished(self):
        scene = self.scene()
        for passed, position in ((False, (20, 20)), (True, (100, 20))):
            image = sprite("mandatory", passed)
            scene.paste(image, position, image)
        detected = self.detector().detect(scene)
        self.assertEqual(len(detected), 2)
        self.assertEqual({(m.kind, m.passed) for m in detected}, {("mandatory", False), ("mandatory", True)})

    def test_scaled_icon_and_global_region_coordinates(self):
        scene = self.scene()
        image = sprite("ordinary", False).resize((30, 30), Image.Resampling.BILINEAR)
        scene.paste(image, (120, 85), image)
        detected = self.detector().detect(scene, region=(100, 70, 180, 140))
        self.assertEqual(len(detected), 1)
        self.assertEqual((detected[0].kind, detected[0].passed), ("ordinary", False))
        self.assertEqual(detected[0].bounds, (120, 85, 150, 115))

    def test_screenshot_downscale_and_rotated_location(self):
        scene = self.scene()
        image = sprite("location", False).rotate(180).resize((14, 14), Image.Resampling.BILINEAR)
        scene.paste(image, (120, 85), image)
        detected = self.detector().detect(scene)
        self.assertEqual(len(detected), 1)
        self.assertEqual(detected[0].kind, "location")

    def test_offscreen_transparent_margin_does_not_hide_visible_artwork(self):
        scene = self.scene()
        image = sprite("ordinary", False)
        scene.paste(image, (-3, 30), image)
        detected = self.detector(scales=(1,)).detect(scene)
        self.assertEqual(len(detected), 1)
        self.assertEqual(detected[0].bounds, (-3, 30, 21, 54))

    def test_transparent_background_is_not_matched_as_black(self):
        scene = Image.new("RGB", (100, 80), "white")
        image = sprite("mandatory", True)
        scene.paste(image, (40, 30), image)
        detected = self.detector(scales=(1,)).detect(scene)
        self.assertEqual(len(detected), 1)
        self.assertEqual(detected[0].bounds, (40, 30, 64, 54))

    def test_duplicate_scales_and_sources_do_not_duplicate_a_marker(self):
        scene = self.scene()
        image = sprite("ordinary", True)
        scene.paste(image, (80, 70), image)
        detected = self.detector(scales=(0.75, 1, 1, 1.25, 1.5)).detect(scene)
        self.assertEqual(len(detected), 1)

    def test_plain_backgrounds_and_empty_regions_have_no_candidates(self):
        detector = self.detector()
        for color in ("black", "white", (100, 100, 100)):
            with self.subTest(color=color):
                self.assertEqual(detector.detect(Image.new("RGB", (100, 80), color)), [])
        self.assertEqual(detector.detect(self.scene(), (300, 200, 400, 300)), [])
        self.assertEqual(detector.detect(self.scene(), (40, 40, 20, 20)), [])

    def test_nan_and_infinity_are_never_candidates(self):
        def nonfinite(frame, template, *_args, **_kwargs):
            shape = (frame.shape[0] - template.shape[0] + 1,
                     frame.shape[1] - template.shape[1] + 1)
            output = np.full(shape, np.nan, dtype=np.float32)
            output[0, 0] = np.inf
            return output
        with patch("sports_world_vision.cv2.matchTemplate", side_effect=nonfinite):
            self.assertEqual(self.detector().detect(self.scene()), [])

    def test_invalid_configuration_and_missing_known_resources(self):
        for kwargs in ({"threshold": float("nan")}, {"threshold": 0}, {"scales": ()},
                       {"scales": (float("inf"),)}, {"location_rotations": (45,)}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.detector(**kwargs)
        empty = Path(self.directory.name) / "empty.apk"
        with zipfile.ZipFile(empty, "w"):
            pass
        with self.assertRaisesRegex(ValueError, "资源"):
            SportsWorldMapVision(empty)


# Optional private regression crops are local-only and never distributed.
_REAL_CROPS = {}
_private_crops = os.environ.get("SPORTS_WORLD_PRIVATE_CROPS")
if _private_crops:
    import json
    _REAL_CROPS = json.loads(Path(_private_crops).read_text(encoding="utf-8"))

_REAL_APK = Path(os.environ.get(
    "SPORTS_WORLD_TEST_APK", ""))


@unittest.skipUnless(_REAL_APK.is_file() and _REAL_CROPS, "Set SPORTS_WORLD_TEST_APK and SPORTS_WORLD_PRIVATE_CROPS locally")
class RealScreenRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.vision = SportsWorldMapVision(_REAL_APK)

    def crop(self, name):
        return Image.open(io.BytesIO(base64.b64decode(_REAL_CROPS[name]))).convert("RGB")

    def test_actual_left_edge_ordinary_and_mandatory_icons(self):
        for name, kind in (("live_edge_ordinary", "ordinary"), ("live_mandatory", "mandatory")):
            with self.subTest(name=name):
                found = self.vision.detect(self.crop(name))
                self.assertEqual(len(found), 1)
                self.assertEqual((found[0].kind, found[0].passed), (kind, False))
        self.assertEqual(self.vision.detect(self.crop("live_edge_ordinary"))[0].bounds,
                         (-9, 11, 87, 107))

    def test_actual_downscaled_rotated_location_arrow(self):
        found = self.vision.detect(self.crop("home_rotated_location"))
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].kind, "location")
        self.assertEqual(found[0].bounds, (10, 8, 64, 62))

    def test_actual_start_badge_occlusion_does_not_invent_location(self):
        found = self.vision.detect(self.crop("live_occluded_location"))
        self.assertFalse(any(marker.kind == "location" for marker in found))


if __name__ == "__main__":
    unittest.main()
