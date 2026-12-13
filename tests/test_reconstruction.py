import unittest

import numpy as np
from scipy.spatial.transform import Rotation

from calibrate_space import estimate_pose, persistent_locations
from calibrate_time import calibrate_counts
from panorama import usable_rows
from reconstruct import Detections, VideoMetadata, calibrate_and_reconstruct
from stereo_geometry import StereoPose, singleton_indices
from triangulate import reconstruct


def directions(values):
    return values / np.linalg.norm(values, axis=-1, keepdims=True)


class ReconstructionTests(unittest.TestCase):
    def test_pole_mask_uses_original_panorama_rows(self):
        rows = np.array([0., 191.9, 192., 960., 1727.9, 1728., 1919.])
        np.testing.assert_array_equal(usable_rows(rows, 1920), [False, False, True, True, True, False, False])

    def test_offset_sign_and_unequal_lengths(self):
        pulse_train = np.random.default_rng(17).poisson(.35, 700)
        for delay in (73, -73, 0):
            a = np.pad(pulse_train, (max(0, delay), 17))
            b = np.pad(pulse_train, (max(0, -delay), 94))
            result = calibrate_counts(a, b)
            self.assertEqual(result.offset_frames, delay)
            self.assertGreater(result.correlation, .99)
        with self.assertRaises(ValueError):
            calibrate_counts(np.zeros(100), np.zeros(100))

    def test_sync_downweights_unrelated_count_bursts_by_default(self):
        shared = np.random.default_rng(17).poisson(.35, 700)
        a, b = np.pad(shared, (73, 17)), np.pad(shared, (0, 94))
        a[280] += 500
        b[557] += 500
        log = calibrate_counts(a, b)
        raw = calibrate_counts(a, b, count_transform='raw')
        self.assertEqual(log.offset_frames, 73)
        self.assertEqual(log.count_transform, 'log1p')
        self.assertEqual(raw.offset_frames, 280 - 557)
        self.assertEqual(raw.count_transform, 'raw')

    def test_singletons_remain_paired_when_inputs_are_unsorted(self):
        a = np.array([73, 79, 74, 74, 80])
        b = np.array([7, 0, 6, 6, 1])
        i, j = singleton_indices(a, b, 73)
        np.testing.assert_array_equal(i, [0, 4])
        np.testing.assert_array_equal(j, [1, 0])

    def test_spherical_pose_with_outliers_on_both_hemispheres(self):
        rng = np.random.default_rng(5)
        points = directions(rng.normal(size=(180, 3))) * rng.uniform(2, 8, size=(180, 1))
        rotation = Rotation.from_euler('xyz', [23, -57, 137], degrees=True).as_matrix()
        center = directions(np.array([.8, .4, -.1]))
        noise1, noise2 = rng.normal(0, .00045, size=(2, *points.shape))
        a = directions(directions(points) + noise1)
        b = directions(directions((points - center) @ rotation.T) + noise2)
        b[:45] = b[:45][::-1]
        fit = estimate_pose(a, b, threshold_deg=.22, trials=2000)
        rotation_error = Rotation.from_matrix(fit.pose.rotation @ rotation.T).magnitude()
        baseline_error = np.arccos(np.clip(fit.pose.center @ center, -1, 1))
        self.assertLess(np.degrees(rotation_error), .2)
        self.assertLess(np.degrees(baseline_error), .8)
        self.assertGreater(np.count_nonzero(fit.inliers[45:]), 128)
        self.assertLess(np.count_nonzero(fit.inliers[:45]), 4)

    def test_rank_deficient_rays_fail_instead_of_returning_a_pose(self):
        a = np.tile([0., 0., 1.], (24, 1))
        with self.assertRaises(ValueError):
            estimate_pose(a, a, trials=100)

    def test_persistent_location_filter_wraps_seam_and_counts_windows(self):
        frames = np.array([0, 299, 300, 620, 900, 940, 941, 942])
        xy = np.array([[1., 800.], [3838., 800.], [1., 800.], [3838., 800.], [1., 800.],
                       [1100., 800.], [1100., 800.], [1100., 800.]])
        bad = persistent_locations(frames, xy, 3840, 1920, 30., min_windows=4)
        np.testing.assert_array_equal(bad, [True] * 5 + [False] * 3)
        self.assertFalse(persistent_locations(frames, xy, 3840, 1920, 30., min_windows=0).any())

    def test_matching_recovers_points_and_rejects_unusable_rays(self):
        pose = StereoPose(np.eye(3), np.array([1., 0., 0.]))
        points = np.array([[2., 2., 4.], [-2., -.4, -4.], [3., -2., 5.]])
        a = directions(np.vstack((points, [1., 2., 1.], [-3., 2., 4.])))
        b = directions(np.vstack((points[[1, 0, 2]] - pose.center, a[3],
                                  -(points[0] - pose.center), [0., 4., 2.])))
        result = reconstruct(np.array([77, 77, 80, 81, 91]), np.array([7, 7, 10, 11, 7, 17]),
                             a, b, 70, pose)
        np.testing.assert_array_equal(result.indices1, [0, 1, 2])
        np.testing.assert_array_equal(result.indices2, [1, 0, 2])
        np.testing.assert_allclose(result.xyz, points, atol=1e-12)
        np.testing.assert_allclose(result.ray_gap, 0, atol=1e-12)

    def test_indistinguishable_edges_remain_unmatched(self):
        pose = StereoPose(np.eye(3), np.array([1., 0., 0.]))
        a = directions(np.array([[2., 2., 4.]]))
        b = directions(np.array([[1., 2., 4.], [1., 2., 4.]]))
        result = reconstruct(np.array([4]), np.array([0, 0]), a, b, 4, pose)
        self.assertEqual(result.xyz.shape, (0, 3))

    def test_end_to_end_scale_and_input_indices(self):
        video = VideoMetadata(1500, 30, 3840, 1920)
        offset = 49
        rng = np.random.default_rng(17)
        frame2 = np.sort(rng.choice(1250, 100, replace=False))
        frame1 = frame2 + offset
        points = directions(rng.normal(size=(100, 3))) * rng.uniform(2, 6, size=(100, 1))
        rotation = Rotation.from_euler('z', 100, degrees=True).as_matrix()
        center = np.array([0.6, -0.8, 0.0])

        def to_detections(rays, frames):
            azimuth = np.arctan2(rays[:, 1], rays[:, 0]) % (2 * np.pi)
            polar = np.arccos(np.clip(rays[:, 2], -1, 1))
            xy = np.column_stack((azimuth * video.width / (2 * np.pi), polar * video.height / np.pi))
            order = rng.permutation(len(frames))
            return Detections(frames[order], frames[order] / video.fps, xy[order], np.ones(len(frames)))

        a = to_detections(directions(points), frame1)
        b = to_detections(directions((points - center) @ rotation.T), frame2)
        report, fit = calibrate_and_reconstruct(a, b, video, video, baseline_m=1.8, pose_trials=500)
        self.assertEqual(report['temporal']['offset_frames'], offset)
        self.assertEqual(report['temporal']['count_transform'], 'log1p')
        self.assertEqual(report['spatial']['units'], 'meters')
        keep1, keep2 = (usable_rows(detections.xy[:, 1], video.height) for detections in (a, b))
        eligible = np.intersect1d(a.frames[keep1], b.frames[keep2] + offset)
        self.assertGreater(len(eligible), 80)
        self.assertGreaterEqual(len(fit.xyz), len(eligible) - 2)
        self.assertTrue(keep1[fit.indices1].all() and keep2[fit.indices2].all())
        self.assertEqual(report['pole_exclusion']['excluded_detections_camera1'], int(np.count_nonzero(~keep1)))
        self.assertEqual(report['pole_exclusion']['excluded_detections_camera2'], int(np.count_nonzero(~keep2)))
        paired_frames = a.frames[fit.indices1]
        np.testing.assert_array_equal(paired_frames, b.frames[fit.indices2] + offset)
        np.testing.assert_allclose(fit.xyz, points[np.searchsorted(frame1, paired_frames)] * 1.8, atol=1e-7)

        report, fit = calibrate_and_reconstruct(a, b, video, video, baseline_m=1.8, pose_trials=500,
                                                skip_initial_s=5, skip_final_s=15)
        self.assertEqual(report['analysis_first_frames'], [150, 150])
        self.assertEqual(report['analysis_stop_frames'], [1050, 1050])
        self.assertEqual(report['temporal']['offset_frames'], offset)
        paired_frames = a.frames[fit.indices1]
        self.assertGreater(len(paired_frames), 40)
        self.assertTrue((b.frames[fit.indices2] >= 150).all())
        self.assertTrue((paired_frames < 1050).all())
        np.testing.assert_array_equal(paired_frames, b.frames[fit.indices2] + offset)
        np.testing.assert_allclose(fit.xyz, points[np.searchsorted(frame1, paired_frames)] * 1.8, atol=1e-7)


if __name__ == '__main__':
    unittest.main()
