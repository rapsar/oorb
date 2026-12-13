"""Process a local stereo pair through detection, sync, calibration, and reconstruction."""

import argparse
from pathlib import Path

from local_app import FIELDS, Runs, add_runtime_arguments, prepare_runtime, viewer_html


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    parser.add_argument('camera1', type=Path)
    parser.add_argument('camera2', type=Path)
    parser.add_argument('--output-dir', type=Path, help='Parent folder for results, normally camera 1’s folder')
    add_runtime_arguments(parser)
    scale = parser.add_mutually_exclusive_group(required=True)
    scale.add_argument('--baseline-m', type=float, help='Measured distance between cameras, in meters')
    scale.add_argument('--baseline-units', action='store_true', help='Use one camera separation as the distance unit')
    for name, spec in FIELDS.items():
        if name == 'baseline_m':
            continue
        options = ({'choices': spec['choices']} if 'choices' in spec else {'type': type(spec['default'])})
        parser.add_argument('--' + name.replace('_', '-'), default=spec['default'], help=spec['label'], **options)
    args = parser.parse_args()
    prepare_runtime(parser, args)
    runs = Runs(args)
    params = {key: getattr(args, key) for key in FIELDS}
    try:
        job = runs.start({'movies': [str(args.camera1), str(args.camera2)], 'settings': params,
                          'output_directory': str(args.output_dir) if args.output_dir else None},
                         allow_baseline_units=args.baseline_units)
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f'{error}\n')

    job_id = job['id']
    previous = ''
    try:
        while runs.worker.is_alive():
            job = runs.get(job_id)
            message = job['message']
            if message != previous:
                print(message, flush=True)
                previous = message
            runs.worker.join(timeout=.5)
    except KeyboardInterrupt:
        runs.cancel(job_id)
        runs.worker.join(timeout=10)
        parser.exit(130, 'Run stopped\n')

    job = runs.get(job_id)
    folder = Path(job['output_dir'])
    if job['state'] != 'complete':
        parser.exit(1, f"{job['message']}\nRun folder: {folder}\n")
    title = ' / '.join(Path(movie).stem for movie in job['movies'])
    (folder / 'viewer.html').write_text(viewer_html(folder, title, back_url=''), encoding='utf-8')
    print(f"{job['points']:,} matched 3D detections · Frame offset {job['offset_frames']:+d}\nResults: {folder}")


if __name__ == '__main__':
    main()
