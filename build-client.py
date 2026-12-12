#!/usr/bin/env python3
"""Apply the reviewed client patch to its pinned base and build Herdr."""
import argparse
import json
import os
from pathlib import Path
import subprocess

from usage_config import load_config


def main():
    root = Path(__file__).resolve().parent
    client = load_config().get('client', {})
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', nargs='?', type=Path, help='Herdr source checkout')
    parser.add_argument('--zig', type=Path, help='Override client.zig_binary for this build')
    parser.add_argument('--test', action='store_true', help='Run client and protocol tests before building')
    args = parser.parse_args()
    source = args.source or (Path(client['source_dir']) if client.get('source_dir') else None)
    if source is None:
        parser.error('Supply a checkout, or configure client.source_dir')
    source = source.expanduser().resolve()
    metadata = json.loads((root / 'client-build.json').read_text())
    head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=source, text=True).strip()
    if head != metadata['base_commit']:
        raise SystemExit('Use the base_commit in client-build.json; this patch is version-specific.')
    zig = str((args.zig or Path(client.get('zig_binary', os.environ.get('ZIG', 'zig')))).expanduser())
    try:
        zig_version = subprocess.check_output([zig, 'version'], text=True).strip()
    except (OSError, subprocess.CalledProcessError) as error:
        raise SystemExit('Cannot run Zig; supply --zig or configure client.zig_binary: ' + str(error)) from None
    if zig_version != metadata['zig_version']:
        raise SystemExit('Herdr ' + metadata['herdr_version'] + ' requires Zig ' + metadata['zig_version'] +
                         '; found ' + zig_version + '. Supply --zig or update client.zig_binary.')
    patch = str(root / 'herdr-client.patch')
    already_applied = subprocess.run(['git', 'apply', '--reverse', '--check', patch], cwd=source,
                                     capture_output=True).returncode == 0
    if not already_applied:
        subprocess.run(['git', 'apply', '--check', patch], cwd=source, check=True)
        subprocess.run(['git', 'apply', patch], cwd=source, check=True)
    env = dict(os.environ, RUSTUP_TOOLCHAIN=client.get('rust_toolchain', metadata['rust_toolchain']))
    env['ZIG'] = zig
    if client.get('macos_sdk'):
        env['HERDR_USAGE_MACOS_SDK'] = str(Path(client['macos_sdk']).expanduser())
        env['PATH'] = str(root / 'build-tools') + os.pathsep + env.get('PATH', '')
    if args.test:
        for suite in ('client::shell', 'protocol::', 'update::tests::usage_client_cannot_replace_itself',
                      'remote::attach::tests::usage_client_is_not_seeded_to_remote_servers'):
            subprocess.run(['cargo', 'test', '--locked', '--bin', 'herdr', suite, '--', '--quiet'],
                           cwd=source, env=env, check=True)
    subprocess.run(['cargo', 'build', '--release', '--locked'], cwd=source, env=env, check=True)
    print('Built:', source / 'target/release/herdr')


if __name__ == '__main__':
    main()
