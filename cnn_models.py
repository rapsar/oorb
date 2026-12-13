"""Discover local CNN checkpoints and their Python model builders."""

from itertools import chain


CHECKPOINT_SUFFIXES = {'.pt', '.pth', '.ckpt'}


def discover_checkpoints(directory, configured=None):
    """Map selector names to checkpoints and return the default selector name."""
    checkpoints = {}
    for path in sorted(directory.rglob('*'), key=lambda item: (str(item).casefold(), item)):
        relative = path.relative_to(directory)
        if (path.suffix.lower() in CHECKPOINT_SUFFIXES and path.is_file()
                and not any(part.startswith('.') for part in relative.parts)):
            checkpoints[relative.as_posix()] = path.resolve()

    if configured is not None and configured.is_file():
        resolved = configured.resolve()
        for name, path in checkpoints.items():
            if path == resolved:
                return checkpoints, name
        name = f'{configured.parent.name}/{configured.name} (configured)'
        return {name: resolved, **checkpoints}, name

    default = 'default.pt' if 'default.pt' in checkpoints else next(iter(checkpoints), None)
    return checkpoints, default


def find_model_root(checkpoint, explicit_root=None, *, fallback=None):
    if explicit_root is not None:
        roots = (explicit_root,)
    else:
        roots = checkpoint.resolve().parents
        if fallback is not None and fallback != checkpoint:
            roots = chain(roots, fallback.resolve().parents)
    for root in roots:
        if (root / 'training' / 'models.py').is_file():
            return root
    raise ValueError('Could not find training/models.py. Set --cnn-model-root to the training project.')
