#!/usr/bin/env python3
"""Preserve native Antigravity config before the first recreation with its mount.

Copies from the running Antigravity container only when the destination is absent or
empty. Existing state is never overwritten. Does not restart or deploy anything.
"""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile


DESTINATION = Path(__file__).resolve().parent / 'data/antigravity-config'
SOURCE = 'antigravity:/root/.config/antigravity/.'


class MigrationError(RuntimeError):
    pass


def docker(arguments, runner):
    try:
        result = runner(['docker', *arguments], capture_output=True, text=True,
                        check=False, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise MigrationError('Docker operation failed; native config was not published') from exc
    if result.returncode:
        # Native output can include private paths or account details.
        raise MigrationError('Docker operation failed; native config was not published')
    return result.stdout.strip()


def preserve(destination=DESTINATION, *, runner=subprocess.run):
    destination = Path(destination)
    if destination.is_symlink() or (destination.exists() and not destination.is_dir()):
        raise MigrationError('native config destination must be a real directory')
    if destination.exists() and any(destination.iterdir()):
        return {'status': 'existing-state-preserved', 'destination': str(destination)}
    identity_args = ['inspect', '--format', '{{.Id}} {{.State.Running}}', 'antigravity']
    original = docker(identity_args, runner)
    if not original.endswith(' true'):
        raise MigrationError('Antigravity must be running for the one-time native config copy')
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix='.antigravity-config-', dir=destination.parent))
    try:
        docker(['cp', SOURCE, str(temporary)], runner)
        if not any(temporary.iterdir()):
            raise MigrationError('native config source was empty; inspect before recreation')
        if docker(identity_args, runner) != original:
            raise MigrationError('Antigravity changed during the copy; inspect before retrying')
        # Renaming a directory cannot replace a file, symlink, or nonempty
        # directory. A destination populated during the copy is preserved.
        try:
            temporary.rename(destination)
        except OSError as exc:
            raise MigrationError('destination changed during the copy; existing state preserved') from exc
        return {'status': 'copied', 'destination': str(destination)}
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)


if __name__ == '__main__':
    try:
        print(json.dumps(preserve()))
    except MigrationError as exc:
        print(json.dumps({'status': 'not-copied', 'error': str(exc)}))
        raise SystemExit(1)
