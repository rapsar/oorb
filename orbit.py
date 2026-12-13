# =============================================================================
# orbit.py - Core data container
# =============================================================================

import numpy as np
from pathlib import Path
from datetime import datetime
import matplotlib.pyplot as plt
from mpl_toolkits.mplot3d import Axes3D
from config import Config

class Orbit:
    """Core data container for firefly tracking pipeline"""

    def __init__(self, config: Config = None):
        self.config = config or Config()

        # Processing flags
        self.flags = {
            'tracked': False,
            'cleaned': False,
            'calibrated': False,
            'triangulated': False,
            'trajectorized': False
        }

        # Data arrays
        # xyt format: [x, y, frame, is_good, is_calibration, match_id]
        self.xyt1 = np.empty((0, 6), dtype=np.float32)  # Camera 1
        self.xyt2 = np.empty((0, 6), dtype=np.float32)  # Camera 2

        # xyzt format: [x, y, z, frame, streak_id, trajectory_id, time_sec]
        self.xyzt = np.empty((0, 7), dtype=np.float32)  # 3D points

        # Results and metadata
        self.results = {}
        self.video_paths = {}

    def load_videos(self, video1_path: str, video2_path: str):
        """Set video file paths"""
        self.video_paths = {
            'camera1': Path(video1_path),
            'camera2': Path(video2_path)
        }

    def get_good_points(self, camera: int) -> np.ndarray:
        """Get valid detections for specified camera (1 or 2)"""
        data = self.xyt1 if camera == 1 else self.xyt2
        if data.ndim == 1 and not data.size:
            return data.reshape(0, 3)
        if data.shape[1] == 3:
            return data
        return data[data[:, 3].astype(bool)]

    def get_time_series(self, camera: int, use_all: bool = False) -> np.ndarray:
        """Get flash count per frame time series"""
        if use_all:
            data = self.xyt1 if camera == 1 else self.xyt2
        else:
            data = self.get_good_points(camera)

        if len(data) == 0:
            return np.array([])

        frames = data[:, 2].astype(int)
        return np.bincount(frames, minlength=np.max(frames) + 1)

    def reset_from_stage(self, stage: str):
        """Reset processing flags from specified stage onwards"""
        stage_order = ['tracked', 'cleaned', 'calibrated', 'triangulated', 'trajectorized']

        if stage not in stage_order:
            raise ValueError(f"Unknown stage: {stage}")

        reset_from_idx = stage_order.index(stage)
        for i in range(reset_from_idx, len(stage_order)):
            self.flags[stage_order[i]] = False

        # Clear data for later stages
        if reset_from_idx <= 2:  # Reset from calibrated or earlier
            self.xyzt = np.empty((0, 7), dtype=np.float32)

    def plot_detections(self, camera: int, use_all: bool = False):
        """Plot detection count time series for specified camera"""
        n = self.get_time_series(camera, use_all)
        frames = np.arange(len(n))
        plt.plot(frames, n, marker=None, linestyle='-')
        plt.title(f'Camera {camera} Detection Time Series')
        plt.xlabel('Frame')
        plt.ylabel('n')
        plt.show()

    def plot_3d(self):
        """Plot 3D trajectories"""
        if len(self.xyzt) == 0:
            print("No 3D points to plot")
            return

        fig = plt.figure(figsize=(12, 8))
        ax = fig.add_subplot(111, projection='3d')

        scatter = ax.scatter(self.xyzt[:, 0], self.xyzt[:, 1], self.xyzt[:, 2],
                           c=self.xyzt[:, 3], s=10, cmap='viridis')

        ax.set_xlabel('X (m)')
        ax.set_ylabel('Y (m)')
        ax.set_zlabel('Z (m)')
        ax.set_title('3D Firefly Trajectories')

        # Set reasonable limits
        for dim in range(3):
            center = np.mean(self.xyzt[:, dim])
            span = max(5, np.std(self.xyzt[:, dim]) * 3)
            ax.set_xlim([center - span, center + span])

        plt.colorbar(scatter, label='Frame')
        plt.show()

    def save_csv(self, filename: str = None):
        """Save trajectory data to CSV"""
        if filename is None:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            filename = f"trajectories_{timestamp}.csv"

        header = "x_m,y_m,z_m,frame,streak_id,trajectory_id,time_sec"
        np.savetxt(filename, self.xyzt, delimiter=',', header=header, comments='')
        print(f"Saved {len(self.xyzt)} points to {filename}")

    def summary(self):
        """Print processing summary"""
        print(f"\n=== Orbit Summary ===")
        print(f"Processing flags: {self.flags}")
        print(f"Camera 1 detections: {len(self.xyt1)} ({np.sum(self.xyt1[:, 3])} good)")
        print(f"Camera 2 detections: {len(self.xyt2)} ({np.sum(self.xyt2[:, 3])} good)")
        print(f"3D points: {len(self.xyzt)}")

        if len(self.xyzt) > 0:
            n_streaks = len(np.unique(self.xyzt[:, 4]))
            n_trajectories = len(np.unique(self.xyzt[:, 5]))
            print(f"Streaks: {n_streaks}, Trajectories: {n_trajectories}")
