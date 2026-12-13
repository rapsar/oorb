
# =============================================================================
# config.py - Configuration management
# =============================================================================

from dataclasses import dataclass
import numpy as np
from typing import Optional
import cv2

@dataclass
class WorldConfig:
    """World coordinate system parameters"""
    camera_separation_m: float = 1.0
    camera_height_m: float = 0.6

@dataclass
class VideoConfig:
    """Video properties (added once video_path is passes)"""
    video_path1: Optional[str] = None
    video_path2: Optional[str] = None
    frame_rate: Optional[float] = None
    frame_width: Optional[int]   = None
    frame_height: Optional[int]  = None

@dataclass
class TrackingConfig:
    """Flash detection parameters"""
    background_window_sec: float = 2.0
    binary_threshold: float = 0.1
    blur_radius: float = 0.0
    cnn_threshold: float = 0.98
    cnn_model_path: Optional[str] = None #str = "models/firefly_classifier.h5"

@dataclass
class CleaningConfig:
    """Detection cleaning parameters"""
    method: str = "none"  # "none", "nmax", "bins", "area"
    max_flashes_per_frame: int = 30
    spatial_bin_threshold: float = 0.001
    area_outlier_factor: float = 4.0
    buffer_start_sec: float = 60.0
    buffer_end_sec: float = 60.0

@dataclass
class CalibrationConfig:
    """Camera calibration parameters"""
    method: str = "fundamental_matrix"  # or "optimization"
    match_distance_threshold: float = 0.2
    fundamental_matrix_method: str = "RANSAC"
    persistent_windows: int = 8  # 0 disables suppression of repeatedly occupied image locations

@dataclass
class TriangulationConfig:
    """3D reconstruction parameters"""
    max_triangulation_distance_m: float = 20.0

@dataclass
class TrajectoryConfig:
    """Trajectory linking parameters"""
    streak_link_radius_m: float = 0.3
    trajectory_link_radius_m: float = 1.0
    trajectory_min_gap_sec: float = 0.0
    trajectory_max_gap_sec: float = 1.0

@dataclass
class Config:
    """Master configuration container"""
    world: WorldConfig = None
    video: VideoConfig = None
    tracking: TrackingConfig = None
    cleaning: CleaningConfig = None
    calibration: CalibrationConfig = None
    triangulation: TriangulationConfig = None
    trajectory: TrajectoryConfig = None

    def __post_init__(self):
        """Initialize sub-configs if not provided"""
        if self.world is None:
            self.world = WorldConfig()
        if self.video is None:
            self.video = VideoConfig()
        if self.tracking is None:
            self.tracking = TrackingConfig()
        if self.cleaning is None:
            self.cleaning = CleaningConfig()
        if self.calibration is None:
            self.calibration = CalibrationConfig()
        if self.triangulation is None:
            self.triangulation = TriangulationConfig()
        if self.trajectory is None:
            self.trajectory = TrajectoryConfig()

        # Calculate derived parameters
        # self._update_derived_params()

    def _update_derived_params(self):
        """Calculate frame-based parameters from time-based ones"""
        fr = self.video.frame_rate

        # Add derived parameters to tracking
        self.tracking.background_window_frames = int(self.tracking.background_window_sec * fr)

        # Add derived parameters to cleaning
        self.cleaning.buffer_start_frames = int(self.cleaning.buffer_start_sec * fr)
        self.cleaning.buffer_end_frames = int(self.cleaning.buffer_end_sec * fr)

        # Add derived parameters to trajectory
        self.trajectory.min_gap_frames = int(self.trajectory.trajectory_min_gap_sec * fr)
        self.trajectory.max_gap_frames = int(self.trajectory.trajectory_max_gap_sec * fr)

        # Add frame conversion
        self.video.frame_to_second = 1.0 / fr

    def load_video_metadata(self, video_path: str):
        """
        Load video properties (frame_rate, frame_width, frame_height) from the given video file.
        Falls back to defaults if metadata cannot be read.
        """
        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            fps = 29.97
            width = self.video.frame_width or 0
            height = self.video.frame_height or 0
        else:
            fps = cap.get(cv2.CAP_PROP_FPS) or 29.97
            width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) or (self.video.frame_width or 0)
            height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or (self.video.frame_height or 0)
            cap.release()
        self.video.frame_rate = fps
        self.video.frame_width = width
        self.video.frame_height = height
        # Recompute derived parameters now that metadata is set
        self._update_derived_params()
