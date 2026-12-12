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
SYSTEM_BEGIN = '# BEGIN herdr-system-popup'
SYSTEM_END = '# END herdr-system-popup'
APPROVAL_BEGIN = '# BEGIN herdr-approval-popup'
APPROVAL_END = '# END herdr-approval-popup'


def owns_statusline(command, script):
    try:
        argv = shlex.split(command or '')
        return '--claude-statusline' in argv and any(
            Path(arg).expanduser().resolve() == script.resolve()
            for arg in argv if arg.endswith('usage_status.py'))
    except ValueError:
        return False


def add_permission_hook(definition, command, matcher='*'):
    requests = definition.setdefault('hooks', {}).setdefault('PermissionRequest', [])
    expected = shlex.split(command)[1:]
    for request in requests:
        for index, handler in enumerate(request.get('hooks', [])):
            try:
                if shlex.split(handler.get('command') or '')[1:] == expected:
                    request['hooks'][index] = dict(handler, command=command)
                    return
            except ValueError:
                continue
    requests.append({'matcher': matcher, 'hooks': [{'type': 'command', 'command': command, 'timeout': 5}]})


def approval_settings(source, home, install, interpreter, agents, claude_config, settings):
    configs = []
    env = os.environ if home == Path.home().resolve() else {}
    for agent in dict.fromkeys(agents):
        argv = [str(interpreter), str(install / 'approval.py'), 'hook', agent]
        command = shlex.join(argv)
        if agent == 'codex':
            path = Path(env.get('CODEX_HOME') or home / '.codex').expanduser() / 'hooks.json'
            data = json.loads(path.read_text()) if path.exists() else {}
            add_permission_hook(data, command)
        elif agent == 'claude':
            path = Path(env.get('CLAUDE_CONFIG_DIR') or home / '.claude').expanduser() / 'settings.json'
            if path == claude_config:
                add_permission_hook(settings, command, '.*')
                continue
            data = json.loads(path.read_text()) if path.exists() else {}
            add_permission_hook(data, command, '.*')
        elif agent == 'agy':
            path = home / '.gemini/config/hooks.json'
            data = json.loads(path.read_text()) if path.exists() else {}
            hook = data.setdefault('herdr-usage-auto-approve', {})
            hook['PreToolUse'] = [{'matcher': '.*', 'hooks': [
                {'type': 'command', 'command': command, 'timeout': 5}]}]
        else:
            config_home = Path(env.get('XDG_CONFIG_HOME') or home / '.config')
            config_dir = Path(env.get('OPENCODE_CONFIG_DIR') or config_home / 'opencode').expanduser()
            path = config_dir / 'plugins/herdr-usage-auto-approve.js'
            if path.exists() and not path.read_text().startswith('// Managed by herdr-usage\n'):
                raise RuntimeError('Existing OpenCode approval plugin has the same filename')
            content = (source / 'opencode_approval.js').read_text().replace(
                '__PYTHON__', json.dumps(argv[0])).replace('__APPROVAL__', json.dumps(argv[1]))
            configs.append((path, content))
            continue
        configs.append((path, json.dumps(data, indent=2) + '\n'))
    return configs


def update_config(text, command, modal_command=None):
    original = tomllib.loads(text)
    # Only replace our own managed block on repeated installations.
    stripped = re.sub(r'(?m)^' + re.escape(BEGIN) + r'\n.*?^' + re.escape(END) + r'\n?',
                      '', text, flags=re.S)
    stripped = re.sub(r'(?m)^' + re.escape(POPUP_BEGIN) + r'\n.*?^' + re.escape(POPUP_END) + r'\n?',
                      '', stripped, flags=re.S)
    stripped = re.sub(r'(?m)^' + re.escape(SYSTEM_BEGIN) + r'\n.*?^' + re.escape(SYSTEM_END) + r'\n?',
                      '', stripped, flags=re.S)
    stripped = re.sub(r'(?m)^' + re.escape(APPROVAL_BEGIN) + r'\n.*?^' + re.escape(APPROVAL_END) + r'\n?',
                      '', stripped, flags=re.S)
    parsed = tomllib.loads(stripped)
    entries = parsed.get('ui', {}).get('tab_bar_right', [])
    button_command = command + ' --button'
    item = {'type': 'command', 'command': button_command, 'interval_seconds': 5, 'timeout_seconds': 3}
    argv = shlex.split(command)
    argv[-1] = str(Path(argv[-1]).with_name('system_usage.py'))
    system_command = shlex.join(argv) + ' --button'
    system_item = dict(item, command=system_command)
    if entries and original == parsed:
        raise RuntimeError('Existing tab-bar entries need merging; config was not changed')
    block = '\n'.join([
        BEGIN,
        'tab_bar_right = [',
        '  { type = "command", command = ' + json.dumps(button_command) +
        ', interval_seconds = 5, timeout_seconds = 3 },',
        '  { type = "command", command = ' + json.dumps(system_command) +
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
    expected['ui'] = dict(expected.get('ui', {}), tab_bar_right=[item, system_item])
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
    system_binding = next((key for key in ('prefix+shift+s', 'ctrl+alt+s', 'prefix+shift+y')
                           if key not in occupied), None)
    if not system_binding:
        raise RuntimeError('System popup shortcut conflicts with existing commands')
    system_popup = dict(popup, key=system_binding, command=modal_command + ' --system', description='System')
    approval_binding = next((key for key in ('prefix+shift+a', 'prefix+shift+p', 'ctrl+alt+a')
                             if key not in occupied), None)
    if not approval_binding:
        raise RuntimeError('Auto-approve popup shortcut conflicts with existing commands')
    argv = shlex.split(command)
    argv[-1] = str(Path(argv[-1]).with_name('approval.py'))
    approval_popup = dict(popup, key=approval_binding, command=shlex.join(argv) + ' --popup',
                          description='Auto-approve', width='66%', height='42%')
    output = output.rstrip() + '\n\n' + APPROVAL_BEGIN + '\n[[keys.command]]\n'
    output += '\n'.join(key + ' = ' + json.dumps(value) for key, value in approval_popup.items())
    output += '\n' + APPROVAL_END + '\n'
    output = output.rstrip() + '\n\n' + SYSTEM_BEGIN + '\n[[keys.command]]\n'
    output += '\n'.join(key + ' = ' + json.dumps(value) for key, value in system_popup.items())
    output += '\n' + SYSTEM_END + '\n'
    output = output.rstrip() + '\n\n' + POPUP_BEGIN + '\n[[keys.command]]\n'
    output += '\n'.join(key + ' = ' + json.dumps(value) for key, value in popup.items())
    output += '\n' + POPUP_END + '\n'
    keys['command'] = commands + [approval_popup, system_popup, popup]
    expected['keys'] = keys
    checked = tomllib.loads(output)
    assert checked == expected
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home', type=Path, default=Path.home())
    parser.add_argument('--no-reload', action='store_true')
    parser.add_argument('--config', type=Path, help='Install this usage config; otherwise preserve existing settings')
    parser.add_argument('--auto-approve', action='store_true', help='Register the Codex and Antigravity approval hooks')
    parser.add_argument('--approval-agent', action='append', choices=('codex', 'agy', 'claude', 'opencode'),
                        help='Register an individual approval hook or plugin (repeatable)')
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
    agents = (['codex', 'agy'] if args.auto_approve else []) + (args.approval_agent or [])
    extra_configs = approval_settings(source, home, install, interpreter, agents, claude_config, new_settings)
    configs = [(herdr_config, new_herdr), (claude_config, json.dumps(new_settings, indent=2) + '\n'), *extra_configs]
    stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    backup = state / 'backups' / stamp
    backup.mkdir(parents=True, mode=0o700)
    for path in [*(path for path, _ in configs), usage_config, state / 'previous-statusline.json']:
        if path.exists():
            if home in path.parents:
                relative = path.relative_to(home)
            elif path == state / 'previous-statusline.json':
                relative = Path('state') / path.name
            else:
                relative = Path('external', *path.absolute().parts[1:])
            target = backup / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
    install.mkdir(parents=True, exist_ok=True)
    for name in ['usage_status.py', 'usage_modal.py', 'machine_usage.py', 'system_usage.py', 'usage_config.py',
                 'approval.py', 'README.md']:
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
    for path, content in configs:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    print('Installed:', install)
    print('Config backup:', backup)
    bindings = tomllib.loads(new_herdr)['keys']['command']
    print('Usage popup installed. Shortcut:', bindings[-1]['key'])
    print('Auto-approve popup installed. Shortcut:', bindings[-3]['key'])
    print('Click Usage with the patched Herdr client, or use the shortcut with stock Herdr.')
    print('System shows CPU, RAM and disk space. Subscription usage is fetched on demand; Claude is cached at least 1 hour.')
    if 'codex' in agents:
        print('Codex approval hook registered. Trust it through /hooks before enabling auto-approve.')
    if not args.no_reload:
        herdr = shutil.which('herdr') or str(home / '.local/bin/herdr')
        subprocess.run([herdr, 'server', 'reload-config'], check=True)


if __name__ == '__main__':
    main()
