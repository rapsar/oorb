"""Match flash detections within synchronized frames and reconstruct 3D points."""

from dataclasses import dataclass

import numpy as np
from scipy.optimize import linear_sum_assignment

from calibrate_space import epipolar_errors_deg, orbit_calibration_detections
from panorama import usable_rows
from stereo_geometry import StereoPose, closest_ray_ranges
from utils import xy2alpha


@dataclass(frozen=True)
class MatchOptions:
    max_epipolar_deg: float = 0.25
    min_parallax_deg: float = 2.0
    ambiguity_deg: float = 0.03
    max_range: float = np.inf
    max_ray_gap: float = np.inf

    def __post_init__(self):
        if not (0 < self.max_epipolar_deg < 90 and 0 < self.min_parallax_deg < 90
                and 0 <= self.ambiguity_deg < self.max_epipolar_deg
                and self.max_range > 0 and self.max_ray_gap > 0):
            raise ValueError('Invalid match angle, ambiguity, range or ray gap threshold')


@dataclass(frozen=True)
class Reconstruction:
    indices1: np.ndarray
    indices2: np.ndarray
    xyz: np.ndarray
    ray_gap: np.ndarray
    parallax_deg: np.ndarray
    epipolar_deg: np.ndarray


def _ambiguous(cost, margin):
    if cost.shape[1] < 2 or margin == 0:
        return np.zeros(cost.shape[0], dtype=bool)
    best = np.partition(cost, 1, axis=1)[:, :2]
    return np.isfinite(best[:, 1]) & (best[:, 1] < best[:, 0] + margin)


def _match_frame(a, b, pose, options):
    b_world = b @ pose.rotation
    rays1, rays2 = a[:, None, :], b_world[None, :, :]
    s, t, sin_squared = closest_ray_ranges(rays1, rays2, pose.center)
    difference = s[..., None] * rays1 - t[..., None] * rays2 - pose.center
    errors = epipolar_errors_deg(pose, a[:, None, :], b[None, :, :])
    valid = ((s > 0) & (t > 0) & (s <= options.max_range) & (t <= options.max_range)
             & (sin_squared >= np.sin(np.radians(options.min_parallax_deg))**2)
             & (errors <= options.max_epipolar_deg)
             & (np.linalg.norm(difference, axis=-1) <= options.max_ray_gap))
    cost = np.where(valid, errors, np.inf)
    bad1, bad2 = _ambiguous(cost, options.ambiguity_deg), _ambiguous(cost.T, options.ambiguity_deg)
    cost[bad1, :] = np.inf
    cost[:, bad2] = np.inf
    if not np.isfinite(cost).any():
        return np.empty(0, dtype=int), np.empty(0, dtype=int)
    # Give each detection an unmatched option. Among admissible matches, maximize
    # the number of pairs first, then minimize their total angular error.
    unmatched = np.full((len(a), len(a)), (len(a) + 1) * options.max_epipolar_deg)
    i, j = linear_sum_assignment(np.column_stack((cost, unmatched)))
    real = j < len(b)
    return i[real], j[real]


def match_detections(frames1, frames2, ray1, ray2, offset, pose, options=MatchOptions()):
    """Return one-to-one indices into the two original detection arrays."""
    def grouped(frames):
        order = np.argsort(frames, kind='stable')
        unique, starts = np.unique(frames[order], return_index=True)
        return unique, np.r_[starts, len(order)], order

    f1, starts1, order1 = grouped(frames1)
    f2, starts2, order2 = grouped(frames2)
    _, common1, common2 = np.intersect1d(f1, f2 + offset, assume_unique=True, return_indices=True)
    matched1, matched2 = [], []
    for index1, index2 in zip(common1, common2, strict=True):
        rows1 = order1[starts1[index1]:starts1[index1 + 1]]
        rows2 = order2[starts2[index2]:starts2[index2 + 1]]
        i, j = _match_frame(ray1[rows1], ray2[rows2], pose, options)
        matched1.extend(rows1[i])
        matched2.extend(rows2[j])
    return np.array(matched1, dtype=int), np.array(matched2, dtype=int)


def triangulate_pairs(ray1, ray2, pose):
    """Return closest-ray midpoints, their separation, and acute ray angle."""
    b = ray2 @ pose.rotation
    s, t, sin_squared = closest_ray_ranges(ray1, b, pose.center)
    p1, p2 = s[:, None] * ray1, t[:, None] * b + pose.center
    return (p1 + p2) / 2, np.linalg.norm(p1 - p2, axis=1), np.degrees(np.arcsin(np.sqrt(sin_squared)))


def reconstruct(frames1, frames2, ray1, ray2, offset, pose, options=MatchOptions()):
    i, j = match_detections(frames1, frames2, ray1, ray2, offset, pose, options)
    xyz, gap, parallax = triangulate_pairs(ray1[i], ray2[j], pose)
    errors = epipolar_errors_deg(pose, ray1[i], ray2[j])
    return Reconstruction(i, j, xyz, gap, parallax, errors)


def match_alpha_points(alpha1, alpha2, stereo360_params, d_threshold=0.1):
    pose = StereoPose(stereo360_params['R'], stereo360_params['t'].ravel())
    i, j = _match_frame(alpha1[:, :3], alpha2[:, :3], pose, MatchOptions(max_ray_gap=d_threshold))
    return alpha1[i], alpha2[j]


def match_points(xyt1, xyt2, frame_width, frame_height, stereo360_params, dist_thresh):
    """Compatibility wrapper for already-synchronized Orbit detections."""
    pose = StereoPose(stereo360_params['R'], stereo360_params['t'].ravel())
    good1, good2 = (np.flatnonzero(usable_rows(points[:, 1], frame_height)) for points in (xyt1, xyt2))
    a = xy2alpha(xyt1[good1], frame_width, frame_height)
    b = xy2alpha(xyt2[good2], frame_width, frame_height)
    i, j = match_detections(xyt1[good1, 2], xyt2[good2, 2], a, b, 0, pose, MatchOptions(max_ray_gap=dist_thresh))
    return np.column_stack((a[i], good1[i])), np.column_stack((b[j], good2[j]))


def triangulate360(matched_alpha1, matched_alpha2, stereo360_params):
    pose = StereoPose(stereo360_params['R'], stereo360_params['t'].ravel())
    xyz, gap, _ = triangulate_pairs(matched_alpha1[:, :3], matched_alpha2[:, :3], pose)
    return xyz, gap


def add_xyzt(orb):
    """Populate the existing Orbit [x, y, z, frame, streak, trajectory, seconds] array."""
    xyt1, xyt2 = (orbit_calibration_detections(orb, camera) for camera in (1, 2))
    video = orb.config.video
    a = xy2alpha(xyt1, video.frame_width, video.frame_height)
    b = xy2alpha(xyt2, video.frame_width, video.frame_height)
    cfg = orb.config.calibration
    params = cfg.stereo360_parameters
    pose = StereoPose(params['R'], params['t'].ravel())
    options = MatchOptions(max_range=orb.config.triangulation.max_triangulation_distance_m)
    result = reconstruct(xyt1[:, 2], xyt2[:, 2], a, b, cfg.offset, pose, options)
    frame = xyt1[result.indices1, 2]
    orb.xyzt = np.column_stack((result.xyz, frame, np.zeros((len(frame), 2)), frame / video.frame_rate))
    orb.flags['triangulated'] = True
    return orb
