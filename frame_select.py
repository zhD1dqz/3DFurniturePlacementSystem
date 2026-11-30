"""Pick sharp, complete, widely spaced frames from a video sample.

Uniform ffmpeg sampling keeps blur, doubled edges, cropped furniture, and
near-duplicate viewpoints. Scoring uses a small grayscale thumbnail so the
selector stays in the standard library and can be checked without COLMAP.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path


DEFAULTS = {
    "target_frames": 100,
    "min_frames": 30,
    "thumbnail_width": 160,
    "blur_ratio": 0.40,
    "blur_floor": 18.0,
    "ghost_min": 0.42,
    "motion_anisotropy": 0.62,
    "duplicate_distance": 0.18,
    "few_shot_frames": 24,
}


class FrameSelectError(Exception):
    pass


def read_pgm(path):
    data = Path(path).read_bytes()
    if not data.startswith(b"P5"):
        raise ValueError(f"不是 PGM：{path}")
    index = 2
    tokens = []
    length = len(data)
    while len(tokens) < 3:
        while index < length and data[index] in b" \t\r\n":
            index += 1
        if index >= length:
            break
        if data[index] == ord("#"):
            while index < length and data[index] not in b"\r\n":
                index += 1
            continue
        start = index
        while index < length and data[index] not in b" \t\r\n":
            index += 1
        if start == index:
            break
        tokens.append(data[start:index])
    if len(tokens) != 3:
        raise ValueError(f"PGM 头不完整：{path}")
    width, height, maxval = (int(token) for token in tokens)
    if maxval != 255 or width < 16 or height < 16:
        raise ValueError(f"PGM 无法评分：{width}x{height}")
    if index < length and data[index] in b" \t\r\n":
        index += 1
    pixels = data[index:index + width * height]
    if len(pixels) != width * height:
        raise ValueError(f"PGM 数据不完整：{path}")
    return width, height, pixels


def _gradients(pixels, width, height):
    horizontal = vertical = 0.0
    horizontal_count = vertical_count = 0
    for y in range(height):
        row = y * width
        for x in range(width - 2):
            delta = pixels[row + x + 2] - pixels[row + x]
            horizontal += delta * delta
            horizontal_count += 1
    for y in range(height - 2):
        row = y * width
        below = row + 2 * width
        for x in range(width):
            delta = pixels[below + x] - pixels[row + x]
            vertical += delta * delta
            vertical_count += 1
    horizontal = horizontal / horizontal_count if horizontal_count else 0.0
    vertical = vertical / vertical_count if vertical_count else 0.0
    sharpness = (horizontal + vertical) / 2
    anisotropy = abs(horizontal - vertical) / (horizontal + vertical + 1e-6)
    return sharpness, anisotropy


def _profile_ghost(profile):
    """Isolated autocorrelation peak: one shifted copy, not wood grain or a soft edge."""
    if len(profile) < 12:
        return 0.0
    gradient = [profile[i + 1] - profile[i] for i in range(len(profile) - 1)]
    energy = sum(value * value for value in gradient)
    if energy < 150.0:
        return 0.0
    limit = min(16, len(gradient) // 4)
    # Lag 4 is only a couple of pixels on the thumbnail: door edges and floorboards,
    # not a visible double image.
    correlations = {}
    for lag in range(6, limit + 1):
        correlation = 0.0
        for index in range(len(gradient) - lag):
            correlation += gradient[index] * gradient[index + lag]
        correlations[lag] = correlation / energy
    if not correlations:
        return 0.0
    best_lag = max(correlations, key=correlations.get)
    best = correlations[best_lag]
    if best < 0.42:
        return 0.0
    neighbors = [correlations[lag] for lag in correlations if 0 < abs(lag - best_lag) <= 2]
    if neighbors and max(neighbors) > best * 0.65:
        return 0.0
    half = best_lag // 2
    if half >= 4 and correlations.get(half, 0.0) <= -0.40:
        return 0.0
    return best


def _ghost(pixels, width, height):
    y0, y1 = height // 3, max(height // 3 + 1, (2 * height) // 3)
    x0, x1 = width // 3, max(width // 3 + 1, (2 * width) // 3)
    horizontal = [0.0] * width
    for y in range(y0, y1):
        row = y * width
        for x in range(width):
            horizontal[x] += pixels[row + x]
    scale_y = 1.0 / (y1 - y0)
    for x in range(width):
        horizontal[x] *= scale_y
    vertical = [0.0] * height
    for y in range(height):
        row = y * width
        total = 0
        for x in range(x0, x1):
            total += pixels[row + x]
        vertical[y] = total / (x1 - x0)
    return max(_profile_ghost(horizontal), _profile_ghost(vertical))


def _cell_gradients(pixels, width, height, columns, rows):
    cells = []
    for cy in range(rows):
        y_start = cy * height // rows
        y_end = (cy + 1) * height // rows
        for cx in range(columns):
            x_start = cx * width // columns
            x_end = (cx + 1) * width // columns
            total = 0.0
            count = 0
            for y in range(max(y_start, 1), y_end):
                row = y * width
                previous = row - width
                for x in range(max(x_start, 1), x_end):
                    total += abs(pixels[row + x] - pixels[row + x - 1])
                    total += abs(pixels[row + x] - pixels[previous + x])
                    count += 1
            cells.append(total / count if count else 0.0)
    return cells


def _border_activity(pixels, width, height, axis, end):
    """Mean gradient just inside the frame. A cut-off subject continues through that strip."""
    total = 0.0
    count = 0
    if axis == "x":
        depth = max(4, width // 32)
        xs = range(1, depth) if end == "start" else range(width - depth + 1, width)
        for y in range(height):
            row = y * width
            for x in xs:
                total += abs(pixels[row + x] - pixels[row + x - 1])
                count += 1
    else:
        depth = max(4, height // 32)
        ys = range(1, depth) if end == "start" else range(height - depth + 1, height)
        for y in ys:
            row = y * width
            previous = (y - 1) * width
            for x in range(width):
                total += abs(pixels[row + x] - pixels[previous + x])
                count += 1
    return total / count if count else 0.0


def _partial(pixels, width, height):
    columns, rows = 12, 8
    cells = _cell_gradients(pixels, width, height, columns, rows)
    ordered = sorted(cells)
    cutoff = max(8.0, ordered[int(len(ordered) * 0.62)])
    active = [value >= cutoff for value in cells]
    weights = [cells[index] if active[index] else 0.0 for index in range(len(cells))]
    total = sum(weights)
    if total <= 0:
        return 0.0

    def fraction(predicate):
        return sum(weights[index] for index in range(len(weights)) if predicate(index)) / total

    left_edge = _border_activity(pixels, width, height, "x", "start")
    right_edge = _border_activity(pixels, width, height, "x", "end")
    left_fraction = fraction(lambda index: index % columns < 2)
    right_fraction = fraction(lambda index: index % columns >= columns - 2)
    active_columns = [index % columns for index, flag in enumerate(active) if flag]
    # Half a subject: one frame edge cuts through it, and the opposite side is empty.
    # A complete chair sitting left of center keeps a quiet margin, so it stays.
    if active_columns:
        leftmost, rightmost = min(active_columns), max(active_columns)
        if (left_edge >= 14 and right_edge <= 6 and right_fraction <= 0.10
                and (rightmost + 1) / columns <= 0.62):
            return 1.0
        if (right_edge >= 14 and left_edge <= 6 and left_fraction <= 0.10
                and (columns - leftmost) / columns <= 0.62):
            return 1.0
    active_rows = [y for y in range(rows) if any(active[y * columns + x] for x in range(columns))]
    if not active_rows:
        return 0.0
    span = (active_rows[-1] - active_rows[0] + 1) / rows
    top_edge = _border_activity(pixels, width, height, "y", "start")
    bottom_edge = _border_activity(pixels, width, height, "y", "end")
    top_fraction = fraction(lambda index: index // columns <= 1)
    bottom_fraction = fraction(lambda index: index // columns >= rows - 2)
    if span <= 0.40 and top_edge >= 14 and bottom_edge <= 6 and top_fraction >= 0.70:
        return 1.0
    if span <= 0.40 and bottom_edge >= 14 and top_edge <= 6 and bottom_fraction >= 0.70:
        return 1.0
    return 0.0


def _descriptor(pixels, width, height, grid=8):
    values = []
    for gy in range(grid):
        y_start = gy * height // grid
        y_end = (gy + 1) * height // grid
        for gx in range(grid):
            x_start = gx * width // grid
            x_end = (gx + 1) * width // grid
            total = 0
            count = 0
            for y in range(y_start, y_end):
                row = y * width
                for x in range(x_start, x_end):
                    total += pixels[row + x]
                    count += 1
            values.append(total / count if count else 0.0)
    mean = sum(values) / len(values)
    variance = sum((value - mean) ** 2 for value in values) / len(values)
    std = variance ** 0.5
    if std < 1e-3:
        return tuple(0.0 for _ in values)
    return tuple((value - mean) / std for value in values)


def measure(pixels, width, height):
    sharpness, anisotropy = _gradients(pixels, width, height)
    return {
        "sharpness": sharpness,
        "anisotropy": anisotropy,
        "ghost": _ghost(pixels, width, height),
        "partial": _partial(pixels, width, height),
        "descriptor": _descriptor(pixels, width, height),
    }


def descriptor_distance(left, right):
    left_desc = left["descriptor"]
    right_desc = right["descriptor"]
    return sum(abs(a - b) for a, b in zip(left_desc, right_desc)) / len(left_desc)


def farthest(indices, measures, count):
    if len(indices) <= count:
        return sorted(indices)
    selected = [max(indices, key=lambda index: measures[index]["sharpness"])]
    remaining = set(indices)
    remaining.remove(selected[0])
    while len(selected) < count and remaining:
        def nearest(index):
            return min(descriptor_distance(measures[index], measures[chosen]) for chosen in selected)

        nxt = max(remaining, key=nearest)
        selected.append(nxt)
        remaining.remove(nxt)
    return sorted(selected)


def _quality_reasons(measures, blur_ratio, blur_floor, ghost_min, motion_anisotropy, use_soft_filters):
    ordered = sorted(item["sharpness"] for item in measures)
    median = ordered[len(ordered) // 2]
    reasons = {}
    for index, item in enumerate(measures):
        sharpness = item["sharpness"]
        if sharpness < max(blur_floor, blur_ratio * median):
            reasons[index] = "blur"
            continue
        if item["partial"] >= 1:
            reasons[index] = "partial_subject"
            continue
        if not use_soft_filters:
            continue
        if item["ghost"] >= ghost_min:
            reasons[index] = "ghost"
        elif item["anisotropy"] >= motion_anisotropy and sharpness < 0.50 * median:
            reasons[index] = "motion_blur"
    return reasons, median


def _deduplicate(allowed, measures, distance):
    kept = []
    dropped = {}
    for index in allowed:
        if not kept:
            kept.append(index)
            continue
        if descriptor_distance(measures[index], measures[kept[-1]]) < distance:
            if measures[index]["sharpness"] > measures[kept[-1]]["sharpness"]:
                dropped[kept[-1]] = "near_duplicate"
                kept[-1] = index
            else:
                dropped[index] = "near_duplicate"
        else:
            kept.append(index)
    return kept, dropped


def _passes(measures, settings, use_soft_filters, distance):
    reasons, median = _quality_reasons(
        measures, settings["blur_ratio"], settings["blur_floor"], settings["ghost_min"],
        settings["motion_anisotropy"], use_soft_filters)
    allowed = [index for index in range(len(measures)) if index not in reasons]
    kept, dropped = _deduplicate(allowed, measures, distance)
    reasons.update(dropped)
    return kept, reasons, median


def choose(measures, settings=None):
    if not measures:
        raise FrameSelectError("没有可评分的画面。")
    settings = {**DEFAULTS, **(settings or {})}
    target = settings["target_frames"]
    minimum = settings["min_frames"]
    kept, reasons, median = _passes(measures, settings, True, settings["duplicate_distance"])
    relaxed = False
    if len(kept) < minimum:
        relaxed = True
        kept, reasons, median = _passes(
            measures, {**settings, "blur_ratio": settings["blur_ratio"] * 0.55},
            False, settings["duplicate_distance"] * 0.5)
    if len(kept) > target:
        capped = set(farthest(kept, measures, target))
        for index in kept:
            if index not in capped:
                reasons[index] = "redundant_view"
        kept = [index for index in kept if index in capped]
    if len(kept) < minimum:
        summary = _reason_counts(reasons)
        detail = "、".join(f"{name} {count}" for name, count in summary.items()) or "无"
        raise FrameSelectError(
            f"清晰且主体完整的画面只有 {len(kept)} 张，低于 {minimum} 张。剔除：{detail}。"
            "请放慢拍摄、让家具完整入镜，并避免运动模糊。")
    few_shot = farthest(kept, measures, min(settings["few_shot_frames"], len(kept)))
    return {
        "selected": kept,
        "reasons": reasons,
        "rejected_counts": _reason_counts(reasons),
        "relaxed": relaxed,
        "sharpness_median": median,
        "few_shot": few_shot,
    }


def _reason_counts(reasons):
    counts = {}
    for reason in reasons.values():
        counts[reason] = counts.get(reason, 0) + 1
    return counts


def load_measures(pgm_paths):
    measures = []
    for path in pgm_paths:
        width, height, pixels = read_pgm(path)
        measures.append(measure(pixels, width, height))
    return measures


def _round(value):
    return round(float(value), 4)


def selection_report(source_names, measures, decision, output_names):
    frames = []
    for index, source in enumerate(source_names):
        item = measures[index]
        frames.append({
            "source": source,
            "output": output_names.get(index),
            "reason": decision["reasons"].get(index),
            "sharpness": _round(item["sharpness"]),
            "anisotropy": _round(item["anisotropy"]),
            "ghost": _round(item["ghost"]),
            "partial": int(item["partial"]),
        })
    few_shot = [output_names[index] for index in decision["few_shot"]]
    return {
        "mode": "quality",
        "candidate_count": len(source_names),
        "selected_count": len(decision["selected"]),
        "rejected_counts": decision["rejected_counts"],
        "relaxed": decision["relaxed"],
        "sharpness_median": _round(decision["sharpness_median"]),
        "few_shot_frames": few_shot,
        "frames": frames,
    }


def uniform_indices(count, target):
    if count <= target:
        return list(range(count))
    if target <= 1:
        return [0]
    return sorted({round(index * (count - 1) / (target - 1)) for index in range(target)})


def write_pgm_sequence(ffmpeg, jpeg_dir, pgm_dir, width):
    pgm_dir.mkdir(parents=True, exist_ok=True)
    command = [ffmpeg, "-hide_banner", "-nostdin", "-n", "-start_number", "1",
               "-i", str(Path(jpeg_dir) / "frame_%04d.jpg"),
               "-vf", f"scale={width}:-2,format=gray",
               str(Path(pgm_dir) / "frame_%04d.pgm")]
    subprocess.run(command, check=True, capture_output=True, text=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="从已抽出的画面里筛掉模糊、重影、半截主体和过近视角")
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--ffmpeg", default=shutil.which("ffmpeg") or "ffmpeg")
    parser.add_argument("--target", type=int, default=DEFAULTS["target_frames"])
    parser.add_argument("--minimum", type=int, default=DEFAULTS["min_frames"])
    args = parser.parse_args(argv)
    sources = sorted(args.input.glob("frame_*.jpg"))
    if not sources:
        sources = sorted(args.input.glob("frame-*.jpg"))
    if len(sources) < args.minimum:
        raise FrameSelectError(f"输入画面不足 {args.minimum} 张：{args.input}")
    staging = args.output.parent / (args.output.name + "-candidates")
    if staging.exists():
        raise FrameSelectError(f"临时目录已存在：{staging}")
    staging.mkdir(parents=True)
    try:
        for index, source in enumerate(sources, start=1):
            shutil.copy2(source, staging / f"frame_{index:04d}.jpg")
        thumbs = staging / "thumbs"
        try:
            write_pgm_sequence(args.ffmpeg, staging, thumbs, DEFAULTS["thumbnail_width"])
        except (OSError, subprocess.CalledProcessError) as exc:
            raise FrameSelectError(f"无法生成缩略图：{exc}") from exc
        pgms = sorted(thumbs.glob("frame_*.pgm"))
        measures = load_measures(pgms)
        decision = choose(measures, {"target_frames": args.target, "min_frames": args.minimum})
        if args.output.exists():
            raise FrameSelectError(f"输出目录已存在：{args.output}")
        args.output.mkdir(parents=True)
        output_names = {}
        for number, index in enumerate(decision["selected"], start=1):
            name = f"frame_{number:04d}.jpg"
            shutil.copy2(staging / f"frame_{index + 1:04d}.jpg", args.output / name)
            output_names[index] = name
        report = selection_report([path.name for path in sources], measures, decision, output_names)
        (args.output.parent / "frame_selection.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    print(json.dumps({
        "selected_count": len(decision["selected"]),
        "rejected_counts": decision["rejected_counts"],
        "output": str(args.output),
    }, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except FrameSelectError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        raise SystemExit(1)
