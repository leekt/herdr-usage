#!/usr/bin/env python3
"""Install a reviewed patched client atomically, retaining a backup."""
import argparse
import datetime
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from usage_config import load_config


def main():
    client = load_config().get('client', {})
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('binary', nargs='?', type=Path, help='Built Herdr binary')
    parser.add_argument('--target', type=Path, default=Path(client.get('install_path', '~/.local/bin/herdr')).expanduser())
    args = parser.parse_args()
    source = args.binary
    if source is None and client.get('source_dir'):
        source = Path(client['source_dir']).expanduser() / 'target/release/herdr'
    if source is None or not source.is_file():
        parser.error('Supply a built binary, or configure client.source_dir')
    result = subprocess.run([str(source.resolve()), '--version'], check=True, capture_output=True, text=True)
    if not result.stdout.startswith('herdr 0.9.0'):
        raise SystemExit('Unexpected build version: ' + result.stdout.strip())
    target = args.target.expanduser().resolve()
    backup = Path.home() / '.local/state/herdr-usage/backups' / datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    backup.mkdir(parents=True, mode=0o700)
    if target.exists():
        shutil.copy2(target, backup / 'herdr')
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.herdr-usage-', dir=target.parent)
    os.close(fd)
    try:
        shutil.copy2(source, temporary)
        os.chmod(temporary, 0o755)
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    print('Installed custom client:', target)
    print('Backup directory:', backup)
    print('Reattach the client: Ctrl+B, then q; then run herdr. Servers keep running.')


if __name__ == '__main__':
    main()
