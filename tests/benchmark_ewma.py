"""Benchmark sequential float32 EWMA on green, native luma, or full RGB.

Dependencies: Python 3.11+ and numpy, av, opencv-python-headless.
The optional native engine needs a C compiler (cc).
From the project directory:
    python tests/benchmark_ewma.py mov/June10_1.mp4 mov/June10_2.mp4 --frames 1000
    python tests/benchmark_ewma.py mov/June10_1.mp4 --backend pyav-planar-rgb \
        --ewma-engine numpy --ewma-engine native

The first frame seeds the background. The previous background is subtracted
from each subsequent frame before being updated. RGB keeps a separate
background and signed residual for each of the red, green, and blue channels.
The timing includes making pixels available to NumPy. Each run reuses its
EWMA buffers and runs in a fresh process for FFmpeg library isolation.
"""

import argparse
import ctypes
import math
import platform
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

import numpy as np


RGB_BACKEND = "pyav-planar-rgb"
LUMA_BACKEND = "pyav-luma"
DEFAULT_BACKENDS = ("pyav-planar-green", LUMA_BACKEND, RGB_BACKEND)
BACKENDS = (*DEFAULT_BACKENDS, "opencv-green", "pyav-green")
LUMA_FORMATS = {"gray", "nv12", "nv21", "yuv420p", "yuv422p", "yuv444p",
                "yuvj420p", "yuvj422p", "yuvj444p"}


def opencv_frames(capture):
    while True:
        ok, frame = capture.read()
        if not ok:
            return
        yield frame


@contextmanager
def open_video(path, backend, decoder):
    if backend == "opencv-green":
        cv2 = decoder
        capture = cv2.VideoCapture(str(path))
        try:
            if not capture.isOpened():
                raise RuntimeError(f"OpenCV could not open {path}")
            fps = capture.get(cv2.CAP_PROP_FPS)
            detail = f"OpenCV {cv2.__version__}/{capture.getBackendName()}"
            yield opencv_frames(capture), fps, detail
        finally:
            capture.release()
        return

    av = decoder
    with av.open(str(path)) as container:
        if not container.streams.video:
            raise RuntimeError(f"No video stream in {path}")
        stream = container.streams.video[0]
        stream.thread_type = "AUTO"
        fps = float(stream.average_rate) if stream.average_rate else 0.0
        libavcodec = ".".join(map(str, av.library_versions["libavcodec"]))
        detail = f"PyAV {av.__version__}/libavcodec {libavcodec}"
        yield container.decode(stream), fps, detail


def image_planes(frame, backend):
    if backend == "opencv-green":
        return (frame[:, :, 1],)
    if backend == "pyav-green":
        return (frame.to_ndarray(format="bgr24")[:, :, 1],)
    if backend == LUMA_BACKEND:
        if frame.format.name not in LUMA_FORMATS:
            raise RuntimeError(f"Expected native 8-bit luma, got {frame.format.name}")
        return (plane_view(frame.planes[0]),)

    planes = frame.reformat(format="gbrp").planes
    # FFmpeg stores G, B, R planes. Expose either G alone or all three in RGB order.
    channel_order = (2, 0, 1) if backend == RGB_BACKEND else (0,)
    return tuple(plane_view(planes[channel]) for channel in channel_order)


def plane_view(plane):
    return np.ndarray((plane.height, plane.width), np.uint8, buffer=plane,
                      strides=(plane.line_size, 1))


def subtract_and_update(image, background, residual, update, alpha):
    np.subtract(image, background, out=residual)
    np.multiply(residual, alpha, out=update)
    np.add(background, update, out=background)


def build_native(directory):
    source = Path(__file__).with_name("ewma_native.c")
    link_flag, extension = ("-dynamiclib", "dylib") if sys.platform == "darwin" else ("-shared", "so")
    library = Path(directory) / f"ewma_native.{extension}"
    # Keep separate float32 multiply and add rounding, as in the NumPy path.
    subprocess.run(["cc", "-std=c11", "-O3", "-fPIC", "-ffp-contract=off", link_flag,
                    str(source), "-o", str(library)], check=True)
    return library


def load_native(library):
    function = ctypes.CDLL(str(library)).oorb_ewma
    function.argtypes = (ctypes.c_void_p, ctypes.c_ssize_t, ctypes.c_ssize_t,
                         ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
                         ctypes.c_size_t, ctypes.c_float)
    function.restype = None

    def update(image, background, residual, alpha):
        height, width = image.shape
        function(image.ctypes.data, *image.strides, background.ctypes.data,
                 residual.ctypes.data, width, height, alpha)

    return update


@dataclass(frozen=True)
class Run:
    detail: str
    shape: tuple[int, int]
    open_s: float
    first_frame_s: float
    read_s: float
    pixels_s: float
    ewma_s: float
    wall_s: float
    final_residual_means: tuple[float, ...]


def benchmark(path, backend, limit, tau, library=None):
    decoder = import_module("cv2" if backend == "opencv-green" else "av")
    native = load_native(library) if library else None
    started = perf_counter()
    read_s = pixels_s = ewma_s = 0.0
    with open_video(path, backend, decoder) as (frames, fps, detail):
        opened = perf_counter()
        if not math.isfinite(fps) or fps <= 0:
            raise RuntimeError(f"Invalid video frame rate for {path}: {fps}")
        alpha = np.float32(-math.expm1(-1.0 / (fps * tau)))
        for index in range(limit):
            before_read = perf_counter()
            try:
                frame = next(frames)
            except StopIteration:
                raise RuntimeError(f"Requested {limit} frames, read {index} from {path}") from None
            after_read = perf_counter()
            images = image_planes(frame, backend)
            after_pixels = perf_counter()
            if index == 0:
                first_frame_s = after_pixels - started
                backgrounds = tuple(image.astype(np.float32, order="C") for image in images)
                residuals = tuple(np.zeros_like(background) for background in backgrounds)
                if native is None:
                    scratch = tuple(np.empty_like(background) for background in backgrounds)
            else:
                for channel, (image, background, residual) in enumerate(zip(images, backgrounds, residuals,
                                                                           strict=True)):
                    if image.shape != background.shape or image.dtype != np.uint8:
                        raise RuntimeError(f"Pixel layout changed at frame {index} of {path}")
                    if native is None:
                        subtract_and_update(image, background, residual, scratch[channel], alpha)
                    else:
                        native(image, background, residual, alpha)
                del image
            after_ewma = perf_counter()
            read_s += after_read - before_read
            pixels_s += after_pixels - after_read
            ewma_s += after_ewma - after_pixels
            del images, frame
    elapsed = perf_counter() - started
    means = tuple(float(residual.mean(dtype=np.float64)) for residual in residuals)
    return Run(detail, backgrounds[0].shape, opened - started, first_frame_s, read_s,
               pixels_s, ewma_s, elapsed, means)


def positive_int(value):
    result = int(value)
    if result < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("movies", type=Path, nargs="+")
    parser.add_argument("--frames", type=positive_int, default=1000)
    parser.add_argument("--repeat", type=positive_int, default=3)
    parser.add_argument("--tau", type=float, default=2.0, help="EWMA time constant in seconds")
    parser.add_argument("--backend", action="append", choices=BACKENDS,
                        help=f"repeat to select backends (default: {', '.join(DEFAULT_BACKENDS)})")
    parser.add_argument("--ewma-engine", action="append", choices=("numpy", "native"),
                        help="repeat to compare engines (default: numpy)")
    args = parser.parse_args()
    if not math.isfinite(args.tau) or args.tau <= 0:
        parser.error("--tau must be finite and positive")
    for movie in args.movies:
        if not movie.is_file():
            parser.error(f"Video file does not exist: {movie}")

    backends = tuple(dict.fromkeys(args.backend or DEFAULT_BACKENDS))
    engines = tuple(dict.fromkeys(args.ewma_engine or ("numpy",)))
    cases = [(backend, engine) for backend in backends for engine in engines]
    print(f"Python {platform.python_version()} · {platform.system()} {platform.machine()} · NumPy {np.__version__}")
    print(f"{args.frames} frames per run · {args.repeat} runs per clip/backend · EWMA tau {args.tau:g} s")
    print("Read includes any color conversion done inside the decoder.", flush=True)

    with TemporaryDirectory(prefix="oorb-ewma-") as directory:
        try:
            library = build_native(directory) if "native" in engines else None
        except (OSError, subprocess.CalledProcessError) as error:
            parser.exit(1, f"Could not build the native EWMA engine: {error}\n")
        with ProcessPoolExecutor(max_workers=1, max_tasks_per_child=1) as executor:
            run_benchmarks(executor, cases, args.movies, args.frames, args.repeat, args.tau, library)


def run_benchmarks(executor, cases, movies, frames, repeats, tau, library):
    for movie in movies:
        print(f"\n{movie.name}", flush=True)
        results = {case: [] for case in cases}
        for repeat in range(repeats):
            offset = repeat % len(cases)
            for backend, engine in cases[offset:] + cases[:offset]:
                label = f"{backend}/{engine}"
                native_library = library if engine == "native" else None
                try:
                    run = executor.submit(benchmark, movie, backend, frames, tau, native_library).result()
                except (RuntimeError, OSError, ImportError, ValueError) as error:
                    raise SystemExit(f"  {label} on {movie.name}: {error}") from None
                results[(backend, engine)].append(run)
                print(f"  {label:<32} run {repeat + 1}: {run.wall_s:>7.3f} s  "
                      f"({frames / run.wall_s:>6.1f} fps)", flush=True)

        print(f"  {'backend/engine':<32} {'open':>8} {'first*':>8} {'read':>8} {'pixels':>8} "
              f"{'EWMA':>8} {'wall':>8} {'fps':>7}")
        for (backend, engine), runs in results.items():
            label = f"{backend}/{engine}"
            fields = ("open_s", "first_frame_s", "read_s", "pixels_s", "ewma_s", "wall_s")
            timings = [median(getattr(run, field) for run in runs) for field in fields]
            print(f"  {label:<32}" + "".join(f" {value:8.3f}" for value in timings)
                  + f" {frames / timings[-1]:7.1f}")
            height, width = runs[0].shape
            means = runs[0].final_residual_means
            channels = {LUMA_BACKEND: "Y", RGB_BACKEND: "RGB"}.get(backend, "G")
            channel_means = ", ".join(f"{channel}={value:.5f}" for channel, value in zip(channels, means, strict=True))
            print(f"    {runs[0].detail}, {width}×{height}, last residual mean "
                  f"{channel_means}")
        print("  Times in seconds. *First is elapsed to first pixel plane and overlaps open/read/pixels.")


if __name__ == "__main__":
    main()
