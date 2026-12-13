"""Estimate a relative stereo pose from corresponding spherical viewing rays."""

from dataclasses import dataclass

import numpy as np
from scipy.optimize import least_squares
from scipy.spatial.transform import Rotation

from panorama import usable_rows
from stereo_geometry import StereoPose, closest_ray_ranges, epipolar_sines, singleton_indices
from utils import xy2alpha


PERSISTENT_CELL_DEG = 0.75
PERSISTENT_WINDOW_S = 10
DEFAULT_PERSISTENT_WINDOWS = 8
DEFAULT_POSE_THRESHOLD_DEG = 0.45


@dataclass(frozen=True)
class SpatialCalibration:
    pose: StereoPose
    inliers: np.ndarray
    errors_deg: np.ndarray


def persistent_locations(frames, xy, width, height, fps, min_windows=DEFAULT_PERSISTENT_WINDOWS):
    """Flag image locations that recur in many separate time windows."""
    if min_windows < 0:
        raise ValueError('The number of persistent windows must be nonnegative')
    bad = np.zeros(len(frames), dtype=bool)
    if min_windows == 0 or not len(bad):
        return bad
    columns, rows = round(360 / PERSISTENT_CELL_DEG), round(180 / PERSISTENT_CELL_DEG)
    x, y = xy[:, 0] * columns / width, xy[:, 1] * rows / height
    windows = frames.astype(int) // max(1, round(PERSISTENT_WINDOW_S * fps))
    # Half-cell shifts catch clusters straddling bin boundaries, including the panorama seam.
    for dx, dy in ((0, 0), (0.5, 0), (0, 0.5), (0.5, 0.5)):
        cell = ((x + dx) % columns).astype(int) + columns * (y + dy).astype(int)
        occupied = np.unique(np.column_stack((cell, windows)), axis=0)
        occupancy = np.bincount(occupied[:, 0])
        bad |= occupancy[cell] >= min_windows
    return bad


def orbit_calibration_detections(orb, camera):
    """Apply the same persistent-location filter to a legacy Orbit's good detections."""
    xyt = orb.get_good_points(camera)
    video = orb.config.video
    xyt = xyt[usable_rows(xyt[:, 1], video.frame_height)]
    bad = persistent_locations(xyt[:, 2], xyt[:, :2], video.frame_width, video.frame_height,
                               video.frame_rate, orb.config.calibration.persistent_windows)
    return xyt[~bad]


def extract_calibration_points(xyt1, xyt2, frame_width, frame_height):
    """Build paired singleton bearings from already time-aligned detections."""
    xyt1, xyt2 = (points[usable_rows(points[:, 1], frame_height)] for points in (xyt1, xyt2))
    i, j = singleton_indices(xyt1[:, 2], xyt2[:, 2], 0)
    return xy2alpha(xyt1[i], frame_width, frame_height), xy2alpha(xyt2[j], frame_width, frame_height)


def epipolar_errors_deg(pose, ray1, ray2):
    error1, error2 = epipolar_sines(pose.essential, ray1, ray2)
    return np.degrees(np.arcsin(np.clip(np.maximum(np.abs(error1), np.abs(error2)), 0, 1)))


def pose_inliers(pose, ray1, ray2, threshold_deg):
    ranges1, ranges2, _ = closest_ray_ranges(ray1, ray2 @ pose.rotation, pose.center)
    errors = epipolar_errors_deg(pose, ray1, ray2)
    return (ranges1 > 0) & (ranges2 > 0) & (errors <= threshold_deg), errors


def _essential_candidates(designs):
    # Eight equations for nine entries. Keep the right null vector of each sample.
    _, singular, vh = np.linalg.svd(designs, full_matrices=True)
    matrices = vh[singular[:, -1] > 1e-8 * singular[:, 0], -1].reshape(-1, 3, 3)
    u, _, vh = np.linalg.svd(matrices)
    return u[:, :, :2] @ vh[:, :2, :]


def _select_pose(essential, ray1, ray2):
    u, _, vh = np.linalg.svd(essential)
    if np.linalg.det(u) < 0:
        u[:, -1] *= -1
    if np.linalg.det(vh) < 0:
        vh[-1] *= -1
    w = np.array([[0., -1, 0], [1., 0, 0], [0., 0, 1]])
    choices = [StereoPose(rotation, -rotation.T @ (sign * u[:, 2]))
               for rotation in (u @ w @ vh, u @ w.T @ vh) for sign in (1, -1)]

    def positive_depths(pose):
        s, t, _ = closest_ray_ranges(ray1, ray2 @ pose.rotation, pose.center)
        return np.count_nonzero((s > 0) & (t > 0))

    return max(choices, key=positive_depths)


def _refine_pose(pose, ray1, ray2, threshold):
    # Two tangent-space parameters vary the baseline direction at unit length.
    axis = np.eye(3)[np.argmin(np.abs(pose.center))]
    side = np.cross(pose.center, axis)
    side /= np.linalg.norm(side)
    tangent = np.stack((side, np.cross(pose.center, side)))

    def from_delta(delta):
        center = pose.center + delta[3:] @ tangent
        rotation = Rotation.from_rotvec(delta[:3]).as_matrix() @ pose.rotation
        return StereoPose(rotation, center / np.linalg.norm(center))

    def residual(delta):
        return np.ravel(epipolar_sines(from_delta(delta).essential, ray1, ray2))

    fit = least_squares(residual, np.zeros(5), loss='soft_l1', f_scale=threshold / 2, max_nfev=80)
    return from_delta(fit.x) if fit.success else pose


def estimate_pose(ray1, ray2, *, threshold_deg=DEFAULT_POSE_THRESHOLD_DEG, trials=20_000, seed=0):
    """Spherical eight-point RANSAC, cheirality, and robust angular refinement."""
    a, b = (np.asarray(rays, dtype=float) for rays in (ray1, ray2))
    if a.shape != b.shape or a.ndim != 2 or a.shape[1] != 3 or len(a) < 8:
        raise ValueError('Spatial calibration needs at least eight paired 3D bearings')
    if not 0 < threshold_deg < 90 or trials < 1:
        raise ValueError('Spatial calibration needs a positive angular threshold and trial count')
    if any(not np.allclose(np.linalg.norm(rays, axis=1), 1) for rays in (a, b)):
        raise ValueError('Spatial calibration expects finite unit bearings')
    designs = (b[:, :, None] * a[:, None, :]).reshape(-1, 9)
    threshold = np.sin(np.radians(threshold_deg))
    rng = np.random.default_rng(seed)
    best_count, best_loss = 0, np.inf
    pose = None
    attempted, limit = 0, trials
    while attempted < limit:
        size = min(64, limit - attempted)
        indices = np.stack([rng.choice(len(a), 8, replace=False) for _ in range(size)])
        for essential in _essential_candidates(designs[indices]):
            errors = np.maximum.reduce(np.abs(epipolar_sines(essential, a, b)))
            mask = errors <= threshold
            if np.count_nonzero(mask) < max(8, best_count):
                continue
            candidate = _select_pose(essential, a[mask], b[mask])
            s, t, _ = closest_ray_ranges(a[mask], b[mask] @ candidate.rotation, candidate.center)
            valid = (s > 0) & (t > 0)
            count = np.count_nonzero(valid)
            loss = np.sum(errors[mask][valid] ** 2)
            if count >= 8 and (count > best_count or (count == best_count and loss < best_loss)):
                pose, best_count, best_loss = candidate, count, loss
                fraction = min(count / len(a), 0.9999)
                needed = np.ceil(np.log(0.001) / np.log1p(-fraction**8))
                limit = min(trials, max(256, int(needed)))
        attempted += size
    if pose is None:
        raise ValueError('No nondegenerate spherical pose with eight positive-depth inliers')

    mask, errors = pose_inliers(pose, a, b, threshold_deg)
    for _ in range(3):
        candidate = _refine_pose(pose, a[mask], b[mask], threshold)
        new_mask, new_errors = pose_inliers(candidate, a, b, threshold_deg)
        if np.count_nonzero(new_mask) < 8:
            break
        stable = np.array_equal(mask, new_mask)
        pose, mask, errors = candidate, new_mask, new_errors
        if stable:
            break
    if np.linalg.matrix_rank(designs[mask], tol=1e-6) < 8:
        raise ValueError('Pose inliers do not span enough distinct directions')
    return SpatialCalibration(pose, mask, errors)


def estimate_camera_stereo360_parameters(alpha1, alpha2, method='RANSAC'):
    """Return the legacy pose dictionary using the spherical solver."""
    pose = estimate_pose(alpha1, alpha2).pose
    return {'t': pose.center[:, None], 'R': pose.rotation, 'F': pose.essential.T,
            'Method': 'spherical RANSAC'}


def calibrate(orb):
    """Run spatial calibration on an existing Orbit after temporal calibration."""
    xyt1, xyt2 = (orbit_calibration_detections(orb, camera) for camera in (1, 2))
    xyt2[:, 2] += orb.config.calibration.offset
    video = orb.config.video
    a, b = extract_calibration_points(xyt1, xyt2, video.frame_width, video.frame_height)
    params = estimate_camera_stereo360_parameters(a, b)
    params['t'] = params['t'] * orb.config.world.camera_separation_m
    orb.config.calibration.stereo360_parameters = params
    orb.flags['calibrated'] = True
    return orb
