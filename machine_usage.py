"""Separate account snapshots for a session's local and remote machines."""
import concurrent.futures
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import threading
import time

import usage_status as usage
import system_usage

# Fixed remote command; the saved SSH destination is always a separate argv item.
# The installed collector reads its own credentials and returns quota metadata only.
REMOTE_PYTHON = 'PATH="$PATH:$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin" python3 '
REMOTE_COMMAND = usage.CONFIG.get('remote_command', REMOTE_PYTHON + '"$HOME/.local/share/herdr-usage/usage_status.py" --json')
REMOTE_SYSTEM_COMMAND = usage.CONFIG.get('remote_system_command', REMOTE_PYTHON + '"$HOME/.local/share/herdr-usage/system_usage.py" --json')


def discover_machines(session_ids=None):
    machines = [{'id': 'local', 'label': 'Local', 'host': socket.gethostname(), 'enabled': True}]
    binary = usage.CONFIG.get('herdr_binary') or os.environ.get('HERDR_BIN_PATH') or shutil.which('herdr') or str(Path.home() / '.local/bin/herdr')
    error = None
    try:
        profiles = []
        if usage.CONFIG.get('discover_saved_machines', True):
            result = subprocess.run([binary, 'machine', 'list', '--json'], check=True,
                                    capture_output=True, text=True, timeout=3)
            profiles = json.loads(result.stdout)
        if not isinstance(profiles, list):
            raise ValueError('Invalid machine catalog')
    except (OSError, ValueError, subprocess.SubprocessError):
        profiles = []
        error = 'Could not read Herdr’s saved machines. Reopen Usage to retry.'
    overrides = {item['id']: item for item in usage.CONFIG.get('machines', [])}
    profiles = [overrides.pop(item['id'], item) if isinstance(item, dict) and isinstance(item.get('id'), str) else item
                for item in profiles] + list(overrides.values())
    seen = {'local'}
    for profile in profiles:
        if not isinstance(profile, dict):
            continue
        identity, target = profile.get('id'), profile.get('target')
        if not isinstance(identity, str) or identity in seen or not isinstance(target, str):
            continue
        if not target or target.startswith('-') or any(char.isspace() or ord(char) < 32 for char in target):
            continue
        seen.add(identity)
        label = profile.get('label')
        machines.append({'id': identity, 'label': label if isinstance(label, str) and label else target,
                         'target': target, 'host': target, 'enabled': profile.get('enabled', True)})
    if session_ids is not None:
        machines = [machine for machine in machines if machine['id'] in session_ids]
        missing = set(session_ids) - {machine['id'] for machine in machines}
        for identity in sorted(missing):
            machines.append({'id': identity, 'label': identity, 'host': 'Unknown SSH target',
                             'enabled': False})
        if missing:
            error = 'Some session machines have no configured SSH target.'
    return machines, error


def fetch_remote(machine, stop=None, system=False):
    command = [usage.CONFIG.get('ssh_binary', 'ssh'), '-T', '-o', 'BatchMode=yes', '-o', 'NumberOfPasswordPrompts=0',
               '-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=6',
               '-o', 'ConnectionAttempts=1', '-o', 'ServerAliveInterval=3',
               '-o', 'ServerAliveCountMax=2', '--', machine['target'],
               REMOTE_SYSTEM_COMMAND if system else REMOTE_COMMAND + ' --refresh']
    if stop is not None and stop.is_set():
        raise RuntimeError('Refresh cancelled')
    try:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True)
    except OSError:
        raise RuntimeError('SSH is unavailable on this machine.') from None
    deadline = time.monotonic() + 35
    try:
        while True:
            if stop is not None and stop.is_set():
                raise RuntimeError('Refresh cancelled')
            if time.monotonic() >= deadline:
                raise RuntimeError('Connection timed out. Check that this machine is reachable.')
            try:
                stdout, stderr = process.communicate(timeout=.2)
                break
            except subprocess.TimeoutExpired:
                continue
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate()
    if process.returncode:
        error = stderr.lower()
        if 'no such file' in error and ('usage_status.py' in error or 'system_usage.py' in error):
            message = 'Usage collector is not installed on this machine. Run the remote installer.'
        elif 'python3' in error and ('not found' in error or 'no such file' in error):
            message = 'Python 3 is unavailable on this machine’s SSH PATH.'
        elif 'host key verification failed' in error:
            message = 'SSH host verification is required for this saved machine.'
        elif 'permission denied' in error and 'connect to host' not in error:
            message = 'SSH authentication failed. Check this saved machine’s SSH login.'
        elif 'could not resolve hostname' in error:
            message = 'SSH could not resolve this saved machine’s hostname.'
        elif 'connect to host' in error or 'connection closed' in error:
            message = 'SSH could not connect to this machine. Check that it is reachable.'
        else:
            message = 'Machine is offline or its usage collector could not be read.'
        raise RuntimeError(message)
    try:
        snapshot = json.loads(stdout)
        if system:
            return clean_system_snapshot(snapshot)
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get('providers'), dict):
            raise ValueError('Invalid snapshot')
        providers = {}
        for name in usage.provider_names(snapshot):
            provider = snapshot['providers'].get(name, {})
            if not isinstance(provider, dict) or not isinstance(provider.get('windows', {}), dict):
                raise ValueError('Invalid provider')
            values = {}
            for label, value in provider.get('windows', {}).items():
                if label not in usage.PROVIDER_WINDOWS[name] or not isinstance(value, dict):
                    continue
                parsed = usage.window(value.get('used'), value.get('resets_at'))
                if parsed:
                    values[label] = parsed
            clean = {'windows': values, 'observed_at': usage.timestamp(provider.get('observed_at')) or 0}
            for key in ('source', 'error'):
                if isinstance(provider.get(key), str):
                    clean[key] = provider[key]
            if usage.timestamp(provider.get('retry_at')) is not None:
                clean['retry_at'] = usage.timestamp(provider['retry_at'])
            for key in ('attempted_at', 'cache_until'):
                if usage.timestamp(provider.get(key)) is not None:
                    clean[key] = usage.timestamp(provider[key])
            details = provider.get('details') or {}
            if not isinstance(details, dict):
                raise ValueError('Invalid details')
            clean['details'] = {key: details[key] for key in ('plan', 'tier')
                                if isinstance(details.get(key), str)}
            for key, allowed in [('credits', ('hasCredits', 'unlimited', 'balance')),
                                 ('extra_usage', ('is_enabled', 'monthly_limit', 'used_credits', 'utilization'))]:
                value = details.get(key) or {}
                if not isinstance(value, dict):
                    raise ValueError('Invalid credits')
                clean['details'][key] = {field: value[field] for field in allowed
                                         if isinstance(value.get(field), (str, int, float, bool))}
            limits = []
            for limit in details.get('limits') or []:
                if isinstance(limit, dict) and isinstance(limit.get('pool'), str):
                    parsed = usage.window(limit.get('used'), limit.get('resets_at'))
                    if parsed is None and name == 'Antigravity':
                        parsed = usage.counted_window(limit.get('remaining'), limit.get('resets_at'))
                    if parsed:
                        minutes = usage.timestamp(limit.get('minutes'))
                        item = dict(parsed, pool=limit['pool'], minutes=minutes)
                        if isinstance(limit.get('display_name'), str):
                            item['display_name'] = limit['display_name']
                        limits.append(item)
            clean['details']['limits'] = limits
            providers[name] = clean
        result = {'providers': providers}
        if type(snapshot.get('version')) is int:
            result['version'] = snapshot['version']
        return result
    except (ValueError, TypeError):
        raise RuntimeError('Machine returned an invalid usage snapshot. Update its usage collector.') from None


def clean_system_snapshot(snapshot):
    if not isinstance(snapshot, dict) or not any(key in snapshot for key in ('cpu', 'memory', 'disk', 'errors')):
        raise ValueError('Invalid system snapshot')
    result = {'observed_at': usage.timestamp(snapshot.get('observed_at')) or 0, 'errors': {}}
    cpu = usage.timestamp(snapshot.get('cpu'))
    if cpu is not None and 0 <= cpu <= 100:
        result['cpu'] = cpu
    for key in ('memory', 'disk'):
        value = snapshot.get(key)
        if not isinstance(value, dict):
            continue
        fields = {field: usage.timestamp(value.get(field)) for field in ('total', 'used', 'available')}
        if any(number is None for number in fields.values()) or fields['total'] <= 0:
            continue
        if not all(0 <= fields[field] <= fields['total'] for field in ('used', 'available')):
            continue
        if key == 'disk' and isinstance(value.get('path'), str):
            fields['path'] = value['path']
        result[key] = fields
    errors = snapshot.get('errors', {})
    if isinstance(errors, dict):
        result['errors'] = {key: value for key, value in errors.items()
                            if key in ('cpu', 'memory', 'disk') and isinstance(value, str)}
    return result


class MachineUsage:
    """Background reads never block drawing, switching tabs, or closing the popup."""
    def __init__(self, machines, fetcher=None, executor=None, system=False):
        self.machines = machines
        self.system = system
        self.stop = threading.Event()
        self.fetcher = fetcher or (lambda machine: system_usage.collect() if machine['id'] == 'local'
                                  else fetch_remote(machine, self.stop, system))
        self.executor = executor or concurrent.futures.ThreadPoolExecutor(max_workers=4)
        self.entries = {machine['id']: {'snapshot': {}, 'error': None, 'attempted_at': None,
                                       'received_at': None, 'future': None}
                        for machine in machines}

    def tick(self, now=None):
        now = time.time() if now is None else now
        if not self.system and 'local' in self.entries:
            self.entries['local']['snapshot'] = usage.read_json(usage.STATE / 'usage.json')
        for machine in self.machines:
            if machine['id'] == 'local' and not self.system:
                continue
            entry = self.entries[machine['id']]
            future = entry['future']
            if future is not None and future.done():
                try:
                    entry['snapshot'] = future.result()
                    entry['error'] = None
                    entry['received_at'] = now
                except Exception as error:
                    entry['snapshot'] = {}  # Never substitute local or previous-account values.
                    entry['error'] = str(error) if isinstance(error, RuntimeError) else 'Usage unavailable.'
                entry['future'] = None
            if not machine.get('enabled', True):
                entry['error'] = 'This saved machine is disabled in Herdr.'
                continue
            interval = 5 if self.system else usage.REFRESH_SECONDS
            due = entry['attempted_at'] is not None and now - entry['attempted_at'] >= interval
            if entry['future'] is None and (entry['attempted_at'] is None or
                                          (due and (self.system or usage.has_aged_out_quota(entry['snapshot'], now)))):
                entry['attempted_at'] = now
                entry['future'] = self.executor.submit(self.fetcher, machine)

    def request_refresh(self, identity):
        if identity != 'local' or self.system:
            self.entries[identity]['attempted_at'] = None

    def close(self):
        # Cancel our SSH reads so the popup can exit even if a remote machine is offline.
        self.stop.set()
        self.executor.shutdown(wait=False, cancel_futures=True)
