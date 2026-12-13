"""Score batches of uint8 RGB patches in a separate PyTorch process."""

import argparse
import json
import struct
import subprocess
import sys
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Thread
from time import perf_counter


def find_model_root(checkpoint, explicit_root):
    roots = (explicit_root,) if explicit_root is not None else checkpoint.resolve().parents
    for root in roots:
        if (root / 'training' / 'models.py').is_file():
            return root
    raise ValueError('Could not find training/models.py. Set --cnn-model-root to the training project.')


class CnnPass:
    """Queue a bounded number of batches while the video pipeline continues."""

    def __init__(self, config, model_root, detections_writer=None):
        self.batches = Queue(maxsize=2)
        self.stopping = Event()
        self.thread = None
        self.failure = None
        self.scored = self.accepted = self.batch_count = 0
        self.input_s = self.forward_s = 0.0
        self.detections_writer = detections_writer

        started = perf_counter()
        export_args = ['--emit-scores'] if detections_writer is not None else []
        self.process = subprocess.Popen(
            [config.cnn_python, '-B', str(Path(__file__).resolve()), str(model_root),
             str(config.cnn_checkpoint.resolve()), str(config.patch_size), str(config.batch_size),
             str(config.cnn_threads), str(config.cnn_threshold), *export_args],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        )
        try:
            hello = self.read_reply()
            self.startup_s = perf_counter() - started
            print(f'CNN {config.cnn_checkpoint.parent.name}/{config.cnn_checkpoint.name} · '
                  f'PyTorch {hello["torch"]} · CPU {config.cnn_threads} threads · '
                  f'{hello["size"]}×{hello["size"]} input · batch {config.batch_size}', flush=True)
            self.thread = Thread(target=self.score_pending, daemon=True)
            self.thread.start()
        except BaseException:
            self.close()
            raise

    def read_reply(self):
        line = self.process.stdout.readline()
        if not line:
            raise RuntimeError('The CNN process stopped returning results')
        return json.loads(line)

    def score_pending(self):
        try:
            while not self.stopping.is_set():
                try:
                    batch = self.batches.get(timeout=0.2)
                except Empty:
                    continue
                if batch is None:
                    return
                patches, records = batch
                self.process.stdin.write(struct.pack('<I', len(patches)))
                self.process.stdin.write(memoryview(patches).cast('B'))
                self.process.stdin.flush()
                stats = self.read_reply()
                if stats['scored'] != len(patches):
                    raise RuntimeError('CNN batch count differs from the patches sent')
                if self.detections_writer is not None:
                    accepted = stats['accepted_scores']
                    indices = [item[0] for item in accepted]
                    if len(accepted) != stats['accepted'] or indices != sorted(set(indices)) or any(
                        index < 0 or index >= len(records) for index in indices
                    ):
                        raise RuntimeError('CNN returned invalid accepted patch indices')
                    self.detections_writer.writerows((*records[index], score) for index, score in accepted)
                self.scored += stats['scored']
                self.accepted += stats['accepted']
                self.batch_count += 1
                self.input_s += stats['input_s']
                self.forward_s += stats['forward_s']
        except Exception as error:
            self.failure = error

    def enqueue(self, batch):
        while True:
            if self.failure is not None:
                raise self.failure
            try:
                self.batches.put(batch, timeout=0.2)
                return
            except Full:
                continue

    def submit(self, patches, records=None):
        if self.detections_writer is not None and (records is None or len(records) != len(patches)):
            raise RuntimeError('Each exported patch needs matching coordinates and a timestamp')
        self.enqueue((patches.copy(), tuple(records) if records is not None else None))

    def finish(self):
        self.enqueue(None)
        self.thread.join()
        if self.failure is not None:
            raise self.failure
        self.process.stdin.close()
        if self.process.wait(timeout=10) != 0:
            raise RuntimeError('CNN process exited unsuccessfully')

    def close(self):
        self.stopping.set()
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        if self.thread is not None:
            self.thread.join(timeout=2)
        try:
            self.process.stdin.close()
        except BrokenPipeError:
            pass
        self.process.stdout.close()


def run_worker(args):
    import numpy as np
    import torch
    from PIL import Image

    torch.set_num_threads(args.threads)
    torch.set_num_interop_threads(1)
    sys.path.insert(0, str(args.model_root.resolve()))
    from training.models import build_model

    state = torch.load(args.checkpoint, map_location='cpu', weights_only=True)
    config = state['config']
    model = build_model(config['model'], config['norm'], config['activation'], config['dropout'], config['use_strided_conv'])
    model.load_state_dict(state['model_state_dict'], strict=True)
    model.eval().to(memory_format=torch.channels_last)
    size = int(config['input_size'])
    resized = np.empty((args.batch_size, size, size, 3), np.uint8)

    def predict(patches):
        started = perf_counter()
        for index, patch in enumerate(patches):
            image = Image.fromarray(patch)
            resized[index] = np.asarray(image.resize((size, size), Image.Resampling.BILINEAR))
        images = torch.from_numpy(resized[:len(patches)]).permute(0, 3, 1, 2).to(dtype=torch.float32).div_(255)
        prepared = perf_counter()
        with torch.inference_mode():
            logits = model(images)
            if logits.shape != (len(patches),) or not torch.isfinite(logits).all().item():
                raise RuntimeError('Invalid CNN output')
            probabilities = torch.sigmoid(logits)
            selected = probabilities >= args.threshold
            positives = int(torch.count_nonzero(selected))
            if args.emit_scores:
                accepted_scores = list(zip(selected.nonzero().flatten().tolist(), probabilities[selected].tolist(),
                                           strict=True))
        result = {'scored': len(patches), 'accepted': positives, 'input_s': prepared - started,
                  'forward_s': perf_counter() - prepared}
        if args.emit_scores:
            result['accepted_scores'] = accepted_scores
        return result

    predict(np.zeros((args.batch_size, args.patch_size, args.patch_size, 3), np.uint8))
    print(json.dumps({'torch': torch.__version__, 'size': size}), flush=True)
    stream = sys.stdin.buffer
    patch_bytes = args.patch_size * args.patch_size * 3
    while header := stream.read(4):
        count, = struct.unpack('<I', header)
        if not 0 < count <= args.batch_size:
            raise RuntimeError('Invalid patch batch size')
        payload = stream.read(count * patch_bytes)
        if len(payload) != count * patch_bytes:
            raise RuntimeError('Incomplete patch batch')
        patches = np.frombuffer(payload, np.uint8).reshape(count, args.patch_size, args.patch_size, 3)
        print(json.dumps(predict(patches)), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('model_root', type=Path)
    parser.add_argument('checkpoint', type=Path)
    parser.add_argument('patch_size', type=int)
    parser.add_argument('batch_size', type=int)
    parser.add_argument('threads', type=int)
    parser.add_argument('threshold', type=float)
    parser.add_argument('--emit-scores', action='store_true')
    run_worker(parser.parse_args())
