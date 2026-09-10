#!/usr/bin/env python3
"""Account quota display for Herdr's native tab bar. Python standard library only."""
import argparse
import concurrent.futures
import datetime
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

from usage_config import load_config

CONFIG = load_config()
STATE = Path(CONFIG.get('state_dir', str(Path.home() / '.local/state/herdr-usage'))).expanduser()
REFRESH_SECONDS = CONFIG.get('refresh_seconds', 60)
STALE_SECONDS = CONFIG.get('stale_seconds', 180)
EXPIRE_SECONDS = CONFIG.get('expire_seconds', 900)
WINDOWS = {'5h': 300, '7d': 10080}


def read_json(path):
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def save_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.usage-')
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream)
            stream.write('\n')
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def timestamp(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) if math.isfinite(value) else None
    if isinstance(value, str):
        try:
            return datetime.datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
        except ValueError:
            pass
    return None


def window(used, reset):
    if isinstance(used, bool) or not isinstance(used, (int, float)):
        return None
    if not math.isfinite(used) or not 0 <= used <= 100:
        return None
    return {'used': used, 'resets_at': timestamp(reset)}


def claude_windows(data, field='utilization'):
    result = {}
    for source, label in [('five_hour', '5h'), ('seven_day', '7d')]:
        value = data.get(source)
        if isinstance(value, dict):
            parsed = window(value.get(field), value.get('resets_at'))
            if parsed is not None:
                result[label] = parsed
    return result


def codex_windows(data):
    buckets = data.get('rateLimitsByLimitId') or {}
    bucket = buckets.get('codex') or data.get('rateLimits') or {}
    # Never label an unrelated model pool as the general Codex allowance.
    if bucket.get('limitId') not in (None, 'codex'):
        return {}
    result = {}
    for key in ['primary', 'secondary']:
        value = bucket.get(key)
        if not isinstance(value, dict):
            continue
        for label, minutes in WINDOWS.items():
            if value.get('windowDurationMins') == minutes:
                parsed = window(value.get('usedPercent'), value.get('resetsAt'))
                if parsed is not None:
                    result[label] = parsed
    return result


def codex_details(data, account):
    """Keep quota metadata, never account credentials or arbitrary API fields."""
    pools = data.get('rateLimitsByLimitId') or {'codex': data.get('rateLimits') or {}}
    limits = []
    for name, pool in pools.items():
        for slot in ('primary', 'secondary'):
            value = pool.get(slot) or {}
            parsed = window(value.get('usedPercent'), value.get('resetsAt'))
            if parsed:
                limits.append(dict(parsed, pool=name, minutes=value.get('windowDurationMins'),
                                   display_name=pool.get('limitName')))
    general = pools.get('codex') or data.get('rateLimits') or {}
    credits = general.get('credits') or {}
    return {'plan': account.get('planType') or general.get('planType'), 'limits': limits,
            'credits': {key: credits[key] for key in ('hasCredits', 'unlimited', 'balance')
                        if key in credits}}


def claude_details(data, credentials=None):
    limits = []
    for name, value in data.items():
        if isinstance(value, dict) and name != 'extra_usage':
            parsed = window(value.get('utilization'), value.get('resets_at'))
            if parsed:
                limits.append(dict(parsed, pool=name))
    credentials = credentials or {}
    extra = data.get('extra_usage') or {}
    return {'plan': credentials.get('subscriptionType'),
            'tier': credentials.get('rateLimitTier'), 'limits': limits,
            'extra_usage': {key: extra[key] for key in
                            ('is_enabled', 'monthly_limit', 'used_credits', 'utilization')
                            if key in extra}}


class RPC:
    def __init__(self, command):
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, bufsize=0)
        self.buffer = b''
        self.sequence = 0
        self.deadline = time.monotonic() + 18

    def send(self, message):
        self.process.stdin.write(json.dumps(message).encode() + b'\n')

    def call(self, method, params=None):
        self.sequence += 1
        request_id = self.sequence
        request = {'id': request_id, 'method': method}
        if params is not None:
            request['params'] = params
        self.send(request)
        while time.monotonic() < self.deadline:
            while b'\n' in self.buffer:
                line, self.buffer = self.buffer.split(b'\n', 1)
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if message.get('id') == request_id:
                    if 'error' in message:
                        raise RuntimeError('Codex usage unavailable; check codex login status')
                    return message.get('result') or {}
            ready, _, _ = select.select([self.process.stdout], [], [],
                                        max(0, self.deadline - time.monotonic()))
            if not ready:
                break
            chunk = os.read(self.process.stdout.fileno(), 65536)
            if not chunk:
                break
            self.buffer += chunk
        raise RuntimeError('Codex usage request timed out')

    def close(self):
        if self.process.stdin:
            self.process.stdin.close()
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.process.stdout.close()


def fingerprint(value):
    return hashlib.sha256(value.encode()).hexdigest()[:24]


def fetch_codex():
    binary = shutil.which(CONFIG.get('codex_binary', 'codex'))
    if not binary:
        raise RuntimeError('Codex CLI not installed')
    rpc = RPC([binary, 'app-server'])
    try:
        rpc.call('initialize', {'clientInfo': {'name': 'herdr_usage_status', 'version': '1.0.0'}})
        rpc.send({'method': 'initialized'})
        account = rpc.call('account/read', {'refreshToken': False}).get('account') or {}
        if account.get('type') != 'chatgpt':
            raise RuntimeError('Codex subscription login required')
        identity = account.get('id') or account.get('email')
        if not identity:
            raise RuntimeError('Codex account identity unavailable')
        data = rpc.call('account/rateLimits/read')
        values = codex_windows(data)
        if not values:
            raise RuntimeError('Codex account has no 5h/7d quota readings')
        return {'windows': values, 'observed_at': time.time(), 'identity': fingerprint(identity),
                'source': 'codex app-server', 'details': codex_details(data, account)}
    finally:
        rpc.close()


def claude_config():
    directory = Path(os.environ.get('CLAUDE_CONFIG_DIR', str(Path.home() / '.claude'))).expanduser()
    config = directory / '.claude.json' if 'CLAUDE_CONFIG_DIR' in os.environ else Path.home() / '.claude.json'
    return directory, read_json(config)


def cached_claude():
    directory, config = claude_config()
    account_id = (config.get('oauthAccount') or {}).get('accountUuid')
    candidates = []
    bridge = read_json(STATE / 'claude-statusline.json')
    if account_id and bridge.get('identity') == fingerprint(account_id):
        candidates.append(bridge)
    cached = config.get('cachedUsageUtilization') or {}
    if account_id and cached.get('accountUuid') == account_id:
        values = claude_windows(cached.get('utilization') or {})
        if values:
            candidates.append({'windows': values,
                               'observed_at': (cached.get('fetchedAtMs') or 0) / 1000,
                               'identity': fingerprint(account_id), 'source': 'claude usage cache',
                               'details': claude_details(cached.get('utilization') or {})})
    return max(candidates, key=lambda value: value.get('observed_at', 0), default={})


def claude_credentials():
    directory, _ = claude_config()
    # CLI-owned credentials are read only. Token refresh remains Claude's job.
    candidates = [read_json(directory / '.credentials.json').get('claudeAiOauth') or {}]
    if sys.platform == 'darwin' and 'CLAUDE_CONFIG_DIR' not in os.environ:
        try:
            result = subprocess.run(['/usr/bin/security', 'find-generic-password', '-s',
                                     'Claude Code-credentials', '-w'], capture_output=True,
                                    text=True, timeout=5)
            if result.returncode == 0:
                candidates.insert(0, json.loads(result.stdout).get('claudeAiOauth') or {})
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
    for item in candidates:
        if item.get('accessToken') and item.get('expiresAt', 0) > time.time() * 1000:
            if 'user:profile' in item.get('scopes', []):
                return item
    raise RuntimeError('Claude login needs refresh; open claude and run /usage')


def fetch_claude():
    # The modal also needs model limits and plan metadata absent from statusLine.
    # The shared refresh lock limits this endpoint to one request per minute.
    credentials = claude_credentials()
    request = urllib.request.Request('https://api.anthropic.com/api/oauth/usage', headers={
        'Authorization': 'Bearer ' + credentials['accessToken'],
        'Accept': 'application/json', 'anthropic-beta': 'oauth-2025-04-20',
        'User-Agent': 'herdr-usage-status/1.0.0',
    })
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            data = json.load(response)
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            raise RuntimeError('Claude login needs refresh; open claude and run /usage') from None
        if error.code == 429:
            raise RuntimeError('Claude usage endpoint rate limited') from None
        raise RuntimeError('Claude usage endpoint HTTP ' + str(error.code)) from None
    values = claude_windows(data)
    if not values:
        raise RuntimeError('Claude account has no 5h/7d quota readings')
    # The cache is bound to this credential, never shared with another machine/account.
    identity = fingerprint(credentials.get('refreshToken') or credentials['accessToken'])
    return {'windows': values, 'observed_at': time.time(), 'identity': identity,
            'source': 'claude OAuth usage', 'details': claude_details(data, credentials)}


def refresh(force=False):
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (STATE / 'refresh.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        previous = read_json(STATE / 'usage.json')
        now = time.time()
        if not force and now - previous.get('attempted_at', 0) < REFRESH_SECONDS:
            return
        snapshot = {'attempted_at': now, 'providers': {}}
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            futures = {}
            for name, fetcher in [('Claude', fetch_claude), ('Codex', fetch_codex)]:
                last = previous.get('providers', {}).get(name, {})
                if not force and last.get('retry_at', 0) > now:
                    snapshot['providers'][name] = last
                else:
                    futures[name] = executor.submit(fetcher)
            for name, future in futures.items():
                try:
                    snapshot['providers'][name] = future.result()
                except Exception as error:
                    # Do not retain a reading whose current account cannot be verified.
                    message = str(error) if isinstance(error, RuntimeError) else 'Usage temporarily unavailable'
                    snapshot['providers'][name] = {
                        'windows': {}, 'error': message,
                        'retry_at': now + (300 if 'rate limited' in message else REFRESH_SECONDS),
                    }
                    if name == 'Claude':
                        fallback = cached_claude()
                        if fallback:
                            snapshot['providers'][name].update(fallback)
        save_json(STATE / 'usage.json', snapshot)


def render(snapshot, now=None):
    now = time.time() if now is None else now
    parts = []
    for name in ['Claude', 'Codex']:
        data = snapshot.get('providers', {}).get(name, {})
        age = now - data.get('observed_at', 0)
        stale = age > STALE_SECONDS or bool(data.get('error'))
        fields = []
        for label in WINDOWS:
            value = data.get('windows', {}).get(label)
            reset = value.get('resets_at') if value else None
            if value is None or age > EXPIRE_SECONDS or (reset is not None and reset <= now):
                amount = '--'
            else:
                amount = ('~' if stale else '') + f"{value['used']:.0f}%"
            fields.append(label + ' ' + amount)
        parts.append(name + ' ' + ' '.join(fields))
    return ' | '.join(parts) + ' used'


def capture_claude_statusline():
    raw = sys.stdin.buffer.read()
    try:
        data = json.loads(raw)
        values = claude_windows(data.get('rate_limits') or {}, 'used_percentage')
        _, config = claude_config()
        account_id = (config.get('oauthAccount') or {}).get('accountUuid')
        if values and account_id:
            save_json(STATE / 'claude-statusline.json', {
                'windows': values, 'observed_at': time.time(),
                'identity': fingerprint(account_id), 'source': 'claude statusLine',
            })
    except (OSError, ValueError):
        pass
    previous = read_json(STATE / 'previous-statusline.json')
    command = previous.get('command')
    # Interpreter aliases may change across installs; never chain this wrapper to itself.
    try:
        argv = shlex.split(command or '')
        if '--claude-statusline' in argv and any(
                Path(arg).expanduser().resolve() == Path(__file__).resolve()
                for arg in argv if arg.endswith('usage_status.py')):
            command = None
    except ValueError:
        command = None
    if command:
        try:
            result = subprocess.run(command, shell=True, input=raw, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, timeout=5)
            sys.stdout.buffer.write(result.stdout)
        except (OSError, subprocess.TimeoutExpired):
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--refresh', action='store_true', help='Refresh quota cache now')
    parser.add_argument('--force', action='store_true')
    parser.add_argument('--json', action='store_true', help='Inspect quota readings and sanitized errors')
    parser.add_argument('--claude-statusline', action='store_true')
    parser.add_argument('--button', action='store_true', help='Compact Herdr popup button label')
    args = parser.parse_args()
    if args.claude_statusline:
        capture_claude_statusline()
        return
    if args.refresh:
        refresh(args.force)
    snapshot = read_json(STATE / 'usage.json')
    if args.json:
        print(json.dumps(snapshot, indent=2))
    elif args.button:
        print(' Usage ')
    else:
        print(render(snapshot))
    if not args.refresh and time.time() - snapshot.get('attempted_at', 0) >= REFRESH_SECONDS:
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--refresh'],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)


if __name__ == '__main__':
    main()
