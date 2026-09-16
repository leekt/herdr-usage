#!/usr/bin/env python3
"""Install the same native Herdr usage bar on this machine or a copied bundle."""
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
try:
    import tomllib
except ModuleNotFoundError:
    import _tomli as tomllib

from usage_config import load_config

BEGIN = '# BEGIN herdr-usage-status'
END = '# END herdr-usage-status'
POPUP_BEGIN = '# BEGIN herdr-usage-popup'
POPUP_END = '# END herdr-usage-popup'


def owns_statusline(command, script):
    try:
        argv = shlex.split(command or '')
        return '--claude-statusline' in argv and any(
            Path(arg).expanduser().resolve() == script.resolve()
            for arg in argv if arg.endswith('usage_status.py'))
    except ValueError:
        return False


def update_config(text, command, modal_command=None):
    original = tomllib.loads(text)
    # Only replace our own managed block on repeated installations.
    stripped = re.sub(r'(?m)^' + re.escape(BEGIN) + r'\n.*?^' + re.escape(END) + r'\n?',
                      '', text, flags=re.S)
    stripped = re.sub(r'(?m)^' + re.escape(POPUP_BEGIN) + r'\n.*?^' + re.escape(POPUP_END) + r'\n?',
                      '', stripped, flags=re.S)
    parsed = tomllib.loads(stripped)
    entries = parsed.get('ui', {}).get('tab_bar_right', [])
    button_command = command + ' --button'
    item = {'type': 'command', 'command': button_command, 'interval_seconds': 5, 'timeout_seconds': 3}
    if entries and original == parsed:
        raise RuntimeError('Existing tab-bar entries need merging; config was not changed')
    block = '\n'.join([
        BEGIN,
        'tab_bar_right = [',
        '  { type = "command", command = ' + json.dumps(button_command) +
        ', interval_seconds = 5, timeout_seconds = 3 },',
        ']',
        END,
        '',
    ])
    match = re.search(r'(?m)^\[ui\][ \t]*$', stripped)
    if match:
        output = stripped[:match.end()] + '\n' + block + stripped[match.end():].lstrip('\n')
    else:
        output = stripped.rstrip() + '\n\n[ui]\n' + block
    expected = dict(parsed)
    expected['ui'] = dict(expected.get('ui', {}), tab_bar_right=[item])
    keys = dict(expected.get('keys', {}))
    commands = list(keys.get('command', []))
    occupied = {entry.get('key') for entry in commands}
    binding = next((key for key in ('prefix+u', 'prefix+shift+u', 'ctrl+alt+u')
                    if key not in occupied), None)
    if not binding:
        raise RuntimeError('Usage popup shortcut conflicts with existing commands')
    if modal_command is None:
        argv = shlex.split(command)
        argv[-1] = str(Path(argv[-1]).with_name('usage_modal.py'))
        modal_command = shlex.join(argv) + ' --session'
    popup = dict(key=binding, command=modal_command, type='popup',
                 description='Usage', width='90%', height='85%')
    output = output.rstrip() + '\n\n' + POPUP_BEGIN + '\n[[keys.command]]\n'
    output += '\n'.join(key + ' = ' + json.dumps(value) for key, value in popup.items())
    output += '\n' + POPUP_END + '\n'
    keys['command'] = commands + [popup]
    expected['keys'] = keys
    checked = tomllib.loads(output)
    assert checked == expected
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home', type=Path, default=Path.home())
    parser.add_argument('--no-reload', action='store_true')
    parser.add_argument('--config', type=Path, help='Install this usage config; otherwise preserve existing settings')
    args = parser.parse_args()
    home = args.home.expanduser().resolve()
    source = Path(__file__).resolve().parent
    install = home / '.local/share/herdr-usage'
    herdr_config = home / '.config/herdr/config.toml'
    claude_config = home / '.claude/settings.json'
    usage_config = home / '.config/herdr-usage/config.toml'
    config_source = args.config.expanduser() if args.config else (
        usage_config if usage_config.exists() else source / 'config.example.toml')
    config_text = config_source.read_text()
    settings_config = load_config(config_source)
    state_value = settings_config.get('state_dir', str(home / '.local/state/herdr-usage'))
    state = home / state_value[2:] if state_value.startswith('~/') else Path(state_value).expanduser()
    # Keep the interpreter that actually launched and validated the installer.
    # SSH's PATH may resolve a different (or older) Python than this process.
    interpreter = Path(sys.executable)
    command = shlex.quote(str(interpreter)) + ' ' + shlex.quote(str(install / 'usage_status.py'))
    old_herdr = herdr_config.read_text() if herdr_config.exists() else ''
    new_herdr = update_config(old_herdr, command)
    settings = json.loads(claude_config.read_text()) if claude_config.exists() else {}
    previous = settings.get('statusLine', {})
    status_command = command + ' --claude-statusline'
    new_settings = dict(settings)
    new_settings['statusLine'] = dict(previous, type='command', command=status_command)
    stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    backup = state / 'backups' / stamp
    backup.mkdir(parents=True, mode=0o700)
    for path in [herdr_config, claude_config, usage_config, state / 'previous-statusline.json']:
        if path.exists():
            relative = path.relative_to(home) if home in path.parents else Path('state') / path.name
            target = backup / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
    install.mkdir(parents=True, exist_ok=True)
    for name in ['usage_status.py', 'usage_modal.py', 'machine_usage.py', 'usage_config.py', 'README.md']:
        shutil.copy2(source / name, install / name)
    # Vendored files may be read-only; replace the tree instead of overwriting in place.
    shutil.rmtree(install / '_tomli', ignore_errors=True)
    shutil.copytree(source / '_tomli', install / '_tomli',
                    ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    if args.config or not usage_config.exists():
        usage_config.parent.mkdir(parents=True, exist_ok=True)
        usage_config.write_text(config_text)
        usage_config.chmod(0o600)
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    state.chmod(0o700)
    if not owns_statusline(previous.get('command'), install / 'usage_status.py'):
        target = state / 'previous-statusline.json'
        target.write_text(json.dumps(previous, indent=2) + '\n')
        target.chmod(0o600)
    for path, content in [(herdr_config, new_herdr),
                          (claude_config, json.dumps(new_settings, indent=2) + '\n')]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    print('Installed:', install)
    print('Config backup:', backup)
    print('Usage popup installed. Shortcut:', tomllib.loads(new_herdr)['keys']['command'][-1]['key'])
    print('Click Usage with the patched Herdr client, or use the shortcut with stock Herdr.')
    print('Usage is checked every 60 seconds.')
    if not args.no_reload:
        herdr = shutil.which('herdr') or str(home / '.local/bin/herdr')
        subprocess.run([herdr, 'server', 'reload-config'], check=True)
        subprocess.run([str(interpreter), str(install / 'usage_status.py'), '--refresh'], check=True)


if __name__ == '__main__':
    main()
