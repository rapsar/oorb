"""Reconstruct flashes from two accepted-detection CSVs and their source movies.

Run `python reconstruct.py --help` from the oorb-py project for the CLI options.
The source videos supply frame counts, dimensions and FPS without decoding frames.
"""

import argparse
import csv
import json
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

import numpy as np

from calibrate_space import (DEFAULT_PERSISTENT_WINDOWS, DEFAULT_POSE_THRESHOLD_DEG, PERSISTENT_CELL_DEG,
                             PERSISTENT_WINDOW_S, estimate_pose, persistent_locations, pose_inliers)
from calibrate_time import DEFAULT_COUNT_TRANSFORM, calibrate_counts
from panorama import POLE_FRACTION, analysis_frame_bounds, usable_rows
from stereo_geometry import StereoPose, singleton_indices
from triangulate import MatchOptions, reconstruct
from utils import xy2alpha


@dataclass(frozen=True)
class VideoMetadata:
    frames: int
    fps: float
    width: int
    height: int


@dataclass(frozen=True)
class Detections:
    frames: np.ndarray
    timestamps: np.ndarray
    xy: np.ndarray
    scores: np.ndarray


def video_metadata(path):
    import cv2

    video = cv2.VideoCapture(str(path), cv2.CAP_FFMPEG)
    try:
        if not video.isOpened():
            raise ValueError(f'Could not open source movie {path}')
        video.set(cv2.CAP_PROP_ORIENTATION_AUTO, 0)
        meta = VideoMetadata(int(video.get(cv2.CAP_PROP_FRAME_COUNT)), video.get(cv2.CAP_PROP_FPS),
                             int(video.get(cv2.CAP_PROP_FRAME_WIDTH)), int(video.get(cv2.CAP_PROP_FRAME_HEIGHT)))
    finally:
        video.release()
    if min(meta.frames, meta.width, meta.height) <= 0 or not np.isfinite(meta.fps) or meta.fps <= 0:
        raise ValueError(f'Incomplete video metadata for {path}')
    return meta


DETECTION_FIELDS = ('frame', 'timestamp_s', 'x_px', 'y_px', 'cnn_score')


def read_detections(path, video):
    with path.open(newline='', encoding='utf-8') as file:
        reader = csv.DictReader(file)
        if not set(DETECTION_FIELDS).issubset(reader.fieldnames or ()):
            raise ValueError(f'Missing accepted-detection columns in {path}')
        try:
            rows = np.array([[float(row[field]) for field in DETECTION_FIELDS] for row in reader]).reshape(-1, 5)
        except (TypeError, ValueError) as exc:
            raise ValueError(f'Invalid detection number in {path} on line {reader.line_num}') from exc
    if not np.isfinite(rows).all():
        raise ValueError(f'Nonfinite detection value in {path}')
    frame, timestamp, x, y, score = rows.T
    if (np.any((frame < 0) | (frame >= video.frames) | (frame != np.floor(frame)))
            or np.any((x < 0) | (x >= video.width) | (y < 0) | (y >= video.height))
            or np.any((score < 0) | (score > 1))):
        raise ValueError(f'Detection frame, pixel, or score outside its valid range in {path}')
    if np.any(np.abs(timestamp * video.fps - frame) > 0.25):
        raise ValueError(f'Timestamps in {path} do not agree with the fixed-rate source movie')
    return Detections(frame.astype(int), timestamp, rows[:, 2:4], score)


def calibrate_and_reconstruct(first, second, video1, video2, *, options=MatchOptions(), baseline_m=None,
                              max_offset=None, pose_threshold_deg=DEFAULT_POSE_THRESHOLD_DEG, pose_trials=20_000,
                              persistent_windows=DEFAULT_PERSISTENT_WINDOWS, sync_count_transform=DEFAULT_COUNT_TRANSFORM,
                              skip_initial_s=0., skip_final_s=0.):
    if not np.isclose(video1.fps, video2.fps, rtol=0, atol=1e-5):
        raise ValueError('A constant frame offset requires matching source frame rates')
    if baseline_m is not None and (not np.isfinite(baseline_m) or baseline_m <= 0):
        raise ValueError('The baseline must be a finite positive distance in meters')
    (first_frame1, stop_frame1), (first_frame2, stop_frame2) = (
        analysis_frame_bounds(video.frames, video.fps, skip_initial_s, skip_final_s) for video in (video1, video2)
    )
    if min(stop_frame1 - first_frame1, stop_frame2 - first_frame2) < 8:
        raise ValueError('At least eight frames must remain in both movies after trimming')
    start = perf_counter()
    retained1 = (first.frames >= first_frame1) & (first.frames < stop_frame1)
    retained2 = (second.frames >= first_frame2) & (second.frames < stop_frame2)
    interior1 = np.flatnonzero(retained1 & usable_rows(first.xy[:, 1], video1.height))
    interior2 = np.flatnonzero(retained2 & usable_rows(second.xy[:, 1], video2.height))
    counts1 = np.bincount(first.frames[interior1] - first_frame1, minlength=stop_frame1 - first_frame1)
    counts2 = np.bincount(second.frames[interior2] - first_frame2, minlength=stop_frame2 - first_frame2)
    time = calibrate_counts(counts1, counts2, max_offset=max_offset, count_transform=sync_count_transform)
    offset = time.offset_frames + first_frame1 - first_frame2

    def spatial_indices(detections, video, interior):
        persistent = persistent_locations(detections.frames[interior], detections.xy[interior], video.width,
                                          video.height, video.fps, persistent_windows)
        return interior[~persistent]

    keep1 = spatial_indices(first, video1, interior1)
    keep2 = spatial_indices(second, video2, interior2)
    f1, f2 = first.frames[keep1], second.frames[keep2]
    clean1 = xy2alpha(first.xy[keep1], video1.width, video1.height)
    clean2 = xy2alpha(second.xy[keep2], video2.width, video2.height)
    i, j = singleton_indices(f1, f2, offset)
    a, b = clean1[i], clean2[j]

    # Hold out blocks of contiguous frames so a multi-frame flash cannot be
    # in both sets except at a block boundary. One block in five is withheld.
    periods = max(1, round(10 * video1.fps))
    held = ((f1[i] - first_frame1) // periods) % 5 == 4
    if min(np.count_nonzero(held), np.count_nonzero(~held)) < 8:
        held = np.zeros(len(i), dtype=bool)
    fit = estimate_pose(a[~held], b[~held], threshold_deg=pose_threshold_deg, trials=pose_trials)
    held_inlier, held_errors = pose_inliers(fit.pose, a[held], b[held], pose_threshold_deg)
    pose = StereoPose(fit.pose.rotation, fit.pose.center * (1.0 if baseline_m is None else baseline_m))
    clean = reconstruct(f1, f2, clean1, clean2, offset, pose, options)
    result = replace(clean, indices1=keep1[clean.indices1], indices2=keep2[clean.indices2])

    report = {
        'camera1': asdict(video1), 'camera2': asdict(video2),
        'analysis_first_frames': [first_frame1, first_frame2],
        'analysis_stop_frames': [stop_frame1, stop_frame2],
        'temporal': {**asdict(time), 'offset_frames': offset, 'offset_seconds': offset / video1.fps,
                     'window_offsets': [value + first_frame1 - first_frame2 for value in time.window_offsets],
                     'convention': 'frame1 = frame2 + offset_frames'},
        'pole_exclusion': {'fraction_each_end': POLE_FRACTION,
                           'excluded_detections_camera1': int(retained1.sum()) - len(interior1),
                           'excluded_detections_camera2': int(retained2.sum()) - len(interior2)},
        'persistent_location_filter': {
            'min_occupied_windows': persistent_windows, 'window_s': PERSISTENT_WINDOW_S,
            'cell_degrees': PERSISTENT_CELL_DEG,
            'excluded_detections_camera1': len(interior1) - len(keep1),
            'excluded_detections_camera2': len(interior2) - len(keep2),
        },
        'spatial': {
            'rotation_camera1_to_camera2': pose.rotation.tolist(),
            'camera2_center_in_camera1': pose.center.tolist(),
            'essential_ray2_E_ray1': fit.pose.essential.tolist(),
            'baseline_m': baseline_m, 'units': 'meters' if baseline_m is not None else 'camera_baselines',
            'threshold_deg': pose_threshold_deg,
            'singleton_pairs': len(i),
            'fit_pairs': len(fit.inliers), 'fit_inliers': int(fit.inliers.sum()),
            'fit_inlier_median_epipolar_deg': _median(fit.errors_deg[fit.inliers]),
            'held_out_pairs': len(held_inlier), 'held_out_inliers': int(held_inlier.sum()),
            'held_out_inlier_median_epipolar_deg': _median(held_errors[held_inlier]),
        },
        'reconstruction': {
            'points': len(result.xyz), 'frames_with_points': len(np.unique(first.frames[result.indices1])),
            'median_epipolar_deg': _median(result.epipolar_deg), 'median_ray_gap': _median(result.ray_gap),
            'median_parallax_deg': _median(result.parallax_deg),
            'options': {key: value if np.isfinite(value) else None for key, value in asdict(options).items()},
        },
        'processing_seconds': perf_counter() - start,
    }
    return report, result


def _median(values):
    return float(np.median(values)) if len(values) else None


def write_outputs(output, report_path, report, result, first, second):
    fields = ('frame1', 'frame2', 'timestamp1_s', 'timestamp2_s', 'x', 'y', 'z', 'ray_gap', 'parallax_deg',
              'epipolar_deg', 'x1_px', 'y1_px', 'x2_px', 'y2_px', 'cnn_score1', 'cnn_score2')
    # Stage both files before publishing either so a failed write leaves the last run usable.
    with TemporaryDirectory(dir=output.parent) as csv_tmp, TemporaryDirectory(dir=report_path.parent) as json_tmp:
        pending_csv = Path(csv_tmp) / output.name
        pending_json = Path(json_tmp) / report_path.name
        with pending_csv.open('w', newline='', encoding='utf-8') as file:
            writer = csv.writer(file)
            writer.writerow(fields)
            for k, (i, j) in enumerate(zip(result.indices1, result.indices2, strict=True)):
                writer.writerow((first.frames[i], second.frames[j], first.timestamps[i], second.timestamps[j],
                                 *result.xyz[k], result.ray_gap[k], result.parallax_deg[k], result.epipolar_deg[k],
                                 *first.xy[i], *second.xy[j], first.scores[i], second.scores[j]))
        pending_json.write_text(json.dumps(report, indent=2, allow_nan=False) + '\n', encoding='utf-8')
        pending_csv.replace(output)
        pending_json.replace(report_path)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('detections1', type=Path, help='Accepted-detection CSV for camera 1')
    parser.add_argument('detections2', type=Path, help='Accepted-detection CSV for camera 2')
    parser.add_argument('--video1', required=True, type=Path, help='Camera 1 equirectangular movie')
    parser.add_argument('--video2', required=True, type=Path, help='Camera 2 equirectangular movie')
    parser.add_argument('--output', required=True, type=Path, help='Output CSV of matched 3D detections')
    parser.add_argument('--calibration', type=Path, help='Calibration JSON path (defaults to a sidecar of --output)')
    parser.add_argument('--baseline-m', type=float, help='Measured camera spacing for metric XYZ')
    parser.add_argument('--max-offset', type=int, help='Largest absolute offset to search, in frames')
    parser.add_argument('--skip-initial-s', type=float, default=0., help='initial seconds to exclude from synchronization and reconstruction')
    parser.add_argument('--skip-final-s', type=float, default=0.,
                        help='final seconds to exclude from synchronization and reconstruction')
    parser.add_argument('--sync-count-transform', choices=('log1p', 'raw'), default=DEFAULT_COUNT_TRANSFORM,
                        help='Count transform for temporal correlation (default: log1p)')
    parser.add_argument('--pose-threshold-deg', type=float, default=DEFAULT_POSE_THRESHOLD_DEG,
                        help='Pose inlier threshold')
    parser.add_argument('--pose-trials', type=int, default=20_000, help='Maximum RANSAC samples')
    parser.add_argument('--persistent-windows', type=int, default=DEFAULT_PERSISTENT_WINDOWS,
                        help='Suppress locations occupied in this many 10 s windows (0 disables)')
    defaults = MatchOptions()
    parser.add_argument('--match-threshold-deg', type=float, default=defaults.max_epipolar_deg,
                        help='Epipolar matching threshold')
    parser.add_argument('--min-parallax-deg', type=float, default=defaults.min_parallax_deg,
                        help='Reject poorly conditioned depth')
    parser.add_argument('--ambiguity-deg', type=float, default=defaults.ambiguity_deg,
                        help='Minimum gap between competing matches')
    parser.add_argument('--max-range', type=float, default=np.inf, help='Maximum range in output XYZ units')
    parser.add_argument('--max-ray-gap', type=float, default=np.inf, help='Maximum closest-ray separation in XYZ units')
    args = parser.parse_args()
    calibration = args.calibration or args.output.with_name(args.output.stem + '-calibration.json')
    inputs = {path.resolve() for path in (args.detections1, args.detections2, args.video1, args.video2)}
    outputs = {path.resolve() for path in (args.output, calibration)}
    if len(outputs) != 2 or inputs & outputs:
        parser.error('The output paths must be distinct from each other and all input paths')
    try:
        meta1, meta2 = video_metadata(args.video1), video_metadata(args.video2)
        first, second = read_detections(args.detections1, meta1), read_detections(args.detections2, meta2)
        options = MatchOptions(args.match_threshold_deg, args.min_parallax_deg, args.ambiguity_deg,
                               args.max_range, args.max_ray_gap)
        report, result = calibrate_and_reconstruct(first, second, meta1, meta2, options=options,
                                                   baseline_m=args.baseline_m, max_offset=args.max_offset,
                                                   pose_threshold_deg=args.pose_threshold_deg,
                                                   pose_trials=args.pose_trials,
                                                   persistent_windows=args.persistent_windows,
                                                   sync_count_transform=args.sync_count_transform,
                                                   skip_initial_s=args.skip_initial_s, skip_final_s=args.skip_final_s)
        write_outputs(args.output, calibration, report, result, first, second)
    except (OSError, ValueError, np.linalg.LinAlgError) as exc:
        parser.exit(1, f'{exc}\n')
    offset = report['temporal']['offset_frames']
    print(f'frame1 = frame2 {offset:+d}. Wrote {len(result.xyz):,} 3D detections to {args.output}')
    print(f'Saved calibration and match diagnostics to {calibration}')


if __name__ == '__main__':
    main()
