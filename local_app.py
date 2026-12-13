"""Run OOrb's detector, calibration, and 3D viewer on this machine."""

import argparse
import csv
from datetime import datetime, timezone
from functools import partial
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
from threading import Event, Lock, Thread
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from cnn_models import discover_checkpoints, find_model_root
from panorama import analysis_frame_bounds


PROJECT = Path(__file__).resolve().parent
ASSETS = PROJECT / 'browser'
MOVIES = {'.mp4', '.mov', '.m4v', '.mkv', '.avi'}
PROGRESS = re.compile(r'^([\d,]+) frames(?:,| and) ([\d,]+) (?:RGB )?patches')
CNN_ACCEPTED = re.compile(r'^CNN scored .*? · ([\d,]+) at or above')
RESULT_FILES = ('camera1.csv', 'camera2.csv', 'reconstruction.csv', 'calibration.json', 'pipeline.log')


FIELDS = {
    'channel': dict(label='Channel', default='green', choices={'green': 'Green', 'luma': 'Luma', 'rgb': 'Full RGB'}),
    'tau': dict(label='EWMA time constant (s)', default=1., min=.05, max=120., step=.05),
    'threshold': dict(label='Foreground threshold', default=25.5, min=.1, max=255., step=.1),
    'filter': dict(label='Spatial filter', default='raw', choices={'raw': 'Raw', 'gaussian': 'Gaussian', 'log': 'LoG'}),
    'sigma': dict(label='Filter sigma (px)', default=.9, min=.1, max=12., step=.1),
    'cnn_threshold': dict(label='CNN cutoff', default=.5, min=0., max=1., step=.01),
    'reference_sigma': dict(label='Reference spot sigma (px)', default=1., min=.1, max=12., step=.1, advanced=True),
    'center': dict(label='CNN crop center', default='peak', choices={'peak': 'Brightest pixel', 'centroid': 'Blob centroid'}, advanced=True),
    'patch_size': dict(label='Crop width (px, odd)', default=65, min=1, max=255, step=2, advanced=True),
    'batch_size': dict(label='CNN batch size', default=128, min=1, max=512, step=1, advanced=True),
    'cnn_threads': dict(label='CNN CPU threads', default=min(4, os.cpu_count() or 4), min=1,
                        max=os.cpu_count() or 4, step=1, advanced=True),
    'skip_initial_s': dict(label='Skip at start (s)', default=60., min=0., max=3600., step='any', movies=True),
    'skip_final_s': dict(label='Skip at end (s)', default=0., min=0., max=3600., step='any', movies=True),
    'min_parallax_deg': dict(label='Minimum parallax (°)', default=2., min=.1, max=30., step=.1, reconstruction=True),
    'baseline_m': dict(label='Measured camera spacing (m)', default=None, min=.001, max=1000., step='any', reconstruction=True),
}


def browse_directory(path):
    directory = Path(path).expanduser().resolve()
    if not directory.is_dir():
        raise ValueError(f'No such directory: {directory}')
    folders, movies = [], []
    for entry in sorted(directory.iterdir(), key=lambda path: path.name.casefold()):
        if entry.name.startswith('.'):
            continue
        row = {'name': entry.name, 'path': str(entry)}
        if entry.is_dir():
            folders.append(row)
        elif entry.suffix.lower() in MOVIES and entry.is_file():
            movies.append(row)
    return {'directory': str(directory), 'parent': str(directory.parent) if directory.parent != directory else None,
            'folders': folders, 'movies': movies}


def choose_output_directory(first_movie, requested):
    if requested is not None and not isinstance(requested, str):
        raise ValueError('Output folder must be a local path')
    return Path(requested.strip()).expanduser().resolve() if requested and requested.strip() else first_movie.parent


def settings_from(body):
    if not isinstance(body, dict) or body.keys() - FIELDS.keys():
        raise ValueError('Unrecognized pipeline setting')
    settings = {}
    for key, spec in FIELDS.items():
        default = spec['default']
        value = body.get(key, default)
        if value is None and default is None:
            settings[key] = None
            continue
        if 'choices' in spec:
            valid = isinstance(value, str) and value in spec['choices']
        else:
            valid = (type(value) in (int, float) and spec['min'] <= value <= spec['max']
                     and (type(default) is not int or value == int(value)))
        if not valid or (key == 'patch_size' and value % 2 != 1):
            raise ValueError(f'Invalid value for {spec["label"]}')
        settings[key] = int(value) if type(default) is int else value
    if settings['batch_size'] * settings['patch_size']**2 * 3 > 96 * 1024**2:
        raise ValueError('Reduce the crop width or batch size to fit the detector buffer')
    return settings


def viewer_html(folder, title, back_url='/'):
    report = json.loads((folder / 'calibration.json').read_text(encoding='utf-8'))
    with (folder / 'reconstruction.csv').open(newline='', encoding='utf-8') as file:
        points = [[int(row['frame1']), *(round(float(row[axis]), 6) for axis in ('x', 'y', 'z'))]
                  for row in csv.DictReader(file)]
    points.sort(key=lambda point: point[0])
    offset = report['temporal']['offset_frames']
    start1, start2 = report.get('analysis_first_frames', (0, 0))
    stop1, stop2 = report.get('analysis_stop_frames', (report['camera1']['frames'], report['camera2']['frames']))
    first = max(start1, start2 + offset)
    last = min(stop1, stop2 + offset) - 1
    data = {'points': points, 'fps': report['camera1']['fps'], 'offset': offset,
            'firstFrame': first, 'lastFrame': last, 'camera2': report['spatial']['camera2_center_in_camera1'],
            'minParallaxDeg': report['reconstruction']['options']['min_parallax_deg']}
    comparison = folder / 'parallax-comparison.json'
    if comparison.is_file():
        data['parallaxAlternatives'] = json.loads(comparison.read_text(encoding='utf-8'))
    payload = json.dumps(data, allow_nan=False, separators=(',', ':')).replace('<', '\\u003c')
    units = 'meters' if report['spatial']['baseline_m'] is not None else 'camera baseline units'
    template = (ASSETS / 'viewer.html').read_text(encoding='utf-8')
    nav = f'<a class="back" href="{escape(back_url, quote=True)}">‹ OOrb runs</a>' if back_url else ''
    # Substitute against the template so movie names cannot expand later placeholders.
    markers = {'__RECONSTRUCTION__': payload, '__TITLE__': escape(title), '__UNITS__': units, '__APP_NAV__': nav}
    return re.sub('|'.join(markers), lambda match: markers[match[0]], template)


class RunCancelled(Exception):
    pass


class Runs:
    def __init__(self, options):
        self.options = options
        self.root = options.runs_dir
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = Lock()
        self.jobs = {}
        self.worker = None
        self.process = None
        self.active = None
        self.cancelled = Event()
        for path in self.root.glob('*/run.json'):
            try:
                job = json.loads(path.read_text(encoding='utf-8'))
                if job['id'] == path.parent.name and job['state'] in ('complete', 'failed', 'cancelled'):
                    self.jobs[job['id']] = job
            except (OSError, ValueError, KeyError):
                continue

    def listing(self):
        with self.lock:
            return sorted((job.copy() for job in self.jobs.values()), key=lambda job: job['created'], reverse=True)

    def get(self, job_id):
        with self.lock:
            return self.jobs[job_id].copy()

    def update(self, job_id, **values):
        with self.lock:
            self.jobs[job_id].update(values)

    def start(self, body, *, allow_baseline_units=False):
        if not isinstance(body, dict) or not isinstance(body.get('movies'), list) or len(body['movies']) != 2:
            raise ValueError('Choose two local movie files')
        movies = []
        for value in body['movies']:
            if not isinstance(value, str) or not value.strip():
                raise ValueError('Choose both camera movies')
            path = Path(value.strip()).expanduser().resolve()
            if path.suffix.lower() not in MOVIES or not path.is_file():
                raise ValueError(f'Cannot read movie {path}')
            movies.append(path)
        if movies[0].samefile(movies[1]):
            raise ValueError('Choose a different movie for each camera')
        settings = settings_from(body.get('settings', {}))
        if settings['baseline_m'] is None and not allow_baseline_units:
            raise ValueError('Enter the measured distance between the cameras in meters')

        checkpoints, default = discover_checkpoints(self.options.cnn_dir, self.options.checkpoint)
        if not checkpoints:
            raise ValueError(f'Add a CNN checkpoint to {self.options.cnn_dir} or supply --checkpoint')
        model = body.get('cnn_model', default)
        if not isinstance(model, str) or model not in checkpoints:
            raise ValueError('Choose an available CNN checkpoint. Reload the app to update the list.')
        checkpoint = checkpoints[model]
        model_root = find_model_root(checkpoint, self.options.cnn_model_root, fallback=checkpoints[default])
        cnn = {'name': model, 'checkpoint': str(checkpoint), 'model_root': str(model_root)}

        parent = choose_output_directory(movies[0], body.get('output_directory'))
        with self.lock:
            if self.active is not None:
                raise RuntimeError('A pipeline run is already in progress')
            job_id = uuid4().hex
            name = re.sub(r'[^a-zA-Z0-9._-]+', '-', movies[0].stem).strip('._-')[:48] or 'movie'
            folder = parent / f'oorb-{name}-{job_id[:10]}'
            (self.root / job_id).mkdir()
            folder.mkdir(parents=True)
            job = {'id': job_id, 'created': datetime.now(timezone.utc).isoformat(), 'state': 'running',
                   'stage': 'prepare', 'movies': [path.name for path in movies], 'settings': settings,
                   'cnn_model': model,
                   'output_dir': str(folder), 'frames': [0, 0], 'totals': [0, 0], 'accepted': [None, None],
                   'message': 'Reading movie metadata'}
            self.jobs[job_id] = job
            self.active = job_id
            self.cancelled.clear()
            self.worker = Thread(target=self._run, args=(job_id, folder, movies, settings, cnn), daemon=True)
            self.worker.start()
            return job.copy()

    def cancel(self, job_id):
        with self.lock:
            if self.active != job_id:
                return
            self.cancelled.set()
            self.jobs[job_id]['message'] = 'Stopping the current stage'
            if self.process is not None and self.process.poll() is None:
                try:
                    os.killpg(self.process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass

    def _check_cancelled(self):
        if self.cancelled.is_set():
            raise RunCancelled()

    def _command(self, args, log, on_line):
        with self.lock:
            self._check_cancelled()
            process = subprocess.Popen(args, cwd=PROJECT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       text=True, encoding='utf-8', errors='replace', start_new_session=True)
            self.process = process
        last = ''
        try:
            with process.stdout:
                for raw in process.stdout:
                    log.write(raw)
                    log.flush()
                    if line := raw.strip():
                        last = line
                        on_line(line)
            status = process.wait()
        finally:
            with self.lock:
                self.process = None
        self._check_cancelled()
        if status:
            raise ValueError(last or f'Pipeline process exited with status {status}')

    def _run(self, job_id, folder, movies, settings, cnn):
        try:
            from reconstruct import video_metadata

            meta = [video_metadata(movie) for movie in movies]
            if not math.isclose(meta[0].fps, meta[1].fps, rel_tol=0, abs_tol=1e-5):
                raise ValueError('Temporal calibration requires movies at the same frame rate')
            bounds = [analysis_frame_bounds(video.frames, video.fps, settings['skip_initial_s'],
                                            settings['skip_final_s']) for video in meta]
            totals = [stop - first for first, stop in bounds]
            if min(totals) < 8:
                raise ValueError('At least eight frames must remain in both movies after trimming')
            self.update(job_id, totals=totals)
            (folder / 'settings.json').write_text(json.dumps({'movies': [str(movie) for movie in movies],
                                                             'settings': settings, 'cnn': cnn}, indent=2) + '\n',
                                                   encoding='utf-8')
            with (folder / 'pipeline.log').open('w', encoding='utf-8') as log:
                for index, movie in enumerate(movies, 1):
                    self._detect(job_id, folder, settings, cnn, log, index, movie)
                self.update(job_id, stage='reconstruct', message='Synchronizing, estimating pose, and triangulating')
                command = [sys.executable, '-Bu', str(PROJECT / 'reconstruct.py'),
                           str(folder / 'camera1.csv'), str(folder / 'camera2.csv'),
                           '--video1', str(movies[0]), '--video2', str(movies[1]),
                           '--output', str(folder / 'reconstruction.csv'), '--calibration', str(folder / 'calibration.json')]
                for key, value in settings.items():
                    if (FIELDS[key].get('reconstruction') or FIELDS[key].get('movies')) and value is not None:
                        command.extend(('--' + key.replace('_', '-'), str(value)))
                self._command(command, log, lambda line: self.update(job_id, message=line))
            report = json.loads((folder / 'calibration.json').read_text(encoding='utf-8'))
            self.update(job_id, state='complete', message='Reconstruction complete',
                        points=report['reconstruction']['points'], offset_frames=report['temporal']['offset_frames'],
                        offset_s=report['temporal']['offset_seconds'])
        except RunCancelled:
            self.update(job_id, state='cancelled', message='Run stopped')
        except Exception as error:
            self.update(job_id, state='failed', message=str(error))
        finally:
            try:
                state_folder = self.root / job_id
                pending = state_folder / 'run.json.tmp'
                pending.write_text(json.dumps(self.get(job_id), indent=2) + '\n', encoding='utf-8')
                pending.replace(state_folder / 'run.json')
            finally:
                with self.lock:
                    self.active = None

    def _detect(self, job_id, folder, settings, cnn, log, index, movie):
        self.update(job_id, stage=f'camera{index}', message=f'Opening {movie.name}')
        command = [str(self.options.detector_python), '-Bu', str(PROJECT / 'tests' / 'benchmark_candidates.py'),
                   str(movie), '--progress-interval', '750', '--cnn-python', str(self.options.cnn_python),
                   '--cnn-checkpoint', cnn['checkpoint'], '--cnn-model-root', cnn['model_root'],
                   '--detections-csv', str(folder / f'camera{index}.csv')]
        for key, value in settings.items():
            if not FIELDS[key].get('reconstruction'):
                command.extend(('--' + key.replace('_', '-'), str(value)))

        def progress(line):
            job = self.get(job_id)
            if match := PROGRESS.match(line):
                frames = job['frames'][:]
                frames[index - 1] = int(match[1].replace(',', ''))
                self.update(job_id, frames=frames)
            elif match := CNN_ACCEPTED.match(line):
                accepted = job['accepted'][:]
                accepted[index - 1] = int(match[1].replace(',', ''))
                self.update(job_id, accepted=accepted)
            self.update(job_id, message=line)

        self._command(command, log, progress)


class Handler(BaseHTTPRequestHandler):
    def __init__(self, *args, runs, **kwargs):
        self.runs = runs
        super().__init__(*args, **kwargs)

    def log_message(self, _message, *args):
        # Requests poll job state. Pipeline logs are saved alongside the run.
        pass

    def _send(self, content, media_type, status=200, filename=None):
        if isinstance(content, str):
            content = content.encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', media_type)
        self.send_header('Content-Length', str(len(content)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'")
        if filename:
            self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
        self.end_headers()
        try:
            self.wfile.write(content)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, value, status=200):
        self._send(json.dumps(value, allow_nan=False), 'application/json; charset=utf-8', status)

    def _local(self):
        port = self.server.server_port
        host, origin = self.headers.get('Host'), self.headers.get('Origin')
        if host in {f'127.0.0.1:{port}', f'localhost:{port}'} and origin in (None, f'http://{host}'):
            return True
        self._json({'error': 'Use the local app address'}, 403)
        return False

    def do_GET(self):
        if not self._local():
            return
        request = urlsplit(self.path)
        path = request.path
        try:
            if path in ('/', '/app.css', '/app.js'):
                filename, media = {'/': ('index.html', 'text/html'), '/app.css': ('app.css', 'text/css'),
                                   '/app.js': ('app.js', 'text/javascript')}[path]
                self._send((ASSETS / filename).read_bytes(), media + '; charset=utf-8')
            elif path == '/api/config':
                options = self.runs.options
                models, default_model = discover_checkpoints(options.cnn_dir, options.checkpoint)
                movies = [{ 'name': movie.name, 'path': str(movie.resolve()) }
                          for root in options.movie_root for movie in sorted(root.iterdir())
                          if movie.is_file() and movie.suffix.lower() in MOVIES]
                self._json({'movies': movies, 'fields': FIELDS,
                            'movie_directory': str(options.movie_root[0]),
                            'cnn_models': list(models), 'default_cnn_model': default_model,
                            'cnn_directory': str(options.cnn_dir)})
            elif path == '/api/browse':
                query = parse_qs(request.query)
                self._json(browse_directory(query.get('directory', [str(self.runs.options.movie_root[0])])[0]))
            elif path == '/api/runs':
                self._json(self.runs.listing())
            elif match := re.fullmatch(r'/api/runs/([a-f0-9]{32})', path):
                self._json(self.runs.get(match[1]))
            elif match := re.fullmatch(r'/runs/([a-f0-9]{32})/([a-z0-9.]+)', path):
                self._result(*match.groups())
            else:
                self._json({'error': 'Not found'}, 404)
        except (KeyError, FileNotFoundError):
            self._json({'error': 'Result is not available'}, 404)
        except (OSError, ValueError) as error:
            self._json({'error': str(error)}, 500)

    def _result(self, job_id, name):
        job = self.runs.get(job_id)
        folder = Path(job['output_dir']) if 'output_dir' in job else self.runs.root / job_id
        if name == 'pipeline.log':
            self._send((folder / name).read_bytes(), 'text/plain; charset=utf-8', filename=name)
        elif job['state'] != 'complete':
            self._json({'error': 'Run has no completed reconstruction'}, 409)
        elif name in ('viewer', 'viewer.html'):
            title = ' / '.join(Path(movie).stem for movie in job['movies'])
            self._send(viewer_html(folder, title, '/' if name == 'viewer' else ''), 'text/html; charset=utf-8',
                       filename='oorb-viewer.html' if name == 'viewer.html' else None)
        elif name in RESULT_FILES:
            media = 'text/csv' if name.endswith('.csv') else 'application/json'
            self._send((folder / name).read_bytes(), media + '; charset=utf-8', filename=name)
        else:
            self._json({'error': 'Not found'}, 404)

    def do_POST(self):
        if not self._local():
            return
        path = urlsplit(self.path).path
        try:
            if self.headers.get_content_type() != 'application/json':
                raise ValueError('Expected JSON request')
            size = int(self.headers.get('Content-Length', 0))
            if not 0 < size <= 128 * 1024:
                raise ValueError('Invalid request size')
            body = json.loads(self.rfile.read(size))
            if path == '/api/runs':
                self._json(self.runs.start(body), 202)
            elif match := re.fullmatch(r'/api/runs/([a-f0-9]{32})/cancel', path):
                self.runs.cancel(match[1])
                self._json(self.runs.get(match[1]))
            else:
                self._json({'error': 'Not found'}, 404)
        except ValueError as error:
            self._json({'error': str(error)}, 400)
        except RuntimeError as error:
            self._json({'error': str(error)}, 409)
        except KeyError:
            self._json({'error': 'Run is not available'}, 404)
        except OSError as error:
            self._json({'error': str(error)}, 500)


def add_runtime_arguments(parser):
    parser.add_argument('--checkpoint', type=Path, help='Default PyTorch checkpoint')
    parser.add_argument('--cnn-dir', type=Path, default=PROJECT / 'models', help='Local checkpoint folder')
    parser.add_argument('--detector-python', type=Path, default=Path(sys.executable))
    parser.add_argument('--cnn-python', type=Path, default=Path(sys.executable))
    parser.add_argument('--cnn-model-root', type=Path)
    parser.add_argument('--runs-dir', type=Path, default=PROJECT / 'runs-local')


def prepare_runtime(parser, options):
    options.runs_dir = options.runs_dir.resolve()
    options.cnn_dir = options.cnn_dir.expanduser().resolve()
    if options.cnn_dir.exists() and not options.cnn_dir.is_dir():
        parser.error(f'CNN folder is not a directory: {options.cnn_dir}')
    if options.checkpoint is not None:
        options.checkpoint = options.checkpoint.expanduser().absolute()
        if not options.checkpoint.is_file():
            parser.error(f'Checkpoint does not exist: {options.checkpoint}')
    options.detector_python = options.detector_python.expanduser().absolute()
    options.cnn_python = options.cnn_python.expanduser().absolute()
    if options.cnn_model_root:
        options.cnn_model_root = options.cnn_model_root.expanduser().resolve()
    for path in (options.detector_python, options.cnn_python):
        if not path.is_file():
            parser.error(f'File does not exist: {path}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_runtime_arguments(parser)
    parser.add_argument('--movie-root', action='append', type=Path, help='Local folder listed by the movie picker')
    parser.add_argument('--port', type=int, default=8766)
    options = parser.parse_args()
    prepare_runtime(parser, options)
    movie_default = PROJECT / 'mov' if (PROJECT / 'mov').is_dir() else Path.home()
    options.movie_root = [root.resolve() for root in (options.movie_root or [movie_default])]
    for root in options.movie_root:
        if not root.is_dir():
            parser.error(f'Movie directory does not exist: {root}')
    runs = Runs(options)
    try:
        with ThreadingHTTPServer(('127.0.0.1', options.port), partial(Handler, runs=runs)) as server:
            print(f'OOrb is running at http://127.0.0.1:{server.server_port}/', flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        if runs.active:
            runs.cancel(runs.active)
            runs.worker.join(timeout=10)
    except OSError as error:
        parser.exit(1, f'Could not start OOrb: {error}\n')


if __name__ == '__main__':
    main()
