#!/usr/bin/env python3
"""Launch the Usage UI separately from the upstream Herdr command-line tools."""
import json
import os
from pathlib import Path
import sys


def uses_usage_client(args):
    """Only known UI launches use the private client; other commands stay upstream."""
    if args == ['--usage-client-info']:
        return True
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in ('--session', '--remote', '--remote-keybindings'):
            if index + 1 >= len(args):
                return False  # Let upstream report its own argument error.
            index += 2
        elif arg.startswith(('--session=', '--remote=', '--remote-keybindings=')):
            index += 1
        elif arg == '--handoff':
            index += 1
        else:
            return args[index:index + 2] == ['session', 'attach'] or arg == 'client'
    return True


def main():
    try:
        if sys.argv[1:2] == ['approve']:
            script = Path(__file__).with_name('approval.py')
            os.execv(sys.executable, [sys.executable, str(script), *sys.argv[2:]])
        manifest = json.loads(Path(__file__).with_name('client-install.json').read_text())
        key = 'client_binary' if uses_usage_client(sys.argv[1:]) else 'upstream_binary'
        binary = Path(manifest[key])
        if not binary.is_absolute():
            raise ValueError('Installed executable paths must be absolute')
        if binary.resolve() in (Path(__file__).resolve(), Path(manifest['launcher']).resolve()):
            raise ValueError('Launcher cannot invoke itself')
        os.execv(str(binary), [str(binary), *sys.argv[1:]])
    except (OSError, ValueError, KeyError) as error:
        raise SystemExit('Cannot launch Herdr: ' + str(error) +
                         '. Repair the installation with install-client.py.') from None


if __name__ == '__main__':
    main()
