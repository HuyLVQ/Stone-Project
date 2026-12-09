"""Run the Weight_v2/test.py pipeline on finalized session recordings."""
from dataclasses import dataclass
import json
import math
from pathlib import Path
import sys

import cv2
import numpy as np
import pandas as pd
from ultralytics import YOLO

# Allow both direct script execution and package execution from the repo root.
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from Weight_v2.utils import utils as pipeline


def _recording_segments(recording):
    path = Path(recording).resolve()
    if path.suffix.lower() != ".json":
        return [(path, None, None)], 0, False

    manifest = json.loads(path.read_text(encoding="utf-8-sig"))
    if manifest.get("Version") != 1:
        raise ValueError("Unsupported recording manifest version")
    if manifest.get("Error"):
        raise ValueError("Recording could not finalize: " + manifest["Error"])
    segments = []
    previous_offset = -1
    for segment in manifest.get("Segments", []):
        video = Path(segment["Path"])
        if not video.is_absolute():
            video = path.parent / video
        expected = int(segment["Frames"])
        if expected < 0:
            raise ValueError("Negative expected frame count")
        offsets = segment.get("CaptureOffsetsMicroseconds")
        if offsets is not None:
            if not isinstance(offsets, list) or len(offsets) != expected:
                raise ValueError("Capture timestamps do not match frame count: {}".format(video))
            for offset in offsets:
                if type(offset) is not int or offset < 0 or offset < previous_offset:
                    raise ValueError("Invalid capture timestamp order: {}".format(video))
                previous_offset = offset
        segments.append((video, expected, offsets))
    if not segments:
        raise ValueError("Recording contains no finalized segments")
    if any(offsets is not None for _, _, offsets in segments) and any(
            offsets is None for _, _, offsets in segments):
        raise ValueError("Recording has capture timestamps for only some segments")
    dropped = sum(int(manifest.get(key, 0)) for key in
                  ("Dropped", "CaptureFailures", "FailedFrames"))
    return segments, dropped, True


def _weight_feature_row(result):
    """Build one XGBoost row exactly like test.py's per-frame CSV row."""
    row = {}
    for rock in pipeline.ROCK_TYPES:
        row[f"count_{rock}"] = 0
        row[f"area_cm2_{rock}"] = 0.0
        row[f"perimeter_cm_{rock}"] = 0.0
    if result.masks is not None:
        for contour_xy in result.masks.xy:
            contour = np.asarray(contour_xy, dtype=np.float32)
            dimensions = pipeline.get_contour_dimensions(contour, pipeline.PIXEL2CM_WEIGHT)
            if dimensions is None:
                continue
            rock = pipeline.classify_rock_for_weight(*dimensions)
            if rock not in pipeline.ROCK_TYPES:
                continue
            row[f"count_{rock}"] += 1
            row[f"area_cm2_{rock}"] += float(cv2.contourArea(contour)) / (pipeline.PIXEL2CM_WEIGHT ** 2)
            row[f"perimeter_cm_{rock}"] += float(cv2.arcLength(contour, True)) / pipeline.PIXEL2CM_WEIGHT
    return [row[column] for column in pipeline.FEATURE_COLUMNS]


def _count_detections(result):
    """Classify the retained masks once for both session counts and overlays."""
    if result.masks is None:
        return []
    contours = result.masks.xy
    indices = range(len(contours))
    if len(contours) > 1:
        indices = pipeline._keep_count_masks(result.masks.data.cpu().numpy())

    detections = []
    for index in indices:
        contour = pipeline._refine_count_contour(result.orig_img, contours[index])
        dimensions = pipeline.get_contour_dimensions(contour, pipeline.PIXEL2CM_COUNT)
        if dimensions is None:
            continue
        rock = pipeline.classify_count_contour(dimensions, contour)
        if rock in pipeline.ROCK_TYPES:
            detections.append((index, contour, rock))
    return detections


def _visualize_counts(detections, original, merged_outlines=()):
    drawn = original.copy()
    pipeline._draw_merged_outlines(drawn, merged_outlines)
    for index, contour, rock in detections:
        polygon = np.rint(contour).astype(np.int32)
        color = pipeline.COUNT_COLORS[rock]
        cv2.polylines(drawn, [polygon], True, color, 1, cv2.LINE_AA)
        x, y, _, _ = cv2.boundingRect(polygon)
        label = f"{index} - {rock}"
        font = cv2.FONT_HERSHEY_SIMPLEX
        (width, height), baseline = cv2.getTextSize(label, font, 0.5, 1)
        x = max(0, min(x, drawn.shape[1] - width - 3))
        y = min(drawn.shape[0] - baseline, max(height + 2, y - 2))
        cv2.rectangle(drawn, (x, y-height-2), (x+width+2, y+baseline), (20, 20, 20), -1)
        cv2.putText(drawn, label, (x+1, y), font, 0.5, color, 1, cv2.LINE_AA)
    return drawn


@dataclass
class _CountFrame:
    position: int
    interval: int
    fps: float
    image: np.ndarray
    name: str
    objects: list
    ids: dict
    merged_outlines: list


def analyze_recording(recording, model=None, capture_factory=cv2.VideoCapture):
    """Sample test.py intervals and return count plus summed per-frame XGBoost weight."""
    if not callable(getattr(pipeline, "classify_count_contour", None)):
        raise RuntimeError(f"Please update utils_v2.py at {pipeline.__file__}")
    if not callable(getattr(pipeline, "_match_frame_edges", None)):
        raise RuntimeError(f"Missing _match_frame_edges in {pipeline.__file__}")
    segments, dropped, trusted = _recording_segments(recording)
    recording_path = Path(recording).resolve()
    image_directory = recording_path.parent / "inference_images"
    try:
        image_directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"[WARN] Cannot create image directory {image_directory}: {exc}", file=sys.stderr)
        image_directory = None
    model = model or YOLO(str(pipeline.YOLO_MODEL_PATH))
    counts = {rock: 0 for rock in pipeline.ROCK_TYPES}
    sampled_expected = processed = skipped = 0
    frame_features = []
    known = True
    # Frame position on the session timeline, so split recordings sample like
    # one continuous video in test.py.
    timeline_start = 0
    unopened = []

    pending = None

    def finish_count(sample):
        for _, rock in sample.objects:
            counts[rock] += 1
        if image_directory is None:
            return
        try:
            labels = [(sample.ids[id(poly)], poly, rock) for poly, rock in sample.objects]
            rendered = _visualize_counts(labels, sample.image, sample.merged_outlines)
            image_path = image_directory / sample.name
            if not cv2.imwrite(str(image_path), rendered):
                raise RuntimeError(f"Could not save inference image: {image_path}")
        except Exception as exc:
            print(f"[WARN] Annotation failed for {sample.name}: {exc}", file=sys.stderr)

    def process_frame(frame_index, frame, path, segment_number):
        nonlocal pending, processed, skipped
        try:
            # Match test.py: count with YOLO defaults, then independently run
            # the weight feature pipeline with its configured confidence.
            count_results = list(model(frame, verbose=False))
            if len(count_results) != 1:
                raise RuntimeError("Count inference returned an unexpected number of results")
            detections = _count_detections(count_results[0])

            weight_results = list(model(frame, conf=pipeline.YOLO_CONF_WEIGHT, verbose=False))
            if len(weight_results) != 1:
                raise RuntimeError("Weight inference returned an unexpected number of results")
            weight_result = weight_results[0]
            weight_row = _weight_feature_row(weight_result)
        except Exception as exc:
            skipped += 1
            print("[WARN] Skipped sampled frame {} in {}: {}".format(frame_index, path, exc),
                  file=sys.stderr)
            return

        name = f"{recording_path.stem}_part{segment_number:04d}_frame{frame_index:08d}.jpg"
        current = _CountFrame(
            timeline_start + frame_index, interval, fps, frame, name,
            [(poly, rock) for _, poly, rock in detections],
            {id(poly): index for index, poly, _ in detections},
            [],
        )
        if pending is not None:
            if (current.position - pending.position == interval
                    and pending.interval == interval and math.isclose(pending.fps, fps)
                    and pending.image.shape == frame.shape):
                merged = pipeline._match_frame_edges(pending.objects, current.objects, frame.shape,
                                                     current.merged_outlines)
                if merged:
                    print(f"[COUNT] {pending.name} -> {name}: merged={merged}", file=sys.stderr)
            finish_count(pending)
        pending = current
        frame_features.append(weight_row)
        processed += 1

    for segment_number, (path, physical_expected, _offsets) in enumerate(segments, start=1):
        capture = capture_factory(str(path))
        if not capture.isOpened():
            capture.release()
            if physical_expected is None:
                raise RuntimeError("Could not open recording: " + str(path))
            # Without the segment's FPS its sample positions are unknown.
            known = False
            unopened.append(str(path))
            print("[WARN] Could not open segment: {}".format(path), file=sys.stderr)
            timeline_start += physical_expected
            continue
        frame_index = 0
        try:
            # Match test.py's video_to_frame(): one frame every
            # round(fps * VIDEO_CUT_TIME) decoded frames.
            fps = capture.get(cv2.CAP_PROP_FPS)
            if not math.isfinite(fps) or fps <= 0:
                raise ValueError("FPS is invalid for recording: {}".format(path))
            interval = max(1, round(fps * pipeline.VIDEO_CUT_TIME))
            if physical_expected is None:
                known = False
                reported = capture.get(cv2.CAP_PROP_FRAME_COUNT)
                physical_expected = int(reported) if math.isfinite(reported) and reported > 0 else None
            if physical_expected is not None:
                sampled_expected += sum(1 for i in range(physical_expected)
                                        if (timeline_start + i) % interval == 0)

            consecutive_failures = 0
            while physical_expected is None or frame_index < physical_expected:
                should_sample = (timeline_start + frame_index) % interval == 0
                ok, frame = capture.read()
                if not ok:
                    if physical_expected is None:
                        break
                    if should_sample:
                        skipped += 1
                    frame_index += 1
                    consecutive_failures += 1
                    if consecutive_failures >= 30:
                        break
                    if not capture.set(cv2.CAP_PROP_POS_FRAMES, frame_index):
                        break
                    continue
                consecutive_failures = 0
                current = frame_index
                frame_index += 1
                if not should_sample:
                    continue
                try:
                    # test.py persists sampled images as JPEG before inference.
                    encoded_ok, encoded = cv2.imencode(".jpg", frame)
                    if not encoded_ok:
                        raise RuntimeError("Could not encode sampled frame as JPEG")
                    sampled_frame = cv2.imdecode(encoded, cv2.IMREAD_COLOR)
                    if sampled_frame is None:
                        raise RuntimeError("Could not decode sampled JPEG frame")
                    process_frame(current, sampled_frame, path, segment_number)
                except Exception as exc:
                    skipped += 1
                    print("[WARN] Skipped sampled frame {} in {}: {}".format(current, path, exc),
                          file=sys.stderr)
        finally:
            capture.release()
            timeline_start += physical_expected if physical_expected is not None else frame_index

    if pending is not None:
        finish_count(pending)

    if processed == 0:
        if unopened:
            raise RuntimeError("No sampled frames could be processed; could not open segment(s): "
                               + ", ".join(unopened))
        raise RuntimeError("No sampled frames could be processed")
    if trusted and known:
        # Account for sample positions after a damaged tail or failed seek.
        skipped = sampled_expected - processed
    prediction = float(pipeline.predict_xgboost(
        pd.DataFrame(frame_features, columns=pipeline.FEATURE_COLUMNS)))
    if not math.isfinite(prediction):
        raise ValueError("XGBoost returned a non-finite weight")
    complete = trusted and known and processed == sampled_expected and not skipped and not dropped
    fields = [("frames", processed), ("expected", sampled_expected), ("skipped", skipped),
              ("dropped", dropped), ("complete", int(complete)), ("known", int(trusted and known))]
    fields.extend((name, counts[rock]) for name, rock in zip(("MiSang", "1x2", "2x4", "4x6"),
                                                               pipeline.ROCK_TYPES))
    # Legacy session storage has four weight columns. Only column 1 is populated by test.py's XGBoost.
    fields.extend((("weight1", prediction), ("weight2", 0), ("weight3", 0), ("weight4", 0)))
    return "VIDEO_RESULT|" + "|".join("{}={}".format(key, value) for key, value in fields)


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("recording")
    args = parser.parse_args()
    print(analyze_recording(args.recording), flush=True)


if __name__ == "__main__":
    main()
