"""Pixel and frame bounds for analysis of stitched equirectangular video."""

import math

POLE_FRACTION = 0.10


def usable_rows(y, height):
    """A scalar or vector mask that excludes the polar bands."""
    return (y >= POLE_FRACTION * height) & (y < (1 - POLE_FRACTION) * height)


def analysis_frame_bounds(frames, fps, skip_initial_s, skip_final_s):
    """Return the half-open range of retained source frames."""
    if any(not math.isfinite(seconds) or seconds < 0 for seconds in (skip_initial_s, skip_final_s)):
        raise ValueError('Start and end cuts must be finite and nonnegative')
    duration = frames / fps
    first = math.ceil(min(skip_initial_s, duration) * fps)
    stop = frames - math.ceil(min(skip_final_s, duration) * fps)
    return first, stop
