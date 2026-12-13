"""Synchronize fixed-rate recordings by correlating their flash counts."""

from dataclasses import dataclass

import numpy as np
from scipy import signal

from panorama import usable_rows


DEFAULT_COUNT_TRANSFORM = 'log1p'


@dataclass(frozen=True)
class TemporalCalibration:
    """Add offset_frames to a camera 2 frame to get its camera 1 frame."""

    offset_frames: int
    correlation: float
    overlap_frames: int
    window_offsets: tuple[int, ...]
    count_transform: str = DEFAULT_COUNT_TRANSFORM


def frame_overlap(n1, n2, offset):
    """Half-open interval of paired frames on camera 1's timeline."""
    return max(0, offset), min(n1, n2 + offset)


def cross_correlation(counts1, counts2, min_overlap):
    """Pearson correlation at each lag, normalized on that lag's overlap."""
    x, y = (np.asarray(counts, dtype=float) for counts in (counts1, counts2))
    lags = signal.correlation_lags(len(x), len(y))
    start, end = np.maximum(0, lags), np.minimum(len(x), len(y) + lags)
    keep = end - start >= min_overlap
    offsets, start, end = lags[keep], start[keep], end[keep]
    n = end - start

    def totals(values, start, end):
        cumulative = np.r_[0.0, np.cumsum(values)]
        sums = cumulative[end] - cumulative[start]
        squared = np.r_[0.0, np.cumsum(values**2)]
        return sums, squared[end] - squared[start] - sums**2 / n

    sum_x, var_x = totals(x, start, end)
    sum_y, var_y = totals(y, start - offsets, end - offsets)
    norm = np.sqrt(np.maximum(var_x, 0) * np.maximum(var_y, 0))
    cov = signal.correlate(x, y, method='fft')[keep] - sum_x * sum_y / n
    return offsets, np.divide(cov, norm, out=np.full_like(cov, np.nan), where=norm > 0)


def calibrate_counts(counts1, counts2, *, max_offset=None, n_windows=10, window_radius=45,
                     count_transform=DEFAULT_COUNT_TRANSFORM):
    """Find the global and local count-correlation peaks after compressing bursts."""
    x, y = (np.asarray(counts, dtype=float) for counts in (counts1, counts2))
    shortest = min(x.size, y.size)
    if shortest < 8 or any(v.ndim != 1 or not np.isfinite(v).all() or np.any(v < 0) for v in (x, y)):
        raise ValueError('Temporal calibration needs two finite, nonnegative count series with at least 8 frames')
    if n_windows < 0 or window_radius < 0 or (max_offset is not None and max_offset < 0):
        raise ValueError('Temporal calibration bounds must be nonnegative')
    if count_transform == 'log1p':
        x, y = np.log1p(x), np.log1p(y)
    elif count_transform != 'raw':
        raise ValueError(f'Unknown sync count transform: {count_transform}')
    lags, corr = cross_correlation(x, y, max(8, (shortest + 1) // 2))
    if max_offset is not None:
        keep = np.abs(lags) <= max_offset
        lags, corr = lags[keep], corr[keep]
    if not np.isfinite(corr).any() or np.nanmax(corr) <= 0:
        raise ValueError('No positive, finite flash-count correlation peak')
    peak = np.nanargmax(corr)
    offset = int(lags[peak])
    start, end = frame_overlap(len(x), len(y), offset)
    window_offsets = []
    radius = min(window_radius, (end - start) // 10)
    local_lags = np.arange(offset - radius, offset + radius + 1)
    if max_offset is not None:
        local_lags = local_lags[np.abs(local_lags) <= max_offset]
    first = max(0, int(local_lags[-1]))
    last = min(len(x), len(y) + int(local_lags[0]))
    edges = np.linspace(first, last, n_windows + 1, dtype=int)
    for left, right in zip(edges[:-1], edges[1:], strict=True):
        block = x[left:right]
        if len(block) < 8 or np.ptp(block) == 0:
            continue
        # Each tested lag uses exactly the same camera 1 observations.
        shifted = y[left - local_lags[:, None] + np.arange(len(block))]
        shifted -= shifted.mean(axis=1, keepdims=True)
        centered = block - block.mean()
        norm = np.linalg.norm(shifted, axis=1) * np.linalg.norm(centered)
        scores = np.divide(shifted @ centered, norm, out=np.full(len(norm), np.nan), where=norm > 0)
        if np.isfinite(scores).any():
            window_offsets.append(int(local_lags[np.nanargmax(scores)]))
    return TemporalCalibration(offset, float(corr[peak]), end - start, tuple(window_offsets), count_transform)


def find_temporal_offset(n1, n2):
    return calibrate_counts(n1, n2, n_windows=0).offset_frames


def find_offset_chunked(n1, n2, n_chunks=10):
    result = calibrate_counts(n1, n2, n_windows=n_chunks)
    return result.offset_frames, list(result.window_offsets)


def calibrate(orb):
    """Store the shared offset convention in an existing Orbit instance."""
    height = orb.config.video.frame_height
    counts = []
    for points in (orb.xyt1, orb.xyt2):
        counts.append(np.bincount(points[usable_rows(points[:, 1], height), 2].astype(int),
                                  minlength=int(points[:, 2].max()) + 1) if len(points) else np.empty(0))
    result = calibrate_counts(*counts)
    orb.config.calibration.offset = result.offset_frames
    orb.config.calibration.offsets = list(result.window_offsets)
    return orb
