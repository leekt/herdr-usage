#!/usr/bin/env python3
"""Time-limited tool approvals for a local or saved SSH Herdr session."""
import argparse
import curses
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import time

import usage_status as usage
from usage_config import tomllib

PRIMARY_AGENTS = ('codex', 'agy')
AGENTS = (*PRIMARY_AGENTS, 'claude', 'opencode')


def session_socket(path):
    try:
        socket = Path(path).resolve(strict=True)
        info = socket.stat()
    except (OSError, RuntimeError):
        return None
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
        return None
    return socket, info


def approval_file(socket, info, agent):
    # Bind the approval to the running server instance as well as its socket path.
    key = f'{socket}:{info.st_dev}:{info.st_ino}:{info.st_ctime_ns}'
    return usage.STATE / 'approvals' / (hashlib.sha256(key.encode()).hexdigest() + f'-{agent}.json')


def active_until(path, now):
    expires = usage.timestamp(usage.read_json(path).get('expires_at'))
    return expires if expires and expires > now else None


def hook_expiry(agent):
    if os.environ.get('HERDR_ENV') != '1' or not os.environ.get('HERDR_PANE_ID'):
        return None
    socket = session_socket(os.environ.get('HERDR_SOCKET_PATH', ''))
    return active_until(approval_file(*socket, agent), time.time()) if socket else None


def hook_decision(agent, payload):
    if agent == 'agy':
        tool = usage.json_object(payload.get('toolCall')).get('name')
        return {'decision': 'auto_approve' if (
            payload.get('hookEventName', 'PreToolUse') == 'PreToolUse' and payload.get('conversationId')
            and isinstance(tool, str) and tool
            and tool not in ('ask_user', 'ask_user_question', 'request_user_input', 'exit_plan_mode')
            and hook_expiry(agent)
        ) else 'allow'}
    tool = payload.get('tool_name')
    if (payload.get('hook_event_name') != 'PermissionRequest' or not payload.get('session_id')
            or not isinstance(tool, str) or not tool or tool in ('AskUserQuestion', 'ExitPlanMode', 'EnterPlanMode')
            or not hook_expiry(agent)):
        return {}
    return {'hookSpecificOutput': {'hookEventName': 'PermissionRequest', 'decision': {'behavior': 'allow'}}}


def herdr_json(*args):
    binary = (usage.CONFIG.get('herdr_binary') or os.environ.get('HERDR_BIN_PATH')
              or shutil.which('herdr') or str(Path.home() / '.local/bin/herdr'))
    try:
        result = subprocess.run([binary, *args, '--json'], stdin=subprocess.DEVNULL, capture_output=True,
                                check=True, text=True, timeout=5)
        return json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise RuntimeError('Could not read the Herdr session or machine list') from None


def local_socket(session):
    if session is None and (os.environ.get('HERDR_ENV') == '1' or os.environ.get('HERDR_ACTIVE_PANE_ID')):
        socket = session_socket(os.environ.get('HERDR_SOCKET_PATH', ''))
        if socket:
            return socket
        raise RuntimeError('This Herdr pane has no live session socket')
    name = session or 'default'
    rows = usage.json_object(herdr_json('session', 'list')).get('sessions')
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and row.get('name') == name and row.get('running'):
            socket = session_socket(row.get('socket_path') or '')
            if socket:
                return socket
    raise RuntimeError(f'Herdr session {name!r} is unavailable')


def remote_action(machine, session, action, minutes, agents):
    rows = herdr_json('machine', 'list')
    profiles = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    matches = [row for row in profiles if row.get('id') == machine]
    if not matches:
        matches = [row for row in profiles if row.get('label') == machine]
    if len(matches) != 1 or matches[0].get('enabled') is not True:
        raise RuntimeError('Choose an enabled saved Herdr machine by ID or unique label')
    profile = matches[0]
    target, name = profile.get('target'), session or profile.get('session')
    if (not isinstance(target, str) or not target or target.startswith('-')
            or any(char.isspace() or ord(char) < 32 for char in target) or not isinstance(name, str) or not name):
        raise RuntimeError('Saved machine has no valid SSH target and session')
    args = [action, '--session', name, '--minutes', str(minutes)]
    for agent in agents:
        args.extend(['--agent', agent])
    remote = 'python3 "$HOME/.local/share/herdr-usage/approval.py" ' + shlex.join(args)
    command = [usage.CONFIG.get('ssh_binary', 'ssh'), '-T', '-o', 'BatchMode=yes', '-o',
               'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=6', '--', target, remote]
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                check=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError('Auto-approve could not be updated or read over SSH. Check the remote collector and session.') from None
    return result.stdout.strip()


def codex_hook_warning():
    home = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex').expanduser()
    path = home / 'hooks.json'
    try:
        with (home / 'config.toml').open('rb') as stream:
            config = tomllib.load(stream)
    except FileNotFoundError:
        config = {}
    except (OSError, ValueError):
        return 'Check hook settings in Codex /hooks'
    features = config.get('features', {})
    if features.get('hooks', features.get('codex_hooks')) is False:
        return 'Hooks disabled in Codex config'
    states = config.get('hooks', {}).get('state', {})
    requests = usage.read_json(path).get('hooks', {}).get('PermissionRequest', [])
    for index, group in enumerate(requests):
        for position, handler in enumerate(group.get('hooks', [])):
            try:
                command = shlex.split(handler.get('command') or '')
            except ValueError:
                continue
            if command[1:] != [str(Path(__file__).resolve()), 'hook', 'codex']:
                continue
            state = states.get(f'{path}:permission_request:{index}:{position}', {})
            if state.get('enabled') is False:
                return 'Hook disabled · enable it in Codex /hooks'
            if not state.get('trusted_hash'):
                return 'Review the Herdr hook in Codex /hooks'
            return None
    return 'Register the hook with install.py --auto-approve'


def local_action(session, action, minutes, agents):
    socket = local_socket(session)
    paths = {agent: approval_file(*socket, agent) for agent in agents}
    now = time.time()
    if action != 'status':
        directory = usage.STATE / 'approvals'
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        with (directory / '.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for path in paths.values():
                if action == 'on' or (action == 'toggle' and not active_until(path, now)):
                    usage.save_json(path, {'expires_at': now + minutes * 60})
                else:
                    path.unlink(missing_ok=True)
    lines = []
    for agent, path in paths.items():
        until = active_until(path, now)
        if agent == 'codex':
            warning = codex_hook_warning()
            if warning:
                lines.append('codex ' + ('timer set' if until else 'off') + ' · ' + warning)
                continue
        lines.append(agent + (f' auto-approve is on for {max(1, round((until - now) / 60))} more minute(s)'
                             if until else ' auto-approve is off'))
    return '\n'.join(lines)


def approval_popup(screen):
    curses.curs_set(0)
    screen.timeout(1000)
    choices = {ord('c'): 'codex', ord('g'): 'agy'}
    error = ''
    while True:
        try:
            status = local_action(None, 'status', 30, PRIMARY_AGENTS).splitlines()
            status = [line.replace('codex ', 'Codex ', 1).replace('agy ', 'Antigravity ', 1) for line in status]
        except (OSError, RuntimeError) as problem:
            status = [str(problem)]
        screen.erase()
        height, width = screen.getmaxyx()
        lines = ['Auto-approve · This Herdr session', '', *status, '',
                 'c Codex   g Antigravity   Esc/q close',
                 'Each toggle turns approval on for 30 min or off.']
        if error:
            lines.append(error)
        for row, line in enumerate(lines[:height]):
            try:
                screen.addnstr(row, 1, line, max(0, width - 2), curses.A_BOLD if row == 0 else 0)
            except curses.error:
                pass
        screen.refresh()
        key = screen.getch()
        if key in (27, ord('q')):
            return
        if key in choices:
            try:
                local_action(None, 'toggle', 30, (choices[key],))
                error = ''
            except (OSError, RuntimeError) as problem:
                error = str(problem)


def main():
    if sys.argv[1:] == ['--popup']:
        curses.wrapper(approval_popup)
        return
    if sys.argv[1:2] == ['hook'] and sys.argv[2:] in [['codex'], ['agy'], ['claude']]:
        try:
            payload = usage.json_object(json.load(sys.stdin))
        except ValueError:
            payload = {}
        print(json.dumps(hook_decision(sys.argv[2], payload)))
        return
    if sys.argv[1:] == ['check', 'opencode']:
        if hook_expiry('opencode'):
            print('allow')
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('on', 'off', 'status', 'toggle'))
    parser.add_argument('--machine', help='Saved SSH machine ID or label')
    parser.add_argument('--session', help='Herdr session name')
    parser.add_argument('--minutes', type=int, default=30, help='How long to enable approvals (default 30)')
    parser.add_argument('--agent', choices=AGENTS, action='append',
                        help='Select an agent (repeatable). By default on enables Codex and agy.')
    args = parser.parse_args()
    if args.minutes < 1 or args.minutes > 1440:
        parser.error('--minutes must be between 1 and 1440')
    agents = tuple(dict.fromkeys(args.agent)) if args.agent else (PRIMARY_AGENTS if args.action in ('on', 'toggle') else AGENTS)
    try:
        print(remote_action(args.machine, args.session, args.action, args.minutes, agents) if args.machine else
              local_action(args.session, args.action, args.minutes, agents))
    except (OSError, RuntimeError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()
