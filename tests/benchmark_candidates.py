"""Benchmark decoding, flash proposals, and packing original RGB crops.

Requires Python 3.11+, NumPy, PyAV, OpenCV and a C compiler for ewma_native.c.
Optional CNN inference uses a separate Python with PyTorch, NumPy and Pillow.
Example, from the project directory:
    python tests/benchmark_candidates.py mov/June10_1.mp4 --frames 1000 --filter log
"""

import argparse
import csv
import math
import sys
from contextlib import ExitStack
from dataclasses import dataclass
from multiprocessing import get_context
from pathlib import Path
from queue import Empty
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import perf_counter

import numpy as np

from benchmark_ewma import build_native, image_planes, load_native, open_video


SLOTS = 3

# This executable also runs directly from tests/.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cnn_models import find_model_root
from panorama import analysis_frame_bounds, usable_rows


@dataclass(frozen=True)
class Proposal:
    x: float
    y: float
    crop_x: int
    crop_y: int


def decode(path, limit, first_frame, use_luma, timestamps, shared, shape, free, ready):
    import av
    from av.video.reformatter import ColorRange

    h, w = shape
    plane_count = 4 if use_luma else 3
    buffers = np.frombuffer(shared, np.uint8).reshape(SLOTS, plane_count, h, w)
    decode_s = prepare_s = 0.0
    try:
        started = perf_counter()
        with open_video(path, 'pyav-planar-rgb', av) as (frames, fps, _):
            decode_s += perf_counter() - started
            if not math.isfinite(fps) or fps <= 0:
                raise RuntimeError(f'Invalid video frame rate {fps}')
            index = emitted = 0
            while limit is None or emitted < limit:
                started = perf_counter()
                frame = next(frames, None)
                decode_s += perf_counter() - started
                if frame is None:
                    break
                if (frame.height, frame.width) != shape:
                    raise RuntimeError(f'Video dimensions changed at frame {index}')
                timestamp = None
                if timestamps:
                    if frame.pts is None or frame.time_base is None:
                        raise RuntimeError(f'Missing presentation timestamp at frame {index}')
                    presentation = frame.pts * frame.time_base
                    if index == 0:
                        first_presentation = presentation
                    timestamp = float(presentation - first_presentation)
                if index < first_frame:
                    index += 1
                    continue

                if use_luma:
                    full_range = (frame.color_range == ColorRange.JPEG or
                                  frame.format.name.startswith('yuvj') or frame.format.name == 'gray')
                    luma_scale = 1.0 if full_range else 219 / 255
                else:
                    luma_scale = 1.0
                if emitted == 0:
                    ready.put(('metadata', fps, luma_scale, first_frame))
                slot = free.get()
                started = perf_counter()
                for target, source in zip(buffers[slot, :3], image_planes(frame, 'pyav-planar-rgb'), strict=True):
                    np.copyto(target, source)
                if use_luma:
                    np.copyto(buffers[slot, 3], image_planes(frame, 'pyav-luma')[0])
                prepare_s += perf_counter() - started
                ready.put(('frame', slot, timestamp))
                index += 1
                emitted += 1
        ready.put(('eof', decode_s, prepare_s))
    except Exception as error:
        ready.put(('error', str(error)))


def receive(ready):
    try:
        message = ready.get(timeout=30)
    except Empty:
        raise RuntimeError('Video decoder stopped sending frames') from None
    if message[0] == 'error':
        raise RuntimeError(message[1])
    return message


def spatial_filter(cv2, shape, mode, sigma):
    if mode == 'raw':
        return lambda image: image
    h, w = shape
    radius = math.ceil(3 * sigma)
    kernel_size = 2 * radius + 1
    pad = radius + (mode == 'log')
    padded, blurred = (np.empty((h, w + 2 * pad), np.float32) for _ in range(2))
    response = np.empty_like(blurred) if mode == 'log' else blurred

    def apply(image):
        cv2.copyMakeBorder(image, 0, 0, pad, pad, cv2.BORDER_WRAP, dst=padded)
        cv2.GaussianBlur(padded, (kernel_size, kernel_size), sigma, dst=blurred)
        if mode == 'log':
            cv2.Laplacian(blurred, cv2.CV_32F, dst=response, ksize=1, scale=-(sigma * sigma))
        return response[:, pad:-pad]

    return apply


def filter_gain(cv2, mode, sigma, reference_sigma):
    if mode == 'raw':
        return 1.0
    radius = math.ceil(4 * max(sigma, reference_sigma)) + 2
    y, x = np.mgrid[-radius:radius + 1, -radius:radius + 1]
    spot = np.exp(-0.5 * (x * x + y * y) / reference_sigma**2).astype(np.float32)
    transformed = spatial_filter(cv2, spot.shape, mode, sigma)(spot)
    gain = float(transformed[radius, radius])
    if not math.isfinite(gain) or gain <= 0:
        raise ValueError('The filter has no positive response at the reference spot scale')
    return gain


def find_proposals(cv2, response, threshold, green, mask, labels, center):
    cv2.compare(response, threshold, cv2.CMP_GT, dst=mask)
    if not np.any(mask):
        return []
    count, labels, stats, centroids = cv2.connectedComponentsWithStatsWithAlgorithm(
        mask, 8, cv2.CV_32S, cv2.CCL_GRANA, labels
    )
    h, w = mask.shape
    left, right = labels[:, 0], labels[:, -1]
    parent = {}

    def root(label):
        while label in parent:
            label = parent[label]
        return label

    for a, b in ((left, right), (left[1:], right[:-1]), (left[:-1], right[1:])):
        for i in np.flatnonzero((a != 0) & (b != 0) & (a != b)):
            first, second = root(int(a[i])), root(int(b[i]))
            if first != second:
                parent[first] = second

    groups = {}
    for label in range(1, count):
        groups.setdefault(root(label), []).append(label)

    proposals = []
    for group in groups.values():
        x, y = map(float, centroids[group[0]])
        if len(group) > 1:
            xs, ys = centroids[group].T
            # Average in coordinates unwrapped around one side of the seam.
            xs = x + (xs - x + w / 2) % w - w / 2
            areas = stats[group, cv2.CC_STAT_AREA]
            x = float(np.average(xs, weights=areas)) % w
            y = float(np.average(ys, weights=areas))
        if center == 'centroid':
            proposals.append(Proposal(x, y, round(x) % w, min(h - 1, round(y))))
            continue

        brightest = -1
        for label in group:
            left, top, width, height, _ = stats[label]
            region = np.s_[top:top + height, left:left + width]
            component_mask = (labels[region] == label).view(np.uint8)
            _, value, _, (dx, dy) = cv2.minMaxLoc(green[region], mask=component_mask)
            if value > brightest:
                brightest = value
                peak = left + dx, top + dy
        proposals.append(Proposal(x, y, *peak))
    return proposals


def pack_patch(rgb, x, y, offsets, output):
    _, height, width = rgb.shape
    radius = offsets[-1]
    if radius <= x < width - radius and radius <= y < height - radius:
        planes = rgb[:, y - radius:y + radius + 1, x - radius:x + radius + 1]
    else:
        rows = np.clip(y + offsets, 0, height - 1)
        columns = (x + offsets) % width
        planes = rgb[:, rows[:, None], columns]
    output[:] = np.moveaxis(planes, 0, -1)


def benchmark(config, library, cnn=None):
    import cv2

    started = perf_counter()
    metadata = cv2.VideoCapture(str(config.video), cv2.CAP_FFMPEG)
    try:
        metadata.set(cv2.CAP_PROP_ORIENTATION_AUTO, 0)
        shape = (int(metadata.get(cv2.CAP_PROP_FRAME_HEIGHT)), int(metadata.get(cv2.CAP_PROP_FRAME_WIDTH)))
        if not metadata.isOpened() or min(shape) < 1:
            raise RuntimeError(f'Could not read the video dimensions for {config.video}')
        fps = metadata.get(cv2.CAP_PROP_FPS)
        frame_count = int(metadata.get(cv2.CAP_PROP_FRAME_COUNT))
    finally:
        metadata.release()

    if not math.isfinite(fps) or fps <= 0:
        raise ValueError(f'Invalid video frame rate {fps}')
    first_frame, stop_frame = analysis_frame_bounds(frame_count, fps, config.skip_initial_s, config.skip_final_s)
    limit = config.frames
    if config.skip_final_s:
        retained = stop_frame - first_frame
        if retained < 1:
            raise ValueError('No frames remain after trimming')
        limit = retained if limit is None else min(limit, retained)

    use_luma = config.channel == 'luma'
    plane_count = 4 if use_luma else 3
    ctx = get_context('spawn')
    shared = ctx.RawArray('B', SLOTS * plane_count * math.prod(shape))
    buffers = np.frombuffer(shared, np.uint8).reshape(SLOTS, plane_count, *shape)
    free, ready = ctx.Queue(), ctx.Queue()
    for slot in range(SLOTS):
        free.put(slot)
    export = config.detections_csv is not None
    decoder = ctx.Process(target=decode, args=(config.video, limit, first_frame, use_luma, export,
                                               shared, shape, free, ready))
    decoder.start()

    try:
        message = receive(ready)
        if message[0] != 'metadata':
            raise RuntimeError('The selected video has no frames after trimming')
        _, fps, luma_scale, first_frame = message
        if not math.isfinite(fps) or fps <= 0:
            raise RuntimeError(f'Invalid video frame rate {fps}')
        alpha = np.float32(-math.expm1(-1 / (fps * config.tau)))
        update = load_native(library)
        project = spatial_filter(cv2, shape, config.filter, config.sigma)
        threshold = config.threshold * luma_scale * filter_gain(
            cv2, config.filter, config.sigma, config.reference_sigma
        )
        mask = np.empty(shape, np.uint8)
        labels = np.empty(shape, np.int32)
        radius = config.patch_size // 2
        offsets = np.arange(-radius, radius + 1)
        patches = np.empty((config.batch_size, config.patch_size, config.patch_size, 3), np.uint8)
        records = [] if export else None
        proposals = frames = 0
        ewma_s = filter_s = proposal_s = crop_s = 0.0
        scratch_max = np.empty(shape, np.float32) if config.channel == 'rgb' else None
        channel_slice = {'green': slice(1, 2), 'luma': slice(3, 4), 'rgb': slice(0, 3)}[config.channel]
        print(f'{config.video.name} · {config.channel} · {config.filter} · '
              f'EWMA {config.tau:g} s · effective threshold {threshold:.3f}', flush=True)

        while (message := receive(ready))[0] != 'eof':
            _, slot, timestamp = message
            video = buffers[slot]
            channels = video[channel_slice]
            if frames == 0:
                backgrounds = channels.astype(np.float32, order='C')
                residuals = np.empty_like(backgrounds)
            else:
                stage = perf_counter()
                for plane, bg, residual in zip(channels, backgrounds, residuals, strict=True):
                    update(plane, bg, residual, alpha)
                score = residuals[0]
                if scratch_max is not None:
                    np.maximum.reduce(residuals, axis=0, out=scratch_max)
                    score = scratch_max
                after_ewma = perf_counter()
                response = project(score)
                after_filter = perf_counter()
                frame_proposals = find_proposals(cv2, response, threshold, video[1], mask, labels, config.center)
                after_proposals = perf_counter()
                enqueue_s = 0.0
                for proposal in frame_proposals:
                    if not usable_rows(proposal.y, shape[0]):
                        continue
                    pack_patch(video[:3], proposal.crop_x, proposal.crop_y, offsets,
                               patches[proposals % config.batch_size])
                    if records is not None:
                        records.append((first_frame + frames, timestamp, proposal.x, proposal.y))
                    proposals += 1
                    if cnn is not None and proposals % config.batch_size == 0:
                        before_enqueue = perf_counter()
                        cnn.submit(patches, records)
                        if records is not None:
                            records.clear()
                        enqueue_s += perf_counter() - before_enqueue
                after_crops = perf_counter()
                ewma_s += after_ewma - stage
                filter_s += after_filter - after_ewma
                proposal_s += after_proposals - after_filter
                crop_s += after_crops - after_proposals - enqueue_s

            frames += 1
            free.put(slot)
            if frames % config.progress_interval == 0:
                print(f'{frames:,} frames, {proposals:,} patches in {perf_counter() - started:.1f} s', flush=True)

        if cnn is not None:
            if proposals % config.batch_size:
                cnn.submit(patches[:proposals % config.batch_size], records)
            cnn.finish()
            if cnn.scored != proposals:
                raise RuntimeError(f'Expected {proposals} CNN scores but received {cnn.scored}')
        elapsed = perf_counter() - started
        _, decode_s, rgb_s = message
        decoder.join(timeout=10)
        if decoder.exitcode != 0:
            raise RuntimeError(f'Decoder exited with status {decoder.exitcode}')
        if config.frames is not None and frames != config.frames:
            raise RuntimeError(f'Requested {config.frames} frames but processed {frames}')
        print(f'{frames:,} frames and {proposals:,} RGB patches in {elapsed:.3f} s ({frames / elapsed:.1f} fps)')
        print(f'Decode {decode_s:.3f} s | Color conversion and transfer {rgb_s:.3f} s')
        print(f'EWMA {ewma_s:.3f} s | Filter {filter_s:.3f} s | Threshold and blobs {proposal_s:.3f} s '
              f'| Patch extraction {crop_s:.3f} s')
        if cnn is not None:
            print(f'CNN scored {cnn.scored:,} patches in {cnn.batch_count:,} batches · '
                  f'{cnn.accepted:,} at or above {config.cnn_threshold:g}')
            print(f'CNN input preparation {cnn.input_s:.3f} s | CNN inference {cnn.forward_s:.3f} s '
                  f'| Model load and warmup {cnn.startup_s:.3f} s')
    finally:
        if decoder.is_alive():
            decoder.terminate()
            decoder.join()


def positive(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError('must be finite and positive')
    return number


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('video', type=Path)
    parser.add_argument('--channel', choices=('green', 'luma', 'rgb'), default='green')
    parser.add_argument('--tau', type=positive, default=1.0, help='EWMA time constant in seconds')
    parser.add_argument('--filter', choices=('raw', 'gaussian', 'log'), default='raw')
    parser.add_argument('--sigma', type=positive, default=0.9, help='Gaussian or LoG scale in pixels')
    parser.add_argument('--threshold', type=positive, default=25.5, help='unfiltered 8-bit contrast threshold')
    parser.add_argument('--reference-sigma', type=positive, default=1.0,
                        help='spot width in pixels used to match filtered thresholds')
    parser.add_argument('--center', choices=('peak', 'centroid'), default='peak',
                        help='original green peak within the blob or its geometric center')
    parser.add_argument('--patch-size', type=int, default=65)
    parser.add_argument('--batch-size', type=int, default=128, help='capacity of the reusable RGB patch buffer')
    parser.add_argument('--frames', type=int, help='limit the benchmark to this many frames')
    parser.add_argument('--skip-initial-s', type=float, default=0., help='initial seconds to skip before initializing the EWMA')
    parser.add_argument('--skip-final-s', type=float, default=0., help='final seconds to exclude from detection')
    parser.add_argument('--progress-interval', type=int, default=5000, help='frames between progress messages')
    parser.add_argument('--cnn-checkpoint', type=Path, help='optional PyTorch training checkpoint (.pt)')
    parser.add_argument('--cnn-model-root', type=Path, help='directory containing training/models.py (inferred if omitted)')
    parser.add_argument('--cnn-python', default=sys.executable, help='Python executable with PyTorch and Pillow')
    parser.add_argument('--cnn-threads', type=int, default=4, help='CPU threads in the CNN process')
    parser.add_argument('--cnn-threshold', type=float, default=0.5, help='probability cutoff for counting accepted patches')
    parser.add_argument('--detections-csv', type=Path,
                        help='save accepted flashes with zero-based frame/pixel coordinates and elapsed video seconds')
    config = parser.parse_args()
    if any(not math.isfinite(seconds) or seconds < 0 for seconds in (config.skip_initial_s, config.skip_final_s)):
        parser.error('Start and end cuts must be finite and nonnegative')
    if not config.video.is_file():
        parser.error(f'Video file does not exist: {config.video}')
    if config.patch_size < 1 or config.patch_size % 2 == 0:
        parser.error('--patch-size must be a positive odd number')
    if config.batch_size < 1 or (config.frames is not None and config.frames < 1):
        parser.error('--batch-size and --frames must be positive')
    if config.progress_interval < 1:
        parser.error('--progress-interval must be positive')
    if config.cnn_checkpoint is not None:
        if not config.cnn_checkpoint.is_file():
            parser.error(f'Checkpoint does not exist: {config.cnn_checkpoint}')
        if config.cnn_threads < 1 or not 0 <= config.cnn_threshold <= 1:
            parser.error('--cnn-threads must be positive and --cnn-threshold must be between 0 and 1')
    if config.detections_csv is not None:
        if config.cnn_checkpoint is None:
            parser.error('--detections-csv requires --cnn-checkpoint')
        if config.detections_csv.resolve() in (config.video.resolve(), config.cnn_checkpoint.resolve()):
            parser.error('The detections CSV cannot overwrite the video or the checkpoint')

    staged_csv = None
    try:
        with TemporaryDirectory(prefix='oorb-candidates-') as directory, ExitStack() as cleanup:
            library = build_native(directory)
            cnn = None
            writer = None
            if config.detections_csv is not None:
                file = cleanup.enter_context(NamedTemporaryFile(
                    mode='w', encoding='utf-8', newline='', dir=config.detections_csv.parent,
                    prefix=f'.{config.detections_csv.name}.', suffix='.tmp', delete=False
                ))
                staged_csv = Path(file.name)
                writer = csv.writer(file)
                writer.writerow(('frame', 'timestamp_s', 'x_px', 'y_px', 'cnn_score'))
            if config.cnn_checkpoint is not None:
                from cnn_inference import CnnPass

                model_root = find_model_root(config.cnn_checkpoint, config.cnn_model_root)
                cnn = CnnPass(config, model_root, writer)
                cleanup.callback(cnn.close)
            benchmark(config, library, cnn)
        if staged_csv is not None:
            staged_csv.replace(config.detections_csv)
            print(f'Saved accepted flash coordinates to {config.detections_csv}', flush=True)
    except (RuntimeError, ValueError, OSError) as error:
        parser.exit(1, f'{error}\n')
    finally:
        if staged_csv is not None:
            staged_csv.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
