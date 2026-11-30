"""Choose phone-scan frames for training using saved poses and image scores.

The capture folder stays intact. Callers copy only the selected images into
the COLMAP dataset.
"""

from __future__ import annotations

import math

import frame_select


DEFAULTS = {
    "min_frames": 20,
    "max_frames": 80,
    "few_shot_frames": 24,
    "min_angle_deg": 12.0,
    "min_move_m": 0.18,
    "blur_ratio": frame_select.DEFAULTS["blur_ratio"],
    "blur_floor": frame_select.DEFAULTS["blur_floor"],
    "ghost_min": frame_select.DEFAULTS["ghost_min"],
}


class CaptureSelectError(Exception):
    pass


def _rotation_angle(left, right):
    trace = 0.0
    for row in range(3):
        for col in range(3):
            trace += left[col][row] * right[col][row]
    cosine = max(-1.0, min(1.0, (trace - 1.0) / 2.0))
    return math.degrees(math.acos(cosine))


def _position(pose):
    return pose[0][3], pose[1][3], pose[2][3]


def _distance(left, right):
    return math.sqrt(sum((a - b) ** 2 for a, b in zip(_position(left), _position(right))))


def _separated(left, right, min_angle, min_move):
    return _rotation_angle(left, right) >= min_angle or _distance(left, right) >= min_move


def _farthest(indices, records, count):
    if len(indices) <= count:
        return sorted(indices)
    selected = [max(indices, key=lambda index: records[index]["sharpness"] or 0.0)]
    remaining = set(indices)
    remaining.remove(selected[0])
    while len(selected) < count and remaining:
        def nearest(index):
            return min(_rotation_angle(records[index]["pose"], records[chosen]["pose"]) for chosen in selected)

        nxt = max(remaining, key=nearest)
        selected.append(nxt)
        remaining.remove(nxt)
    return sorted(selected)


def _passes(records, settings, use_image_scores, use_ghost, min_angle, min_move):
    scored = [record["sharpness"] for record in records if record.get("sharpness") is not None]
    median = sorted(scored)[len(scored) // 2] if scored else 0.0
    blur_cut = max(settings["blur_floor"], settings["blur_ratio"] * median) if use_image_scores else None
    reasons = {}
    allowed = []
    for index, record in enumerate(records):
        sharpness = record.get("sharpness")
        if use_image_scores and sharpness is None:
            reasons[index] = "unreadable"
            continue
        if use_image_scores and sharpness < blur_cut:
            reasons[index] = "blur"
            continue
        if use_image_scores and record.get("partial", 0) >= 1:
            reasons[index] = "partial_subject"
            continue
        if use_image_scores and use_ghost and record.get("ghost", 0.0) >= settings["ghost_min"]:
            reasons[index] = "ghost"
            continue
        allowed.append(index)
    kept = []
    for index in allowed:
        if not kept:
            kept.append(index)
            continue
        if _separated(records[index]["pose"], records[kept[-1]]["pose"], min_angle, min_move):
            kept.append(index)
            continue
        current = records[index].get("sharpness") or 0.0
        previous = records[kept[-1]].get("sharpness") or 0.0
        if current > previous:
            reasons[kept[-1]] = "near_duplicate"
            kept[-1] = index
        else:
            reasons[index] = "near_duplicate"
    return kept, reasons, median


def _counts(reasons):
    counts = {}
    for reason in reasons.values():
        counts[reason] = counts.get(reason, 0) + 1
    return counts


def choose_frames(records, settings=None, use_image_scores=True):
    if not records:
        raise CaptureSelectError("没有可筛选的扫描画面。")
    settings = {**DEFAULTS, **(settings or {})}
    minimum = settings["min_frames"]
    attempts = (
        (settings["blur_ratio"], True, settings["min_angle_deg"], settings["min_move_m"], False),
        (settings["blur_ratio"] * 0.55, False, settings["min_angle_deg"] * 0.5, settings["min_move_m"] * 0.5, True),
        (0.0, False, 0.0, 0.0, True),
    )
    kept, reasons, median, relaxed = [], {}, 0.0, False
    for blur_ratio, use_ghost, min_angle, min_move, mark_relaxed in attempts:
        kept, reasons, median = _passes(
            records, {**settings, "blur_ratio": blur_ratio}, use_image_scores, use_ghost, min_angle, min_move)
        relaxed = mark_relaxed
        if len(kept) >= minimum:
            break
    else:
        detail = "、".join(f"{name} {count}" for name, count in _counts(reasons).items()) or "无"
        raise CaptureSelectError(
            f"清晰且角度分开的画面只有 {len(kept)} 张，低于 {minimum} 张。剔除：{detail}。"
            "请重新绕拍，放慢，并让整件家具留在画面里。")
    if len(kept) > settings["max_frames"]:
        capped = set(_farthest(kept, records, settings["max_frames"]))
        for index in kept:
            if index not in capped:
                reasons[index] = "redundant_view"
        kept = [index for index in kept if index in capped]
    few_shot = _farthest(kept, records, min(settings["few_shot_frames"], len(kept)))
    return {
        "selected": kept,
        "reasons": reasons,
        "rejected_counts": _counts(reasons),
        "relaxed": relaxed,
        "sharpness_median": median,
        "few_shot": few_shot,
    }
