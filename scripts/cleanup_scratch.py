#!/usr/bin/env python3
"""Remove only disposable files placed directly in .edit/render-cache."""
import argparse
from pathlib import Path
import re
import stat


CACHE_NAME = re.compile(r'(?:.+\.(?:npy|pcm)|sb_\d+_(?:pre|flash|post)\.png)', re.I)


def _ordinary(path, kind):
    try:
        info = path.lstat()
    except OSError:
        return False
    return (kind(info.st_mode)
            and not getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def fmt_bytes(n: int) -> str:
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024 or unit == 'GB':
            return f'{n:.2f} {unit}' if unit != 'B' else f'{n} B'
        n /= 1024.0
    return f'{n:.2f} GB'


def find_cleanup_targets(workspace: Path):
    # No recursive traversal, links, junctions, arbitrary scratch folders or project files.
    edit = workspace.resolve() / '.edit'
    cache = edit / 'render-cache'
    if not _ordinary(edit, stat.S_ISDIR) or not _ordinary(cache, stat.S_ISDIR):
        return []
    return sorted(p for p in cache.iterdir()
                  if CACHE_NAME.fullmatch(p.name) and _ordinary(p, stat.S_ISREG))


def run_cleanup(workspace: Path, apply: bool = False):
    workspace = workspace.resolve()
    targets = find_cleanup_targets(workspace)
    total_bytes = 0
    mode_tag = 'APPLY' if apply else 'DRY-RUN'
    print(f'=== WORKSPACE SCRATCH CLEANUP ({mode_tag}) ===')
    print(f'  Workspace: {workspace.resolve()}')
    print('  Only .edit/render-cache/ (direct, recognized cache files)')
    if not targets:
        print('  Nothing to clean.')
        return {'removed': [], 'bytes': 0, 'targets': []}

    removed = []
    for t in targets:
        sz = t.lstat().st_size
        total_bytes += sz
        print(f'  [FILE] {t.relative_to(workspace)} ({fmt_bytes(sz)})')
        if apply:
            if t.resolve().parent != workspace / '.edit' / 'render-cache' or not _ordinary(t, stat.S_ISREG):
                raise RuntimeError(f'Cache path changed during cleanup: {t}')
            t.unlink()
            removed.append(str(t))

    verb = 'Freed' if apply else 'Would free'
    print(f'  {verb}: {fmt_bytes(total_bytes)} across {len(targets)} item(s).')
    return {'removed': removed, 'bytes': total_bytes, 'targets': [str(t) for t in targets]}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--workspace', type=Path, default=Path.cwd())
    ap.add_argument('--apply', action='store_true', help='Actually delete scratch targets (default is dry-run)')
    args = ap.parse_args()
    run_cleanup(args.workspace, apply=args.apply)


if __name__ == '__main__':
    main()
