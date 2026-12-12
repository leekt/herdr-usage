#!/usr/bin/env python3
"""Account quota display for Herdr's native tab bar. Python standard library only."""
import argparse
import concurrent.futures
import datetime
import email.utils
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import plistlib
import re
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid

from usage_config import load_config

CONFIG = load_config()
STATE = Path(CONFIG.get('state_dir', str(Path.home() / '.local/state/herdr-usage'))).expanduser()
REFRESH_SECONDS = CONFIG.get('refresh_seconds', 60)
STALE_SECONDS = CONFIG.get('stale_seconds', 180)
EXPIRE_SECONDS = CONFIG.get('expire_seconds', 900)
CLAUDE_CACHE_SECONDS = max(3600, CONFIG.get('claude_cache_seconds', 3600))
CODEX_WINDOW_MINUTES = {'5h': 300, '7d': 10080}
WINDOW_TITLES = {'5h': '5 hours', '7d': 'Weekly', 'monthly': 'Monthly'}
DEFAULT_PROVIDERS = ('Claude', 'Codex')
PROVIDER_WINDOWS = {
    'Claude': ('5h', '7d'),
    'Codex': ('5h', '7d'),
    'Antigravity': (),
    'Grok': ('7d', 'monthly'),
    'OpenCode Go': ('5h', '7d', 'monthly'),
}
SNAPSHOT_VERSION = 2


def json_object(value):
    return value if isinstance(value, dict) else {}


def read_json(path):
    try:
        return json_object(json.loads(path.read_text()))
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
        # Normalize RFC 3339 fractions for Python 3.9's fromisoformat.
        value = re.sub(r'(?<=:\d\d)\.(\d+)', lambda match: '.' + match[1][:6].ljust(6, '0'), value, count=1)
        try:
            return datetime.datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
        except (ValueError, OverflowError, OSError):
            pass
    return None


def window(used, reset):
    if isinstance(used, bool) or not isinstance(used, (int, float)):
        return None
    if not 0 <= used <= 100:
        return None
    return {'used': used, 'resets_at': timestamp(reset)}


def counted_window(remaining, reset):
    if type(remaining) is int and remaining >= 0:
        return {'remaining': remaining, 'resets_at': timestamp(reset)}
    return None


def quota_is_current(value, data, now):
    if not value or quota_aged_out(value, data, now):
        return False
    reset = value.get('resets_at')
    return reset is None or reset > now


def quota_aged_out(value, data, now):
    return bool(value) and now - data.get('observed_at', 0) > expire_seconds(data)


def has_aged_out_quota(snapshot, now):
    for name in ('Claude', 'Antigravity'):
        data = snapshot.get('providers', {}).get(name, {})
        values = [*data.get('windows', {}).values(), *(data.get('details') or {}).get('limits', [])]
        if any(quota_aged_out(value, data, now) for value in values):
            return True
        if data.get('retry_at', 0) and now >= data['retry_at'] and data.get('error') and 'not installed' not in data['error']:
            return True
    return False


def provider_names(snapshot):
    providers = snapshot.get('providers', {})
    return [name for name in PROVIDER_WINDOWS if name in DEFAULT_PROVIDERS or name in providers]


def provider_binary(name, *fallback_dirs):
    configured = CONFIG.get(name + '_binary')
    if configured:
        return shutil.which(str(Path(configured).expanduser()))
    binary = shutil.which(name)
    if binary:
        return binary
    # Detached clients and non-interactive SSH often skip the user's PATH setup.
    directories = (Path.home() / '.local/bin', *fallback_dirs, Path('/opt/homebrew/bin'), Path('/usr/local/bin'))
    for directory in directories:
        binary = shutil.which(str(directory / name))
        if binary:
            return binary
    return None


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
        for label, minutes in CODEX_WINDOW_MINUTES.items():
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
    def __init__(self, command, *, provider='Codex', timeout=18):
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, bufsize=0)
        self.provider = provider
        self.buffer = b''
        self.sequence = 0
        self.deadline = time.monotonic() + timeout

    def send(self, message):
        self.process.stdin.write(json.dumps(message).encode() + b'\n')

    def call(self, method, params=None):
        self.sequence += 1
        request_id = self.sequence
        request = {'id': request_id, 'method': method}
        if self.provider == 'Grok':
            request['jsonrpc'] = '2.0'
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
                if isinstance(message, dict) and message.get('id') == request_id:
                    if 'error' in message:
                        raise RuntimeError(f'{self.provider} usage unavailable; check {self.provider.lower()} login status')
                    return message.get('result') or {}
            ready, _, _ = select.select([self.process.stdout], [], [],
                                        max(0, self.deadline - time.monotonic()))
            if not ready:
                break
            chunk = os.read(self.process.stdout.fileno(), 65536)
            if not chunk:
                break
            self.buffer += chunk
        raise RuntimeError(self.provider + ' usage request timed out')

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
    binary = provider_binary('codex')
    if not binary:
        if 'codex_binary' in CONFIG:
            raise RuntimeError('Configured codex_binary could not be executed. Check the Usage config on this machine.')
        raise RuntimeError('Codex CLI executable not found on this machine')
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


class ClaudeCredentialsUnavailable(RuntimeError):
    pass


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
    raise ClaudeCredentialsUnavailable('Claude login needs refresh; open claude and run /usage')


class RateLimited(RuntimeError):
    def __init__(self, retry_after, provider='Claude'):
        super().__init__(provider + ' usage endpoint rate limited')
        try:
            delay = float(retry_after)
            self.retry_at = time.time() + delay if math.isfinite(delay) else 0
        except (ValueError, TypeError):
            try:
                self.retry_at = email.utils.parsedate_to_datetime(retry_after).timestamp()
            except (ValueError, TypeError, AttributeError):
                self.retry_at = 0


def fetch_claude():
    now = time.time()
    native = cached_claude()
    if 0 <= now - native.get('observed_at', 0) <= STALE_SECONDS and any(
            quota_is_current(value, native, now) for value in native.get('windows', {}).values()):
        return native
    # A quiet CLI may have no current reading. Limit endpoint requests to hourly.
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
            raise RateLimited(error.headers.get('Retry-After')) from None
        raise RuntimeError('Claude usage endpoint HTTP ' + str(error.code)) from None
    values = claude_windows(data)
    if not values:
        raise RuntimeError('Claude account has no 5h/7d quota readings')
    # The cache is bound to this credential, never shared with another machine/account.
    identity = fingerprint(credentials.get('refreshToken') or credentials['accessToken'])
    account = (claude_config()[1].get('oauthAccount') or {}).get('accountUuid')
    return {'windows': values, 'observed_at': time.time(), 'identity': identity,
            'account_identity': fingerprint(account) if account else None,
            'source': 'claude OAuth usage', 'details': claude_details(data, credentials)}


def cli_json(command, timeout, *, env=None, input_text=''):
    result = subprocess.run(command, cwd=Path.home(), check=True, text=True,
                            input=input_text, env=env, capture_output=True, timeout=timeout)
    return json_object(json.loads(result.stdout))


def antigravity_limits(data):
    command = json_object(json_object(data).get('command'))
    limits = []
    groups = json_object(command.get('data')).get('groups')
    if not isinstance(groups, list):
        return limits
    for group in groups:
        group = json_object(group)
        buckets = group.get('buckets')
        if not isinstance(buckets, list):
            continue
        for bucket in buckets:
            bucket = json_object(bucket)
            pool = bucket.get('id')
            if not isinstance(pool, str) or not pool or bucket.get('disabled'):
                continue
            reset = timestamp(bucket.get('reset_time')) or None  # Epoch zero means the window has not started.
            fraction = bucket.get('remaining_fraction')
            if type(fraction) in (float, int) and 0 <= fraction <= 1:
                limit = window((1 - fraction) * 100, reset)
            else:
                limit = counted_window(bucket.get('remaining_amount'), reset)
            if limit:
                parts = [group.get('name'), {'5h': '5 hours', 'weekly': 'Weekly'}.get(
                    str(bucket.get('window')), bucket.get('name'))]
                label = ' / '.join(part for part in parts if isinstance(part, str) and part.strip())
                limits.append(dict(limit, pool=pool, display_name=label))
    return limits


def antigravity_version(binary):
    result = subprocess.run([binary, '--version'], cwd=Path.home(), stdin=subprocess.DEVNULL,
                            check=True, capture_output=True, text=True, timeout=3)
    version = re.search(r'^\s*(?:(?:agy|antigravity(?: cli)?)(?: version)?\s+)?v?(\d+)\.(\d+)\.(\d+)\b',
                        result.stdout, re.IGNORECASE | re.MULTILINE)
    return tuple(int(part) for part in version.groups()) if version else None


def antigravity_error(error, command):
    # CLI output can contain private data and sign-in URLs. Use fixed diagnostics only.
    detail = ((error.stdout or '') + '\n' + (error.stderr or '')).lower()
    if any(text in detail for text in ('api key mode', 'signed in with an api key', 'gemini api key')):
        return 'Antigravity subscription quotas require a Google account sign-in.'
    if any(text in detail for text in ('authentication failed', 'not authenticated', 'auth required',
                                       'not signed in', 'login required', 'sign in to continue', 'invalid_grant',
                                       'keychain', 'keyring')):
        return 'Antigravity sign-in unavailable. Open agy as this user on this machine and check /usage.'
    return f'Antigravity quota command failed (exit {error.returncode}). Try {shlex.join(command)} on this machine.'


def fetch_antigravity():
    binary = provider_binary('agy')
    if not binary:
        raise RuntimeError('Antigravity CLI (agy) not installed')
    # Use the CLI's headless SSH authentication path so a missing login never opens a browser.
    env = dict(os.environ)
    if not env.get('SSH_CONNECTION'):
        env['SSH_CONNECTION'] = 'herdr-usage'
    try:
        version = antigravity_version(binary)
    except (OSError, subprocess.SubprocessError):
        version = None
    if version is not None and version < (1, 1, 11):
        installed = '.'.join(str(part) for part in version)
        raise RuntimeError(f'Antigravity {installed} is too old for a quota-only command. Update agy.')
    legacy = version is not None and version < (1, 5, 22)
    # Versions older than 1.1.11 could send /usage as a model prompt.
    args = ['-p', '/usage', '--output-format', 'json'] if legacy else ['usage', '--json']
    try:
        data = cli_json([binary, *args], timeout=20, env=env, input_text='\n')
    except subprocess.TimeoutExpired:
        raise RuntimeError('Antigravity usage request timed out') from None
    except subprocess.CalledProcessError as error:
        raise RuntimeError(antigravity_error(error, [binary, *args])) from None
    except (OSError, ValueError):
        raise RuntimeError('Antigravity CLI returned an unreadable usage response') from None
    if legacy and (type(data.get('num_turns')) is not int or data['num_turns'] != 0):
        raise RuntimeError('Antigravity did not return a quota-only response. Update agy.')
    limits = antigravity_limits(data)
    if not limits:
        raise RuntimeError('Antigravity account has no quota readings')
    return {'windows': {}, 'details': {'limits': limits}, 'observed_at': time.time(),
            'source': 'agy /usage' if legacy else 'agy usage'}


def grok_windows(data):
    config = json_object(json_object(data).get('config'))
    period = json_object(config.get('currentPeriod'))
    label = {'USAGE_PERIOD_TYPE_WEEKLY': '7d', 'USAGE_PERIOD_TYPE_MONTHLY': 'monthly'}.get(
        str(period.get('type')))
    reset = period.get('end') or config.get('billingPeriodEnd')
    value = window(config.get('creditUsagePercent'), reset)
    if label and value:
        return {label: value}
    if label == '7d':
        return {}
    limit = json_object(config.get('monthlyLimit')).get('val')
    used = json_object(config.get('used')).get('val')
    if type(limit) is int and limit > 0 and type(used) is int and used >= 0:
        return {'monthly': window(min(used, limit) / limit * 100, reset)}
    return {}


def grok_billing(binary):
    try:
        rpc = RPC([binary, '--no-auto-update', 'agent', 'stdio'], provider='Grok', timeout=14)
        try:
            init = json_object(rpc.call('initialize', {'protocolVersion': 1, 'clientCapabilities': {}}))
            methods = init.get('authMethods')
            if isinstance(methods, list) and any(json_object(method).get('id') == 'cached_token' for method in methods):
                rpc.call('authenticate', {'methodId': 'cached_token', '_meta': {'headless': True}})
            return json_object(rpc.call('_x.ai/billing', {}))
        finally:
            rpc.close()
    except (OSError, RuntimeError):
        raise RuntimeError('Grok billing unavailable. Sign in with grok login or update Grok Build.') from None


def fetch_grok():
    grok_home = Path(os.environ.get('GROK_HOME') or Path.home() / '.grok').expanduser()
    binary = provider_binary('grok', grok_home / 'bin')
    if not binary:
        raise RuntimeError('Grok Build CLI not installed')
    try:
        data = cli_json([binary, 'usage', '--json'], timeout=10)
    except (OSError, subprocess.SubprocessError, ValueError):
        data = {}
    if 'status' in data:
        source = 'grok usage'
        if data['status'] != 'ok':
            raise RuntimeError('Grok usage unavailable. Check grok login.')
        label = {'weekly': '7d', 'monthly': 'monthly'}.get(str(data.get('period')))
        value = window(data.get('usedPercent'), data.get('resetsAt'))
        values = {label: value} if label and value else {}
        plan = data.get('plan')
    else:
        source = 'Grok Build billing'
        data = grok_billing(binary)
        values = grok_windows(data)
        plan = data.get('subscription_tier')
    if not values:
        raise RuntimeError('Grok billing returned no subscription quota reading')
    return {'windows': values, 'details': {'plan': plan} if isinstance(plan, str) else {},
            'observed_at': time.time(), 'source': source}


def opencode_key():
    data_home = Path(os.environ.get('XDG_DATA_HOME') or Path.home() / '.local/share').expanduser()
    auth = read_json(data_home / 'opencode/auth.json')
    for provider in ('opencode-go', 'opencode'):
        entry = json_object(auth.get(provider))
        key = entry.get('key')
        if entry.get('type') == 'api' and isinstance(key, str) and key.strip():
            return key.strip()
    return None


def opencode_go_usage(key):
    request = urllib.request.Request('https://opencode.ai/inference/go/v1/usage', headers={
        'Accept': 'application/json', 'User-Agent': 'herdr-usage-status/1.0.0',
    })
    request.add_unredirected_header('Authorization', 'Bearer ' + key)
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            return json_object(json_object(json.load(response)).get('usage'))
    except urllib.error.HTTPError as error:
        if error.code == 401:
            try:
                with error:
                    body = json_object(json.loads(error.read(4096)))
            except (OSError, ValueError):
                body = {}
            if json_object(body.get('error')).get('code') == 'api_key_expired':
                raise RuntimeError('OpenCode Go key expired. Create a new Console API key and reconnect OpenCode Go.') from None
            raise RuntimeError('OpenCode Go rejected the saved key. Update the key in OpenCode.') from None
        if error.code == 403:
            raise RuntimeError('OpenCode API key needs an active Go subscription') from None
        if error.code == 429:
            raise RateLimited(error.headers.get('Retry-After'), 'OpenCode Go') from None
        raise RuntimeError(f'OpenCode Go usage endpoint HTTP {error.code}') from None
    except (urllib.error.URLError, TimeoutError):
        raise RuntimeError('Could not reach the OpenCode Go usage endpoint') from None


def opencode_windows(meters, *, milliseconds=False):
    values = {}
    for field, label in [('rolling', '5h'), ('weekly', '7d'), ('monthly', 'monthly')]:
        meter = json_object(meters.get(field))
        reset = meter.get('resetsAt')
        if milliseconds:
            reset = timestamp(reset)
            reset = reset / 1000 if reset else None
        value = window(meter.get('percent'), reset)
        if value:
            values[label] = value
    return values


def fetch_opencode():
    key = os.environ.get('OPENCODE_API_KEY', '').strip()
    if not key:
        binary = provider_binary('opencode', Path.home() / '.opencode/bin')
        if binary:
            try:
                data = cli_json([binary, 'api', '--standalone', 'GET', '/api/experimental/usage/limits'], timeout=12)
                meters = json_object(json_object(data.get('data')).get('go'))
                values = opencode_windows(meters, milliseconds=True)
                if values:
                    return {'windows': values, 'observed_at': time.time(), 'source': 'OpenCode CLI usage'}
            except (OSError, subprocess.SubprocessError, ValueError):
                pass  # OpenCode 1.x stores its API key in auth.json.
        key = opencode_key()
    if not key:
        raise RuntimeError('OpenCode Go API key unavailable. Connect Go or set OPENCODE_API_KEY.')
    values = opencode_windows(opencode_go_usage(key))
    if not values:
        raise RuntimeError('OpenCode Go account has no quota readings')
    return {'windows': values, 'observed_at': time.time(), 'source': 'OpenCode Go usage'}


def fetch_in_login_session(provider, fetcher):
    # A macOS SSH process can be denied access to the user's unlocked GUI keychain.
    if sys.platform != 'darwin' or not os.environ.get('SSH_CONNECTION'):
        return fetcher()
    label = 'herdr-usage-read-' + uuid.uuid4().hex
    domain = f'gui/{os.getuid()}'
    with tempfile.TemporaryDirectory(prefix='herdr-usage-read-') as directory:
        job = Path(directory) / (label + '.plist')
        output = Path(directory) / 'quota.json'
        env = {name: os.environ[name] for name in ('PATH', 'HERDR_USAGE_CONFIG', 'XDG_CONFIG_HOME',
                                                  'CLAUDE_CONFIG_DIR') if name in os.environ}
        job.write_bytes(plistlib.dumps({
            'Label': label, 'RunAtLoad': True, 'EnvironmentVariables': env,
            'WorkingDirectory': str(Path.home()), 'StandardOutPath': str(output),
            'StandardErrorPath': os.devnull,
            'ProgramArguments': [sys.executable, str(Path(__file__).resolve()), '--login-session-read', provider],
        }))
        try:
            result = subprocess.run(['/bin/launchctl', 'bootstrap', domain, str(job)],
                                    capture_output=True, timeout=4)
        except (OSError, subprocess.SubprocessError):
            result = None
        if result is not None and result.returncode != 0:
            return fetcher()
        try:
            if result is None:
                raise RuntimeError(f'{provider} login session could not be started. Will retry.')
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                reply = read_json(output)
                if 'result' in reply:
                    return reply['result']
                if 'error' in reply:
                    if reply.get('retry_at'):
                        raise RateLimited(str(reply['retry_at'] - time.time()), provider)
                    if provider == 'Claude' and reply.get('credentials_unavailable'):
                        raise ClaudeCredentialsUnavailable(reply['error'])
                    raise RuntimeError(reply['error'])
                time.sleep(.1)
            raise RuntimeError(f'{provider} login session read timed out. Will retry.')
        finally:
            try:
                subprocess.run(['/bin/launchctl', 'bootout', f'{domain}/{label}'], capture_output=True, timeout=2)
            except (OSError, subprocess.SubprocessError):
                pass


def refresh(force=False):
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (STATE / 'refresh.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        previous = read_json(STATE / 'usage.json')
        now = time.time()
        snapshot = {'version': SNAPSHOT_VERSION, 'attempted_at': now, 'providers': {}}
        fetchers = {'Claude': fetch_claude, 'Codex': fetch_codex, 'Antigravity': fetch_antigravity,
                    'Grok': fetch_grok, 'OpenCode Go': fetch_opencode}
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(fetchers)) as executor:
            futures = {}
            for name, fetcher in fetchers.items():
                last = previous.get('providers', {}).get(name, {})
                attempted = last.get('attempted_at', previous.get('attempted_at', 0))
                claude_interval = REFRESH_SECONDS if last.get('credentials_unavailable') else CLAUDE_CACHE_SECONDS
                if name == 'Claude' and last and now < max(
                        attempted + claude_interval, last.get('retry_at', 0)):
                    # Account changes must not expose a previous account's quotas.
                    expected = last.get('account_identity') or last.get('identity')
                    identity = None
                    if expected:
                        if last.get('source') == 'claude OAuth usage' and not last.get('account_identity'):
                            try:
                                credentials = claude_credentials()
                                identity = fingerprint(credentials.get('refreshToken') or credentials['accessToken'])
                            except RuntimeError:
                                pass
                        else:
                            _, config = claude_config()
                            account_id = (config.get('oauthAccount') or {}).get('accountUuid')
                            identity = fingerprint(account_id) if account_id else None
                    if expected and expected != identity:
                        last = {'error': 'Cached Claude reading unavailable for this login',
                                'retry_at': last.get('retry_at', 0)}
                    if last.get('error') or any(quota_aged_out(value, last, now) for value in last.get('windows', {}).values()):
                        # New CLI readings can replace expired data during the network cooldown.
                        fallback = cached_claude()
                        if fallback.get('observed_at', 0) > last.get('observed_at', 0):
                            last = dict(fallback, retry_at=last.get('retry_at', 0))
                    snapshot['providers'][name] = dict(last, attempted_at=attempted,
                                                       cache_until=attempted + CLAUDE_CACHE_SECONDS)
                elif not force and last and (last.get('retry_at', 0) > now or
                                              now - attempted < REFRESH_SECONDS):
                    snapshot['providers'][name] = dict(last, attempted_at=attempted)
                else:
                    if name in ('Claude', 'Antigravity'):
                        futures[name] = executor.submit(fetch_in_login_session, name, fetcher)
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
                        'retry_at': max(now + REFRESH_SECONDS, getattr(error, 'retry_at', 0)),
                    }
                    if name == 'Claude':
                        snapshot['providers'][name]['credentials_unavailable'] = isinstance(error, ClaudeCredentialsUnavailable)
                        fallback = cached_claude()
                        if fallback:
                            snapshot['providers'][name].update(fallback)
                snapshot['providers'][name]['attempted_at'] = now
                if name == 'Claude':
                    snapshot['providers'][name]['cache_until'] = now + CLAUDE_CACHE_SECONDS
                    if snapshot['providers'][name].get('error') and not snapshot['providers'][name].get('credentials_unavailable'):
                        snapshot['providers'][name]['retry_at'] = max(
                            now + CLAUDE_CACHE_SECONDS, snapshot['providers'][name].get('retry_at', 0))
        save_json(STATE / 'usage.json', snapshot)


def expire_seconds(data):
    # Keep an hourly cached reading visible, including with older user configs.
    return max(EXPIRE_SECONDS, data.get('cache_until', 0) -
               data.get('attempted_at', data.get('observed_at', 0)))


def render(snapshot, now=None):
    now = time.time() if now is None else now
    parts = []
    for name in provider_names(snapshot):
        data = snapshot.get('providers', {}).get(name, {})
        age = now - data.get('observed_at', 0)
        mark = '~' if age > STALE_SECONDS or data.get('error') else ''
        fields = []
        values = data.get('windows', {})
        for label in PROVIDER_WINDOWS[name]:
            if label in values or name in DEFAULT_PROVIDERS:
                value = values.get(label)
                amount = mark + f"{value['used']:.0f}%" if quota_is_current(value, data, now) else '--'
                fields.append(label + ' ' + amount)
        if name == 'Antigravity':
            for limit in data.get('details', {}).get('limits', []):
                amount = '--'
                if quota_is_current(limit, data, now):
                    amount = mark + (f"{limit['used']:.0f}%" if 'used' in limit else f"{limit['remaining']} left")
                fields.append((limit.get('display_name') or limit['pool']) + ' ' + amount)
        parts.append(name + ' ' + (' '.join(fields) or '--'))
    return ' | '.join(parts) + (' (percentages used)' if len(parts) > len(DEFAULT_PROVIDERS) else ' used')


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
    parser.add_argument('--force', action='store_true', help='Bypass the refresh interval except for Claude')
    parser.add_argument('--json', action='store_true', help='Inspect quota readings and sanitized errors')
    parser.add_argument('--claude-statusline', action='store_true')
    parser.add_argument('--button', action='store_true', help='Compact Herdr popup button label')
    parser.add_argument('--login-session-read', choices=('Claude', 'Antigravity'), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.login_session_read:
        fetcher = fetch_claude if args.login_session_read == 'Claude' else fetch_antigravity
        try:
            reply = {'result': fetcher()}
        except Exception as error:
            reply = {'error': str(error) if isinstance(error, RuntimeError) else 'Usage temporarily unavailable',
                     'retry_at': getattr(error, 'retry_at', 0),
                     'credentials_unavailable': isinstance(error, ClaudeCredentialsUnavailable)}
        print(json.dumps(reply), flush=True)
        return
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


if __name__ == '__main__':
    main()
