#!/usr/bin/env python3
"""Install a protected Usage client and launcher without replacing stock Herdr."""
import argparse
import datetime
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

from usage_config import load_config


BEGIN = '# BEGIN herdr-usage-launcher'
END = '# END herdr-usage-launcher'


def update_shell_config(text, launcher):
    stripped = re.sub(r'(?m)^' + re.escape(BEGIN) + r'\n.*?^' + re.escape(END) + r'\n?',
                      '', text, flags=re.S)
    if re.search(r'(?m)^\s*(?:alias\s+herdr=|(?:function\s+)?herdr\s*(?:\(\))?\s*\{)', stripped):
        raise ValueError('Existing herdr shell override needs merging; shell config was not changed')
    return stripped.rstrip() + '\n\n' + BEGIN + '\n' + \
        'herdr() { ' + shlex.quote(str(launcher)) + ' "$@"; }\n' + END + '\n'


def atomic_copy(source, target, mode):
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.herdr-usage-', dir=target.parent)
    os.close(fd)
    try:
        shutil.copyfile(source, temporary)
        os.chmod(temporary, mode)
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main():
    root = Path(__file__).resolve().parent
    config = load_config()
    client = config.get('client', {})
    data = Path.home() / '.local/share/herdr-usage'
    manifest_path = data / 'client-install.json'
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('binary', nargs='?', type=Path, help='Built, update-protected Usage client')
    parser.add_argument('--target', type=Path,
                        default=Path(client.get('install_path', str(data / 'client/herdr'))))
    parser.add_argument('--upstream', type=Path, help='Stock Herdr executable; never replaced')
    parser.add_argument('--launcher', type=Path, default=Path.home() / '.local/bin/herdr-usage')
    parser.add_argument('--shell-rc', type=Path, help='Route the interactive herdr command through the launcher')
    parser.add_argument('--dry-run', action='store_true', help='Validate and show installation paths without writing')
    args = parser.parse_args()
    source = args.binary
    if source is None and client.get('source_dir'):
        source = Path(client['source_dir']) / 'target/release/herdr'
    if source is None or not source.expanduser().is_file():
        parser.error('Supply a built binary, or configure client.source_dir')
    source = source.expanduser().resolve()
    metadata = json.loads((root / 'client-build.json').read_text())
    result = subprocess.run([str(source), '--usage-client-info'], capture_output=True, text=True, timeout=10)
    try:
        info = json.loads(result.stdout)
        valid = (result.returncode == 0 and info.get('usage_patch') == 2
                 and info.get('self_update_disabled') is True
                 and info.get('herdr_version') == metadata['herdr_version'])
    except (ValueError, AttributeError):
        valid = False
    if not valid:
        raise SystemExit('Expected the protected Usage client for Herdr ' + metadata['herdr_version'] +
                         '; rebuild with build-client.py. Stock or unprotected clients cannot be installed.')
    try:
        recorded_upstream = json.loads(manifest_path.read_text()).get('upstream_binary')
    except (OSError, ValueError, AttributeError):
        recorded_upstream = None
    # PATH may now resolve a shell wrapper that calls the managed launcher.
    upstream_value = (args.upstream or client.get('upstream_binary') or
                      (shutil.which(config['herdr_binary']) if 'herdr_binary' in config else None) or
                      (shutil.which(recorded_upstream) if isinstance(recorded_upstream, str) else None) or
                      shutil.which('herdr'))
    if not upstream_value:
        parser.error('Install stock Herdr first, or supply --upstream')
    # Keep the stable command path: package managers retarget this symlink on update.
    upstream = Path(upstream_value).expanduser().absolute()
    if not upstream.is_file() or not os.access(upstream, os.X_OK):
        parser.error('--upstream must be an executable stock Herdr binary')
    target = args.target.expanduser().resolve()
    launcher = args.launcher.expanduser().resolve()
    script = data / 'client_launcher.py'
    shell_rc = args.shell_rc.expanduser().resolve() if args.shell_rc else None
    destinations = [target, launcher, script.resolve(), manifest_path.resolve()]
    if shell_rc:
        destinations.append(shell_rc)
    if len(set(destinations)) != len(destinations) or upstream.resolve() in destinations:
        parser.error('Usage installation paths must be separate from each other and from stock Herdr; '
                     'remove an old client.install_path pointing at ~/.local/bin/herdr')
    if launcher.exists() and '# herdr-usage launcher' not in launcher.read_text(errors='replace'):
        parser.error('Launcher path contains an unmanaged file; choose another --launcher')
    shell_text = None
    if shell_rc:
        try:
            shell_text = update_shell_config(shell_rc.read_text() if shell_rc.exists() else '', launcher)
        except ValueError as error:
            parser.error(str(error))
    manifest = dict(client_binary=str(target), upstream_binary=str(upstream),
                    launcher=str(launcher), herdr_version=metadata['herdr_version'])
    print('Usage client:', target)
    print('Usage launcher:', launcher)
    print('Stock Herdr (preserved):', upstream)
    if shell_rc:
        print('Shell integration:', shell_rc)
    if args.dry_run:
        return

    backup = Path.home() / '.local/state/herdr-usage/backups' / datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    backup.mkdir(parents=True, mode=0o700)
    for name, path in [('client', target), ('launcher', launcher), ('client_launcher.py', script),
                       ('client-install.json', manifest_path), ('shell-rc', shell_rc)]:
        if path and path.exists():
            shutil.copy2(path, backup / name)
    with tempfile.TemporaryDirectory(prefix='herdr-usage-install-') as tmp:
        staging = Path(tmp)
        (staging / 'manifest').write_text(json.dumps(manifest, indent=2) + '\n')
        (staging / 'launcher').write_text('#!/bin/sh\n# herdr-usage launcher\nexec ' +
                                        shlex.join([sys.executable, str(script)]) + ' "$@"\n')
        atomic_copy(source, target, 0o755)
        atomic_copy(root / 'client_launcher.py', script, 0o644)
        atomic_copy(staging / 'manifest', manifest_path, 0o600)
        atomic_copy(staging / 'launcher', launcher, 0o755)
        if shell_rc:
            (staging / 'shell-rc').write_text(shell_text)
            mode = shell_rc.stat().st_mode & 0o777 if shell_rc.exists() else 0o644
            atomic_copy(staging / 'shell-rc', shell_rc, mode)
    print('Backup directory:', backup)
    command = 'herdr' if shell_rc else shlex.quote(str(launcher))
    if shell_rc:
        print('Keep using herdr. For an already-open shell, run: source ' + shlex.quote(str(shell_rc)))
    print('Reattach: Ctrl+B, then q; then run ' + command + '. Servers keep running.')
    print(command + ' update preserves Usage. Client UI upgrades are managed separately.')


if __name__ == '__main__':
    main()
