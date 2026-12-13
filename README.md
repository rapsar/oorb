# OOrb

OOrb detects and reconstructs firefly flashes from paired 360° equirectangular movies. It synchronizes the cameras from their flash-count time series, estimates relative pose from corresponding flash rays, and triangulates matched detections.

## Setup

Clone the repository and install the Python dependencies in a virtual environment. The detector builds a small EWMA kernel with `cc`. Use Xcode Command Line Tools on macOS or a C compiler on Linux.

```sh
git clone https://github.com/rapsar/oorb.git
cd oorb
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
```

Bring a compatible PyTorch flash classifier checkpoint and the training project that defines its architecture. The checkpoint contains `config` and `model_state_dict`. OOrb imports `build_model` from `training/models.py` in that project. If your checkpoint lives under the training project, OOrb can usually discover it automatically. Use trusted local checkpoints and training code. Movies and model weights are stored separately from this repository.

Place local `.pt`, `.pth`, or `.ckpt` checkpoints or links to them in `models/`. The browser lists checkpoints in subfolders too. A checkpoint passed with `--checkpoint` is preselected. Otherwise OOrb uses `models/default.pt` when present, then the first available checkpoint by name. Use `--cnn-dir` to choose a different folder. When adding models, reload the processing page to refresh the list.

Each checkpoint can use the training project it resides in, including through a symlink. Checkpoints copied into `models/` can use the default checkpoint's training project if they share its architecture. Use `--cnn-model-root` to specify a shared training project explicitly.

## Browser app

```sh
python local_app.py --checkpoint /path/to/best.pt --cnn-model-root /path/to/training-project
```

<a href="http://127.0.0.1:8766/" target="_blank" rel="noopener">Open OOrb on your machine</a>. On GitHub, Command-click (Mac) or Ctrl-click (Windows/Linux) to open it in a new tab.

Browse for two local movies, select a **CNN model** under Detection, enter the measured distance between the cameras in meters, and select **Run full pipeline**. Use **Restore defaults** to reset the detection preset. The movies are decoded locally. Select **Open 3D viewer** on a completed run to rotate the reconstruction and scrub through time in a new tab.

The output folder defaults to the first movie's folder. You can select another folder in the app. Each run writes a new `oorb-…` subfolder containing the two detection CSVs, the reconstruction CSV, calibration and settings JSON, and the pipeline log. The settings record the checkpoint used for both movies. The detection CSVs retain original-frame coordinates, zero-based frame numbers, timestamps, and classifier scores.

## Command line

Run the same pipeline without starting the app.

```sh
python process.py "/path/to/camera 1.mp4" "/path/to/camera 2.mp4" \
  --checkpoint /path/to/best.pt \
  --cnn-model-root /path/to/training-project \
  --baseline-m 1.25 \
  --output-dir /path/to/results
```

Replace `1.25` with your measured camera spacing. If that measurement is unavailable, use `--baseline-units` in place of `--baseline-m`. The CLI also writes a standalone `viewer.html` to the run folder.

The standard settings use green, a 1 s EWMA, raw foreground thresholding, a 0.5 CNN cutoff, and 2° minimum parallax. Synchronization correlates `log(1 + count)`. Processing excludes detections in the top and bottom 10% of each panorama. By default, both movies skip 60 seconds at the start and 0 seconds at the end. Set **Skip at start (s)** and **Skip at end (s)** in the app, or use `--skip-initial-s` and `--skip-final-s` in the CLI. Run `python process.py --help` to see all parameters.

The [MATLAB implementation](https://github.com/rapsar/oorb/tree/matlab) is on the `matlab` branch.
