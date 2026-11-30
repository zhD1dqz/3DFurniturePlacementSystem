"""Pose and sharpness selection. No phone, COLMAP, or training run."""

import math
import unittest

import capture_select as select


def orbit(index, step_deg, radius=0.8, height=1.0):
    yaw = math.radians(step_deg * index)
    cosine, sine = math.cos(yaw), math.sin(yaw)
    return [
        [cosine, 0.0, sine, radius * sine],
        [0.0, 1.0, 0.0, height],
        [-sine, 0.0, cosine, radius * cosine],
        [0.0, 0.0, 0.0, 1.0],
    ]


def frame(index, step_deg, sharpness=500.0, ghost=0.0, partial=0, radius=0.8):
    return {
        "name": f"frame-{index:04d}.jpg",
        "pose": orbit(index, step_deg, radius=radius),
        "sharpness": sharpness,
        "ghost": ghost,
        "partial": partial,
    }


class CaptureSelectTests(unittest.TestCase):
    def test_spaced_sharp_orbit_is_kept(self):
        records = [frame(index, 15) for index in range(25)]
        decision = select.choose_frames(records)
        self.assertEqual(decision["selected"], list(range(25)))
        self.assertFalse(decision["relaxed"])
        self.assertEqual(len(decision["few_shot"]), 24)

    def test_blur_ghost_partial_and_close_poses_are_removed(self):
        records = [frame(index, 15) for index in range(22)]
        duplicate = frame(3, 15, sharpness=800)
        duplicate["name"] = "frame-dup.jpg"
        duplicate["pose"][0][3] += 0.01
        records.insert(4, duplicate)
        records.append(frame(22, 15, sharpness=20))
        records.append(frame(40, 15, ghost=0.8))
        records.append(frame(55, 15, partial=1))
        decision = select.choose_frames(records)
        reasons = decision["reasons"]
        self.assertEqual(reasons[23], "blur")
        self.assertEqual(reasons[24], "ghost")
        self.assertEqual(reasons[25], "partial_subject")
        self.assertEqual(reasons[3], "near_duplicate")
        self.assertIn(4, decision["selected"])
        self.assertNotIn(3, decision["selected"])

    def test_very_dense_orbit_relaxes_until_enough_views_remain(self):
        records = [frame(index, 4, radius=0.3) for index in range(40)]
        decision = select.choose_frames(records)
        self.assertGreaterEqual(len(decision["selected"]), 20)
        self.assertTrue(decision["relaxed"])

    def test_long_scan_is_capped_without_losing_both_ends(self):
        records = [frame(index, 4) for index in range(40)]
        decision = select.choose_frames(records, {
            "max_frames": 10, "min_frames": 8, "min_angle_deg": 0, "min_move_m": 100})
        selected = decision["selected"]
        self.assertEqual(selected[0], 0)
        self.assertEqual(selected[-1], 39)
        self.assertEqual(len(selected), 10)
        self.assertGreater(decision["rejected_counts"].get("redundant_view", 0), 0)

    def test_too_few_sharp_views_stop_training(self):
        records = [frame(index, 15, sharpness=10) for index in range(30)]
        records.extend(frame(index, 15, sharpness=500) for index in range(4))
        with self.assertRaises(select.CaptureSelectError):
            select.choose_frames(records)


if __name__ == "__main__":
    unittest.main()
