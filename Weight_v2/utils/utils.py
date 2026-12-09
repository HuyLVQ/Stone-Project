"""Utilities for rock video processing.

Pipeline A:
    Video -> sampled frames -> YOLO segmentation -> GrabCut -> size classification -> cumulative counts.

Pipeline B (frame-level mass estimation):
    Each sampled frame -> YOLO segmentation -> 12 frame-level features
    -> XGBoost predicts that frame's mass -> sum frame predictions.

Important:
    The XGBoost model used by Pipeline B must be trained on frame-level
    feature rows with matching frame-level mass labels. A model trained on
    one aggregated row per complete video is not compatible with this
    frame-level inference pipeline.
"""

from __future__ import annotations

import csv
import re
from functools import lru_cache
from pathlib import Path
from typing import Optional

import cv2
import joblib
import numpy as np
import pandas as pd
from ultralytics import YOLO


# ============================================================
# 1. CONFIGURATION
# ============================================================

ROOT_DIR = Path(__file__).resolve().parent.parent
MODEL_DIR = ROOT_DIR / "model"
DATA_DIR = ROOT_DIR / "data_csv"
VIDEO_DIR = ROOT_DIR / "video3"

YOLO_MODEL_PATH = MODEL_DIR / "YOLO" / "best260807.pt"

# IMPORTANT: this must be a model trained on one row per frame,
# not one aggregated row per entire video. The filename is kept as xgboost_v3.pkl
# to match the existing project path; verify its training granularity.
XGBOOST_MODEL_PATH = MODEL_DIR / "XGBoost" / "xgboost_v3.pkl"

VIDEO_CUT_TIME = 0.8 #0.84  # seconds
PIXEL2CM_COUNT = 12.4
# Chỉ áp dụng cho luồng đếm. Khoảng xét diện tích là [24, 32) mm.
COUNT_TRANSITION_MIN_MM = 22.0
COUNT_TRANSITION_MAX_MM = 32.0
COUNT_AREA_THRESHOLD_CM2 = 8.0
PIXEL2CM_WEIGHT = 14.8
YOLO_CONF_WEIGHT = 0.10

SUPPORTED_VIDEO_FORMATS = {".avi", ".mp4", ".mov", ".mkv"}
ROCK_TYPES = ("mi_sang", "1x2", "2x4", "4x6")

# The order must exactly match the feature order used to train XGBoost.
FEATURE_COLUMNS = [
    "count_mi_sang",
    "count_1x2",
    "count_2x4",
    "count_4x6",
    "area_cm2_mi_sang",
    "area_cm2_1x2",
    "area_cm2_2x4",
    "area_cm2_4x6",
    "perimeter_cm_mi_sang",
    "perimeter_cm_1x2",
    "perimeter_cm_2x4",
    "perimeter_cm_4x6",
]

FRAME_CSV_COLUMNS = [
    "folder_name",
    "frame_index",
    "timestamp_sec",
    "actual_video_weight_kg",
    *FEATURE_COLUMNS,
]

# ============================================================
# 2. VIDEO STATE
# ============================================================

video_path: str = ""
base_name: str = ""
folder_name: str = ""
actual_weight: float = 0.0

data_folder = Path()
csv_path = Path()
frame_interval_seconds = VIDEO_CUT_TIME

# Backward-compatible names used by some older scripts.
video_cut_time = VIDEO_CUT_TIME
pixel2cm = PIXEL2CM_WEIGHT
model_path = YOLO_MODEL_PATH


# ============================================================
# 3. VIDEO PATH AND METADATA
# ============================================================


def resolve_video_path(new_path: str | Path) -> Path:
    path = Path(new_path).expanduser()
    if path.is_absolute():
        candidates = [path]
    else:
        candidates = [ROOT_DIR / path, VIDEO_DIR / path, Path.cwd() / path]

    for candidate in candidates:
        if candidate.is_file():
            resolved = candidate.resolve()
            if resolved.suffix.lower() not in SUPPORTED_VIDEO_FORMATS:
                raise ValueError(
                    f"Định dạng video không được hỗ trợ: {resolved.suffix}"
                )
            return resolved

    raise FileNotFoundError(f"Không tìm thấy video: {new_path}")


def extract_actual_weight(path: str | Path | None = None) -> float:
    """Extract video total mass from names such as '27.6kg.avi'."""
    if path is None:
        return 0.0
    match = re.search(
        r"(\d+(?:[.,]\d+)?)\s*kg",
        Path(path).stem,
        flags=re.IGNORECASE,
    )
    return float(match.group(1).replace(",", ".")) if match else 0.0


def set_video_path(new_path: str | Path) -> Path:
    """Set the active video and its output directory."""
    global video_path, base_name, folder_name, actual_weight
    global data_folder, csv_path

    resolved = resolve_video_path(new_path)
    video_path = str(resolved)
    base_name = resolved.name
    folder_name = resolved.stem.replace(",", ".")
    actual_weight = extract_actual_weight(resolved)

    data_folder = DATA_DIR / folder_name
    csv_path = data_folder / f"Data_Weights_{folder_name}.csv"
    return resolved


# ============================================================
# 4. VIDEO TO FRAMES
# ============================================================


def video_to_frame() -> Path:
    """Extract one frame every VIDEO_CUT_TIME seconds."""
    global frame_interval_seconds

    if not video_path:
        raise RuntimeError("Chưa thiết lập video. Hãy gọi set_video_path() trước.")
    if VIDEO_CUT_TIME <= 0:
        raise ValueError("VIDEO_CUT_TIME phải lớn hơn 0.")

    data_folder.mkdir(parents=True, exist_ok=True)
    for old_frame in data_folder.glob("frame_*.jpg"):
        old_frame.unlink()

    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        cap.release()
        raise RuntimeError(f"Không thể mở video: {video_path}")

    fps = float(cap.get(cv2.CAP_PROP_FPS))
    if not np.isfinite(fps) or fps <= 0:
        cap.release()
        raise ValueError(f"FPS không hợp lệ: {fps}")

    interval_frames = max(1, round(fps * VIDEO_CUT_TIME))
    frame_interval_seconds = interval_frames / fps

    print(f"Video: {Path(video_path).name}")
    print(f"FPS: {fps:.2f}")
    print(f"Chu kỳ trích xuất thực tế: {frame_interval_seconds:.3f} giây")
    print("Đang trích xuất frame...")

    frame_count = 0
    saved_count = 0
    try:
        while True:
            ret, frame = cap.read()
            if not ret:
                break

            if frame_count % interval_frames == 0:
                out_path = data_folder / f"frame_{saved_count:04d}.jpg"
                if not cv2.imwrite(str(out_path), frame):
                    raise RuntimeError(f"Không thể lưu frame: {out_path}")
                saved_count += 1
            frame_count += 1
    finally:
        cap.release()

    if saved_count == 0:
        raise RuntimeError("Không trích xuất được frame nào.")

    print(f"Đã lưu {saved_count} frame vào: {data_folder}")
    return data_folder


# ============================================================
# 5. ROCK SIZE CLASSIFICATION AND CONTOUR FEATURES
# ============================================================


def _get_shorter_side_mm(length_cm: float, width_cm: float) -> Optional[float]:
    """Return the shorter physical side in mm; reject invalid dimensions."""
    if (
        not np.isfinite(length_cm)
        or not np.isfinite(width_cm)
        or length_cm < 0
        or width_cm < 0
    ):
        return None

    return min(length_cm, width_cm) * 10.0


def classify_rock_for_weight(length_cm: float, width_cm: float) -> Optional[str]:
    """Classify rocks for the mass-estimation feature pipeline.

    Weight thresholds: <10 mm, <20 mm, <50 mm, and >=50 mm.
    """
    shorter_side_mm = _get_shorter_side_mm(length_cm, width_cm)
    if shorter_side_mm is None:
        return None

    if shorter_side_mm < 10:
        return "mi_sang"
    if shorter_side_mm < 20:
        return "1x2"
    if shorter_side_mm < 50:
        return "2x4"
    return "4x6"


def classify_rock_for_count(
    length_cm: float, width_cm: float, area_cm2: Optional[float] = None
) -> Optional[str]:
    """Dùng diện tích trong vùng chuyển tiếp. Giữ ngưỡng 28 mm cho mã cũ thiếu diện tích."""
    side = _get_shorter_side_mm(length_cm, width_cm)
    if side is None:
        return None
    if side < 5:
        return "mi_sang"
    if side < COUNT_TRANSITION_MIN_MM:
        return "1x2"
    if side < COUNT_TRANSITION_MAX_MM:
        if area_cm2 is None or not np.isfinite(area_cm2) or area_cm2 <= 0:
            return "1x2" if side < 28 else "2x4"
        return "1x2" if area_cm2 < COUNT_AREA_THRESHOLD_CM2 else "2x4"
    if side < 53:
        return "2x4"
    return "4x6"


def classify_count_contour(dimensions, contour, second_piece=None):
    """Dùng chung cho video và phiên ghi. Chỉ đo diện tích khi cần."""
    side = min(dimensions) * 10.0
    area_cm2 = None
    if COUNT_TRANSITION_MIN_MM <= side < COUNT_TRANSITION_MAX_MM:
        area_px = cv2.contourArea(np.ascontiguousarray(contour, dtype=np.float32))
        if second_piece is not None:
            # Đo riêng từng mảnh để tránh tạo cạnh giả nối hai contour.
            area_px += cv2.contourArea(np.ascontiguousarray(second_piece, dtype=np.float32))
        area_cm2 = area_px / (PIXEL2CM_COUNT ** 2)
    return classify_rock_for_count(*dimensions, area_cm2=area_cm2)


def classify_rock(length_cm: float, width_cm: float) -> Optional[str]:
    """Backward-compatible alias; defaults to the weight classification rule."""
    return classify_rock_for_weight(length_cm, width_cm)


def get_contour_dimensions(contour: np.ndarray, pixel_per_cm: float):
    """Return (length_cm, width_cm) from a segmentation contour."""
    if pixel_per_cm <= 0:
        raise ValueError("Tỉ lệ pixel/cm phải lớn hơn 0.")

    contour = np.asarray(contour, dtype=np.float32)
    if contour.ndim != 2 or len(contour) < 3 or not np.isfinite(contour).all():
        return None

    _, dimensions, _ = cv2.minAreaRect(contour)
    width_px, height_px = dimensions
    if width_px <= 0 or height_px <= 0:
        return None

    return max(width_px, height_px) / pixel_per_cm, min(width_px, height_px) / pixel_per_cm


def _empty_frame_features() -> dict[str, float]:
    """Initialize the 12 features for one individual frame."""
    features: dict[str, float] = {}
    for rock in ROCK_TYPES:
        features[f"count_{rock}"] = 0
    for rock in ROCK_TYPES:
        features[f"area_cm2_{rock}"] = 0.0
    for rock in ROCK_TYPES:
        features[f"perimeter_cm_{rock}"] = 0.0
    return features


def _get_frame_paths() -> list[Path]:
    if not video_path:
        raise RuntimeError("Chưa thiết lập video. Hãy gọi set_video_path() trước.")
    if not data_folder.is_dir():
        raise FileNotFoundError(
            f"Không tìm thấy thư mục frame: {data_folder}. Hãy gọi video_to_frame() trước."
        )

    paths = sorted(data_folder.glob("frame_*.jpg"))
    if not paths:
        raise FileNotFoundError(f"Không tìm thấy frame trong {data_folder}.")
    return paths


# ============================================================
# 6. MODEL LOADING
# ============================================================


@lru_cache(maxsize=1)
def _load_yolo_model():
    if not YOLO_MODEL_PATH.is_file():
        raise FileNotFoundError(f"Không tìm thấy YOLO model: {YOLO_MODEL_PATH}")
    return YOLO(str(YOLO_MODEL_PATH))


@lru_cache(maxsize=1)
def _load_xgboost_model():
    if not XGBOOST_MODEL_PATH.is_file():
        raise FileNotFoundError(
            "Không tìm thấy model XGBoost cấp frame: "
            f"{XGBOOST_MODEL_PATH}\n"
            "Hãy trỏ XGBOOST_MODEL_PATH tới model đã được huấn luyện bằng "
            "đặc trưng từng frame và nhãn khối lượng tương ứng từng frame."
        )
    return joblib.load(XGBOOST_MODEL_PATH)


# ============================================================
# 7. PIPELINE A: COUNT DETECTIONS ACROSS FRAMES
# ============================================================


# Bề rộng dải hiệu chỉnh (pixel trên frame gốc), chỉ dùng cho luồng đếm.
COUNT_INNER_PX = 8
COUNT_OUTER_PX = 3


def _refine_count_contour(frame: np.ndarray, contour: np.ndarray) -> np.ndarray:
    """Tinh chỉnh một viên trong ROI. Giữ contour YOLO nếu thiếu mẫu tin cậy."""
    points = np.asarray(contour, dtype=np.float32)
    if points.ndim != 2 or points.shape[1] != 2 or len(points) < 3:
        return contour
    if not np.isfinite(points).all():
        return contour
    polygon = np.rint(points).astype(np.int32)
    x, y, w, h = cv2.boundingRect(polygon)
    pad = COUNT_OUTER_PX + 10
    x0, y0 = max(0, x - pad), max(0, y - pad)
    x1 = min(frame.shape[1], x + w + pad)
    y1 = min(frame.shape[0], y + h + pad)
    if x0 >= x1 or y0 >= y1:
        return contour

    roi = frame[y0:y1, x0:x1]
    mask = np.zeros(roi.shape[:2], dtype=np.uint8)
    offset = np.array([x0, y0], dtype=np.int32)
    cv2.fillPoly(mask, [polygon - offset], 1)

    # Với mi sàng, thu hẹp dải sửa để còn lõi đá làm mẫu cho GrabCut.
    depth = cv2.distanceTransform(mask, cv2.DIST_L2, 5)
    inner = min(COUNT_INNER_PX, max(1, int(depth.max() / 2)))
    core = depth > inner
    diameter = 2 * COUNT_OUTER_PX + 1
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (diameter, diameter))
    allowed = cv2.dilate(mask, kernel)
    if np.count_nonzero(core) < 5 or np.count_nonzero(allowed == 0) < 5:
        return contour

    seeds = np.full(mask.shape, cv2.GC_BGD, dtype=np.uint8)
    seeds[allowed > 0] = cv2.GC_PR_BGD
    seeds[mask > 0] = cv2.GC_PR_FGD
    seeds[core] = cv2.GC_FGD
    bg = np.zeros((1, 65), dtype=np.float64)
    fg = np.zeros_like(bg)
    try:
        cv2.grabCut(roi, seeds, None, bg, fg, 3, cv2.GC_INIT_WITH_MASK)
    except cv2.error:
        return contour

    stone = np.isin(seeds, (cv2.GC_FGD, cv2.GC_PR_FGD)).astype(np.uint8)
    _, labels = cv2.connectedComponents(stone)
    # Giữ vùng chứa nhiều pixel lõi nhất, loại các đốm rời ở ngoài viên.
    core_votes = np.bincount(labels[core])
    chosen = int(np.argmax(core_votes[1:])) + 1
    component = (labels == chosen).astype(np.uint8)
    outlines, _ = cv2.findContours(component, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not outlines or cv2.contourArea(outlines[0]) <= 0:
        return contour
    return outlines[0].reshape(-1, 2) + offset


COUNT_COLORS = {"mi_sang": (0, 220, 255), "1x2": (80, 225, 80),
                "2x4": (255, 180, 60), "4x6": (200, 100, 255)}


COUNT_MASK_OVERLAP = 0.75


def _keep_count_masks(bitmaps: np.ndarray) -> list[int]:
    """Return original instance indices after suppressing contained masks."""
    if len(bitmaps) < 2:
        return list(range(len(bitmaps)))

    # Use YOLO's binary masks at their native resolution (no upsampling).
    candidates = []
    for index, mask in enumerate(bitmaps):
        rows = np.flatnonzero(mask.any(axis=1))
        cols = np.flatnonzero(mask.any(axis=0))
        if not len(rows):
            continue
        x, right = int(cols[0]), int(cols[-1]) + 1
        y, bottom = int(rows[0]), int(rows[-1]) + 1
        area = np.count_nonzero(mask[y:bottom, x:right])
        candidates.append((area, index, x, y, right, bottom))

    # Stable sort keeps the earlier YOLO detection when areas are equal.
    kept = []
    for candidate in sorted(candidates, key=lambda item: -item[0]):
        area, index, x, y, right, bottom = candidate
        limit = COUNT_MASK_OVERLAP * area
        for _, other, ox, oy, oright, obottom in kept:
            left, top = max(x, ox), max(y, oy)
            end_x, end_y = min(right, oright), min(bottom, obottom)
            if left >= end_x or top >= end_y:
                continue
            if (end_x - left) * (end_y - top) <= limit:
                continue
            region = np.s_[top:end_y, left:end_x]
            intersection = np.count_nonzero(
                np.logical_and(bitmaps[index][region], bitmaps[other][region])
            )
            if intersection > limit:
                break
        else:
            kept.append(candidate)
    return sorted(item[1] for item in kept)


# Hướng chuyển động trên ảnh gốc. Chọn "down", "up", "right" hoặc "left".
# Chỉ dùng ghép mép khi băng tải đi gần đúng một chiều dài ảnh mỗi kỳ lấy mẫu.
COUNT_BELT_DIRECTION = "up"
COUNT_EDGE_PX = 1


def _edge_span(contour, axis, edge):
    near = contour[np.abs(contour[:, axis] - edge) <= COUNT_EDGE_PX, 1-axis]
    if len(near) < 2:
        return None
    return float(near.min()), float(near.max()) + 1


def _match_frame_edges(first, second, shape, merged_outlines=None):
    """Ghép hai mảnh duy nhất ở hai mép tương ứng của các ảnh liên tiếp."""
    direction = COUNT_BELT_DIRECTION
    if direction not in ("up", "down", "left", "right"):
        raise ValueError("COUNT_BELT_DIRECTION: up, down, left, right")
    axis = 1 if direction in ("up", "down") else 0
    size = shape[1-axis]
    forward = direction in ("down", "right")
    entry, exit_edge = (0, size-1) if forward else (size-1, 0)
    left = [(i, _edge_span(poly, axis, entry)) for i, (poly, _) in enumerate(first)]
    right = [(j, _edge_span(poly, axis, exit_edge)) for j, (poly, _) in enumerate(second)]
    pairs = []
    for i, span in left:
        if span is None:
            continue
        for j, other in right:
            if other is None:
                continue
            overlap = min(span[1], other[1]) - max(span[0], other[0])
            union = max(span[1], other[1]) - min(span[0], other[0])
            narrow = min(span[1] - span[0], other[1] - other[0])
            center_gap = abs(sum(span) - sum(other)) / 2
            close_centers = center_gap <= min(10.0, 0.30 * narrow)
            if overlap >= 0.20 * union or (
                close_centers and overlap >= 0.20 * narrow and narrow >= 0.20 * union
            ):
                pairs.append((i, j))
    # Một mảnh có nhiều ứng viên: giữ cách đếm ban đầu.
    from collections import Counter
    n_first = Counter(i for i, j in pairs)
    n_second = Counter(j for i, j in pairs)
    shift = np.zeros(2, np.float32)
    shift[axis] = size if forward else -size
    remove = set()
    for i, j in pairs:
        if n_first[i] != 1 or n_second[j] != 1:
            continue
        poly, _ = first[i]
        combined = np.vstack((poly + shift, second[j][0]))
        dims = get_contour_dimensions(combined, PIXEL2CM_COUNT)
        if dims is not None:
            first[i] = (poly, classify_count_contour(dims, poly, second[j][0]))
            if merged_outlines is not None:
                merged_outlines.append(second[j][0])
            remove.add(j)
    second[:] = [obj for j, obj in enumerate(second) if j not in remove]
    return len(remove)


def _draw_merged_outlines(canvas, polygons):
    """Mark second-frame fragments already counted in the preceding frame."""
    for poly in polygons:
        cv2.polylines(canvas, [np.rint(poly).astype(np.int32)], True,
                      (255, 255, 255), 1, cv2.LINE_AA)


def _sampled_count_frames(frame_paths, model):
    pending = None
    merged = 0
    for img_path in frame_paths:
        result = model(str(img_path), verbose=False)[0]
        objects = []
        if result.masks is not None:
            contours = result.masks.xy
            indices = range(len(contours))
            if len(contours) > 1:
                indices = _keep_count_masks(result.masks.data.cpu().numpy())
            for index in indices:
                poly = _refine_count_contour(result.orig_img, contours[index])
                dims = get_contour_dimensions(poly, PIXEL2CM_COUNT)
                if dims is not None:
                    objects.append((poly, classify_count_contour(dims, poly)))
        outlines = []
        current = (img_path, result.orig_img, objects, outlines)
        if pending is not None:
            old_path, old_frame, old_objects, _ = pending
            if (old_frame.shape == result.orig_img.shape and
                    int(img_path.stem.split("_")[-1]) == int(old_path.stem.split("_")[-1]) + 1):
                pair_count = _match_frame_edges(old_objects, objects, old_frame.shape, outlines)
                if pair_count:
                    print(f"\n{old_path.stem} -> {img_path.stem}: ghép {pair_count} cặp")
                merged += pair_count
            yield pending
        pending = current
    if pending is not None:
        yield pending
    print(f"\nSố cặp mảnh đá đã ghép giữa hai frame: {merged}")


def count_rocks() -> dict[str, int]:
    """Count detection occurrences across all sampled frames (not unique rocks)."""
    if PIXEL2CM_COUNT <= 0:
        raise ValueError("PIXEL2CM_COUNT phải lớn hơn 0.")

    frame_paths = _get_frame_paths()
    from tempfile import mkdtemp

    model = _load_yolo_model()
    output_root = data_folder / "ket_qua_phan_loai"
    output_root.mkdir(parents=True, exist_ok=True)
    output_dir = Path(mkdtemp(prefix="lan_chay_", dir=output_root))
    print(f"Thư mục ảnh phân loại: {output_dir}")
    counts = {rock: 0 for rock in ROCK_TYPES}

    print("\n========== PIPELINE A: ĐẾM ĐÁ ==========")
    print(f"Tỉ lệ đếm: {PIXEL2CM_COUNT} pixel/cm")

    samples = _sampled_count_frames(frame_paths, model)
    for frame_idx, (img_path, original, objects, outlines) in enumerate(samples, start=1):
        canvas = original.copy()
        _draw_merged_outlines(canvas, outlines)
        frame_counts = dict.fromkeys(ROCK_TYPES, 0)
        for refined, rock_type in objects:
            if rock_type not in counts:
                continue
            counts[rock_type] += 1
            frame_counts[rock_type] += 1
            polygon = np.rint(refined).astype(np.int32)
            color = COUNT_COLORS[rock_type]
            cv2.drawContours(canvas, [polygon], -1, color, 1, cv2.LINE_AA)
            x, y, _, _ = cv2.boundingRect(polygon)
            label = "Mi sang" if rock_type == "mi_sang" else rock_type
            font = cv2.FONT_HERSHEY_SIMPLEX
            (tw, th), baseline = cv2.getTextSize(label, font, 0.5, 1)
            x = max(0, min(x, canvas.shape[1] - tw - 3))
            y = min(canvas.shape[0] - baseline, max(th + 2, y - 3))
            cv2.rectangle(canvas, (x, y-th-2), (x+tw+2, y+baseline), (20, 20, 20), -1)
            cv2.putText(canvas, label, (x+1, y), font, 0.5, color, 1, cv2.LINE_AA)

        summary = "   ".join(f"{key}: {value}" for key, value in frame_counts.items())
        header = f"{img_path.stem}   |   {summary}"
        font = cv2.FONT_HERSHEY_SIMPLEX
        width = cv2.getTextSize(header, font, 0.55, 1)[0][0]
        preview = cv2.copyMakeBorder(canvas, 32, 0, 0, max(0, width+16-canvas.shape[1]),
                                     cv2.BORDER_CONSTANT, value=(20, 20, 20))
        cv2.putText(preview, header, (8, 22), font, 0.55, (255, 255, 255), 1, cv2.LINE_AA)
        out_path = output_dir / img_path.name
        ok, encoded = cv2.imencode(".jpg", preview, [cv2.IMWRITE_JPEG_QUALITY, 95])
        if not ok:
            raise RuntimeError(f"Không thể mã hóa ảnh phân loại: {out_path}")
        out_path.write_bytes(encoded.tobytes())

        print(
            f"\rĐang đếm đá: frame {frame_idx}/{len(frame_paths)}",
            end="",
            flush=True,
        )

    print("\n\n========== KẾT QUẢ ĐẾM ĐÁ ==========")
    for rock_type in ROCK_TYPES:
        print(f"Đá {rock_type}: {counts[rock_type]} lượt phát hiện")
    print(f"Tổng số lượt phát hiện: {sum(counts.values())}")
    return counts


# ============================================================
# 8. PIPELINE B: FRAME FEATURES -> ONE XGBOOST PREDICTION / FRAME
# ============================================================


def create_csv() -> Path:
    """Create one feature row per sampled frame (no object crops, no video sum)."""
    if PIXEL2CM_WEIGHT <= 0:
        raise ValueError("PIXEL2CM_WEIGHT phải lớn hơn 0.")

    frame_paths = _get_frame_paths()
    model = _load_yolo_model()
    rows: list[dict[str, object]] = []

    print("\n========== PIPELINE B: ĐẶC TRƯNG TỪNG FRAME ==========")
    print(f"Tỉ lệ khối lượng: {PIXEL2CM_WEIGHT} pixel/cm")
    print("Mỗi frame tạo một dòng CSV; không cộng feature giữa các frame.")

    for frame_idx, img_path in enumerate(frame_paths):
        frame_features = _empty_frame_features()
        results = model(str(img_path), conf=YOLO_CONF_WEIGHT, verbose=False)

        for result in results:
            if result.masks is None:
                continue

            for contour_xy in result.masks.xy:
                contour = np.asarray(contour_xy, dtype=np.float32)
                dims = get_contour_dimensions(contour, PIXEL2CM_WEIGHT)
                if dims is None:
                    continue

                rock_type = classify_rock_for_weight(*dims)
                if rock_type not in ROCK_TYPES:
                    continue

                frame_features[f"count_{rock_type}"] += 1
                frame_features[f"area_cm2_{rock_type}"] += (
                    float(cv2.contourArea(contour)) / (PIXEL2CM_WEIGHT ** 2)
                )
                frame_features[f"perimeter_cm_{rock_type}"] += (
                    float(cv2.arcLength(contour, True)) / PIXEL2CM_WEIGHT
                )

        # A row contains only detections from this frame.
        row: dict[str, object] = {
            "folder_name": folder_name,
            "frame_index": frame_idx + 1,
            "timestamp_sec": round(frame_idx * frame_interval_seconds, 4),
            # This is video-level metadata, NOT a frame-level training label.
            "actual_video_weight_kg": actual_weight,
        }
        for col in FEATURE_COLUMNS:
            value = frame_features[col]
            row[col] = int(value) if col.startswith("count_") else round(float(value), 6)
        rows.append(row)

        print(
            f"\rĐang trích xuất đặc trưng: frame {frame_idx + 1}/{len(frame_paths)}",
            end="",
            flush=True,
        )

    print()
    data_folder.mkdir(parents=True, exist_ok=True)
    frame_csv_path = data_folder / f"Data_Weights_{folder_name}_PerFrame.csv"
    pd.DataFrame(rows, columns=FRAME_CSV_COLUMNS).to_csv(
        frame_csv_path, index=False, encoding="utf-8-sig"
    )

    print(f"Đã lưu CSV đặc trưng từng frame: {frame_csv_path}")
    print(f"Số dòng đặc trưng: {len(rows)} (tương ứng {len(frame_paths)} frame)")
    return frame_csv_path


# ============================================================
# 9. PREPARE FRAME FEATURES
# ============================================================


def prepare_data(csv_file: str | Path) -> tuple[np.ndarray, np.ndarray]:
    """Read frame feature rows.

    Returns X and y_metadata for backward compatibility. y_metadata contains
    the video-level actual mass repeated in the CSV; it is NOT a valid
    frame-level target and must not be used to train a frame-level model.
    """
    csv_file = Path(csv_file)
    if not csv_file.is_file():
        raise FileNotFoundError(f"Không tìm thấy file CSV: {csv_file}")

    data = pd.read_csv(csv_file)
    missing = [col for col in FEATURE_COLUMNS if col not in data.columns]
    if missing:
        raise ValueError("CSV thiếu các cột: " + ", ".join(missing))
    if data.empty:
        raise ValueError("CSV không có dữ liệu frame.")

    X = data[FEATURE_COLUMNS].to_numpy(dtype=np.float64)
    if not np.isfinite(X).all():
        raise ValueError("Đặc trưng X chứa NaN hoặc vô cực.")

    if "actual_video_weight_kg" in data.columns:
        y_metadata = data["actual_video_weight_kg"].to_numpy(dtype=np.float64)
    elif "actual_weight" in data.columns:
        y_metadata = data["actual_weight"].to_numpy(dtype=np.float64)
    else:
        y_metadata = np.empty((0,), dtype=np.float64)

    return X, y_metadata


# ============================================================
# 10. FRAME-LEVEL XGBOOST INFERENCE AND VIDEO SUM
# ============================================================


def predict_frame_weights(csv_file: str | Path) -> tuple[pd.DataFrame, float]:
    """Predict one mass value for every frame, then sum all frame predictions.

    Empty frames (all 12 features are zero) are assigned 0 kg without querying
    XGBoost, avoiding a non-zero tree-model baseline for an empty frame.
    """
    csv_file = Path(csv_file)
    data = pd.read_csv(csv_file)
    missing = [col for col in FEATURE_COLUMNS if col not in data.columns]
    if missing:
        raise ValueError("CSV thiếu các cột: " + ", ".join(missing))
    if data.empty:
        raise ValueError("CSV không có frame để dự đoán.")

    X = data[FEATURE_COLUMNS].to_numpy(dtype=np.float64)
    if not np.isfinite(X).all():
        raise ValueError("Đặc trưng X chứa NaN hoặc vô cực.")

    model = _load_xgboost_model()
    predictions = np.zeros(len(data), dtype=np.float64)
    nonempty_mask = np.any(X != 0, axis=1)

    nonempty_indices = np.flatnonzero(nonempty_mask)
    print("\n========== XGBOOST: DỰ ĐOÁN TỪNG FRAME ==========")
    for step, row_idx in enumerate(nonempty_indices, start=1):
        frame_X = X[row_idx].reshape(1, -1)
        pred = np.asarray(model.predict(frame_X), dtype=np.float64).reshape(-1)
        if pred.size != 1 or not np.isfinite(pred[0]):
            raise RuntimeError(f"Dự đoán không hợp lệ tại frame {row_idx + 1}.")
        predictions[row_idx] = float(pred[0])
        print(
            f"\rĐang dự đoán: {step}/{len(nonempty_indices)} frame có đá",
            end="",
            flush=True,
        )
    print()

    output = data.copy()
    output["predicted_frame_weight_kg"] = predictions
    output["cumulative_weight_kg"] = np.cumsum(predictions)

    total_weight = float(predictions.sum())
    output_path = csv_file.parent / f"Weight_Predictions_{folder_name or csv_file.parent.name}.csv"
    output.to_csv(output_path, index=False, encoding="utf-8-sig")

    print("\n========== KẾT QUẢ DỰ ĐOÁN ==========")
    print(f"Số frame: {len(output)}")
    print(f"Tổng khối lượng dự đoán: {total_weight:.3f} kg")
    print(f"CSV dự đoán từng frame: {output_path}")

    return output, total_weight


def predict_xgboost(X_new: np.ndarray) -> float:
    """Compatibility wrapper: predict each row independently and sum outputs.

    Each row must represent one frame, not a cumulative aggregation of the
    entire video. For per-frame results, call predict_frame_weights(csv_file).
    """
    X_new = np.asarray(X_new, dtype=np.float64)
    if X_new.ndim == 1:
        X_new = X_new.reshape(1, -1)
    if X_new.ndim != 2:
        raise ValueError("X_new phải là mảng 1 hoặc 2 chiều.")
    if X_new.shape[0] == 0:
        raise ValueError("Không có frame để dự đoán.")
    if X_new.shape[1] != len(FEATURE_COLUMNS):
        raise ValueError(
            f"XGBoost cần {len(FEATURE_COLUMNS)} đặc trưng, "
            f"nhưng nhận được {X_new.shape[1]}."
        )
    if not np.isfinite(X_new).all():
        raise ValueError("X_new chứa NaN hoặc vô cực.")

    model = _load_xgboost_model()
    predictions = np.zeros(X_new.shape[0], dtype=np.float64)
    nonempty_mask = np.any(X_new != 0, axis=1)

    for row_idx in np.flatnonzero(nonempty_mask):
        pred = np.asarray(model.predict(X_new[row_idx].reshape(1, -1))).reshape(-1)
        if pred.size != 1 or not np.isfinite(pred[0]):
            raise RuntimeError(f"Dự đoán không hợp lệ tại mẫu {row_idx + 1}.")
        predictions[row_idx] = float(pred[0])

    return float(predictions.sum())
