"""Geometry for a pair of central, equirectangular cameras."""

from dataclasses import dataclass

import numpy as np


def skew(vector):
    x, y, z = vector
    return np.array([[0, -z, y], [z, 0, -x], [-y, x, 0]])


@dataclass(frozen=True)
class StereoPose:
    """Rotation maps camera 1 vectors to camera 2. Center is in camera 1 units."""

    rotation: np.ndarray
    center: np.ndarray

    @property
    def essential(self):
        """E in ray2.T @ E @ ray1 = 0."""
        return skew(-self.rotation @ self.center) @ self.rotation


def epipolar_sines(essential, ray1, ray2):
    """Signed sine of each ray's angle to its corresponding epipolar plane."""
    normal1, normal2 = ray2 @ essential, ray1 @ essential.T
    numerator = np.sum(ray2 * normal2, axis=-1)
    d1, d2 = np.linalg.norm(normal1, axis=-1), np.linalg.norm(normal2, axis=-1)
    return (numerator / np.maximum(d1, 1e-12), numerator / np.maximum(d2, 1e-12))


def closest_ray_ranges(ray1, ray2_in_1, center):
    """Signed ranges to the closest points on two supporting lines."""
    cosine = np.clip(np.sum(ray1 * ray2_in_1, axis=-1), -1, 1)
    sin_squared = np.maximum(0, 1 - cosine**2)
    denominator = np.where(sin_squared > 1e-12, sin_squared, np.nan)
    first, second = ray1 @ center, ray2_in_1 @ center
    return (first - cosine * second) / denominator, (cosine * first - second) / denominator, sin_squared


def singleton_indices(frames1, frames2, offset):
    """Pair frames with exactly one accepted detection in each view."""
    def singles(frames):
        values, first, counts = np.unique(frames, return_index=True, return_counts=True)
        return values[counts == 1], first[counts == 1]

    f1, i1 = singles(frames1)
    f2, i2 = singles(frames2)
    _, idx1, idx2 = np.intersect1d(f1, f2 + offset, assume_unique=True, return_indices=True)
    return i1[idx1], i2[idx2]
