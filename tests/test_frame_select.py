"""Frame filters use synthetic thumbnails, not a reconstruction run."""

from pathlib import Path
import tempfile
import unittest

import frame_select as select


WIDTH, HEIGHT = 160, 120


def blank(value=170):
    return bytearray([value]) * (WIDTH * HEIGHT)


def texture(image, x0, y0, x1, y1, dark=30, light=210):
    for y in range(max(0, y0), min(HEIGHT, y1)):
        row = y * WIDTH
        for x in range(max(0, x0), min(WIDTH, x1)):
            image[row + x] = dark if ((x // 4) + (y // 4)) % 2 == 0 else light


def slats(image, x0, y0, x1, y1):
    for y in range(y0, y1):
        row = y * WIDTH
        for x in range(x0, x1):
            image[row + x] = 20 if (x // 6) % 2 == 0 else 220


def box_blur(image, radius):
    source = bytes(image)
    output = bytearray(len(image))
    for y in range(HEIGHT):
        for x in range(WIDTH):
            total = count = 0
            for dy in range(-radius, radius + 1):
                yy = min(HEIGHT - 1, max(0, y + dy))
                row = yy * WIDTH
                for dx in range(-radius, radius + 1):
                    xx = min(WIDTH - 1, max(0, x + dx))
                    total += source[row + xx]
                    count += 1
            output[y * WIDTH + x] = total // count
    return output


def ghost(image, shift=8):
    source = bytes(image)
    output = bytearray(len(image))
    for y in range(HEIGHT):
        row = y * WIDTH
        for x in range(WIDTH):
            other = min(WIDTH - 1, max(0, x - shift))
            output[row + x] = (source[row + x] + source[row + other]) // 2
    return output


def centered():
    image = blank()
    texture(image, 40, 28, 120, 96)
    return image


def measure(image):
    return select.measure(bytes(image), WIDTH, HEIGHT)


class MeasureTests(unittest.TestCase):
    def test_rejects_blur_ghost_and_cropped_subject_but_keeps_texture(self):
        sharp = measure(centered())
        blurred = measure(box_blur(centered(), 6))
        doubled = measure(ghost(centered()))
        cropped = blank()
        texture(cropped, 0, 30, 58, 95)
        cropped = measure(cropped)
        grain = blank()
        slats(grain, 36, 24, 124, 100)
        grain = measure(grain)
        contained = blank()
        texture(contained, 18, 28, 70, 96)
        contained = measure(contained)

        self.assertGreater(sharp["sharpness"], blurred["sharpness"] * 20)
        self.assertEqual(sharp["ghost"], 0.0)
        self.assertGreaterEqual(doubled["ghost"], 0.42)
        self.assertEqual(grain["ghost"], 0.0)
        self.assertEqual(cropped["partial"], 1.0)
        self.assertEqual(sharp["partial"], 0.0)
        self.assertEqual(contained["partial"], 0.0)
        self.assertGreater(grain["anisotropy"], 0.6)

    def test_near_duplicate_distance_is_smaller_than_a_real_viewpoint_change(self):
        original = measure(centered())
        noisy = bytearray(centered())
        noisy[1000] = 40
        moved = blank()
        texture(moved, 70, 34, 140, 100)
        self.assertLess(select.descriptor_distance(original, measure(noisy)), 0.02)
        self.assertGreater(select.descriptor_distance(original, measure(moved)), 0.25)


class ChooseTests(unittest.TestCase):
    def decide(self, images, **settings):
        base = {"target_frames": 20, "min_frames": 4, "few_shot_frames": 4}
        base.update(settings)
        return select.choose([measure(image) for image in images], base)

    def test_drops_bad_frames_and_keeps_one_copy_of_a_repeated_angle(self):
        images = []
        for contrast in (80, 140, 40):
            image = blank()
            texture(image, 40, 28, 120, 96, dark=contrast, light=255 - contrast)
            images.append(image)
        for origin in (28, 55, 82):
            image = blank()
            texture(image, origin, 26, origin + 50, 98)
            images.append(image)
        images.append(box_blur(centered(), 6))
        images.append(ghost(centered()))
        cropped = blank()
        texture(cropped, 0, 30, 58, 95)
        images.append(cropped)
        grain = blank()
        slats(grain, 36, 24, 124, 100)
        images.append(grain)

        decision = self.decide(images)
        reasons = decision["reasons"]
        self.assertEqual(reasons[6], "blur")
        self.assertEqual(reasons[7], "ghost")
        self.assertEqual(reasons[8], "partial_subject")
        self.assertIn(9, decision["selected"])
        kept_repeats = [index for index in decision["selected"] if index < 3]
        self.assertEqual(kept_repeats, [2])
        self.assertGreaterEqual(len(decision["selected"]), 4)
        self.assertFalse(decision["relaxed"])

    def test_caps_training_views_across_the_whole_orbit(self):
        images = []
        for origin in range(16, 110, 6):
            image = blank()
            texture(image, origin, 24, origin + 42, 96)
            images.append(image)
        decision = self.decide(images, target_frames=5, min_frames=4)
        selected = decision["selected"]
        self.assertEqual(len(selected), 5)
        self.assertLess(selected[0], 4)
        self.assertGreater(selected[-1], len(images) - 5)
        self.assertIn("redundant_view", decision["rejected_counts"])

    def test_blur_and_duplicate_only_video_is_rejected(self):
        images = [box_blur(centered(), 6) for _ in range(12)]
        with self.assertRaises(select.FrameSelectError):
            self.decide(images, min_frames=6)

    def test_relaxation_can_keep_a_sharp_double_when_nothing_else_exists(self):
        images = []
        for origin in range(24, 96, 6):
            image = blank()
            texture(image, origin, 28, origin + 44, 96)
            images.append(ghost(image, 8))
        decision = self.decide(images, min_frames=8, target_frames=20)
        self.assertTrue(decision["relaxed"])
        self.assertGreaterEqual(len(decision["selected"]), 8)

    def test_uniform_indices_cover_both_ends(self):
        chosen = select.uniform_indices(10, 4)
        self.assertEqual(chosen[0], 0)
        self.assertEqual(chosen[-1], 9)
        self.assertEqual(len(chosen), 4)

    def test_pgm_roundtrip_and_comments(self):
        payload = bytes(centered())
        raw = b"P5\n# comment\n160 120\n255\n" + payload
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "frame.pgm"
            path.write_bytes(raw)
            width, height, pixels = select.read_pgm(path)
        self.assertEqual((width, height), (WIDTH, HEIGHT))
        self.assertEqual(pixels, payload)


if __name__ == "__main__":
    unittest.main()
