"""Pixel bounds for analysis of stitched equirectangular frames."""

POLE_FRACTION = 0.10


def usable_rows(y, height):
    """A scalar or vector mask that excludes the polar bands."""
    return (y >= POLE_FRACTION * height) & (y < (1 - POLE_FRACTION) * height)
