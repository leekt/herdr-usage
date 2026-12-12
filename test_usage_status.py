import json
import io
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import install
import usage_status as usage
import usage_modal as modal

tomllib = install.tomllib


class QuotaTests(unittest.TestCase):
    def setUp(self):
        for name in ('fetch_antigravity', 'fetch_grok', 'fetch_opencode'):
            fetch = patch.object(usage, name, return_value={'windows': {}})
            fetch.start()
            self.addCleanup(fetch.stop)

    def test_passive_commands_never_launch_a_refresh(self):
        for args in ([], ['--button'], ['--json']):
            with patch.object(sys, 'argv', ['usage_status.py'] + args), \
                    patch.object(usage, 'read_json', return_value={}), \
                    patch.object(usage.subprocess, 'Popen') as spawn, \
                    patch.object(usage, 'refresh') as refresh, patch.object(sys, 'stdout', io.StringIO()):
                usage.main()
            spawn.assert_not_called()
            refresh.assert_not_called()

    def test_claude_success_cached_for_hour_even_when_forced(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(usage, 'STATE', Path(tmp)), \
                patch.object(usage, 'claude_credentials', return_value={'accessToken': 'token'}), \
                patch.object(usage, 'fetch_claude', return_value={
                    'identity': usage.fingerprint('token'), 'source': 'claude OAuth usage',
                    'observed_at': 1000, 'windows': {'5h': {'used': 25, 'resets_at': 10000}}}) as claude, \
                patch.object(usage, 'fetch_codex', return_value={'windows': {}}):
            for now in (1000, 1061, 4599):
                with patch.object(usage.time, 'time', return_value=now):
                    usage.refresh(force=True)
            self.assertEqual(claude.call_count, 1)
            cached = usage.read_json(Path(tmp) / 'usage.json')
            self.assertIn('25.0% used', '\n'.join(text for text, _ in modal.detail_lines(cached, 4599)))
            with patch.object(usage.time, 'time', return_value=4600):
                usage.refresh()
            self.assertEqual(claude.call_count, 2)

    def test_claude_failure_cooldown_survives_repeated_requests_and_retry_after(self):
        for delay in (0, 7200):
            with tempfile.TemporaryDirectory() as tmp, patch.object(usage, 'STATE', Path(tmp)), \
                    patch.object(usage.time, 'time', return_value=1000):
                error = usage.RateLimited(str(delay))
                with patch.object(usage, 'fetch_claude', side_effect=error) as claude, \
                        patch.object(usage, 'fetch_codex', return_value={}), \
                        patch.object(usage, 'cached_claude', return_value={}):
                    usage.refresh()
                    deadline = 1000 + max(3600, delay)
                    with patch.object(usage.time, 'time', return_value=deadline - 1):
                        usage.refresh(force=True)
                    self.assertEqual(claude.call_count, 1)
                    with patch.object(usage.time, 'time', return_value=deadline):
                        usage.refresh(force=True)
                    self.assertEqual(claude.call_count, 2)

    def test_hourly_cache_does_not_show_previous_account(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(usage, 'STATE', Path(tmp)), \
                patch.object(usage.time, 'time', return_value=2000), \
                patch.object(usage, 'claude_credentials', return_value={'accessToken': 'new'}), \
                patch.object(usage, 'cached_claude', return_value={}), \
                patch.object(usage, 'fetch_claude') as claude, \
                patch.object(usage, 'fetch_codex', return_value={}):
            usage.save_json(Path(tmp) / 'usage.json', {'attempted_at': 1000, 'providers': {
                'Claude': {'identity': usage.fingerprint('old'), 'source': 'claude OAuth usage',
                           'observed_at': 1000, 'windows': {'5h': {'used': 99}}}}})
            usage.refresh()
            claude.assert_not_called()
            self.assertFalse(usage.read_json(Path(tmp) / 'usage.json')['providers']['Claude'].get('windows'))

    def test_claude_recovers_from_a_local_cache_during_network_cooldown(self):
        fallback = {'identity': 'account', 'observed_at': 1200, 'source': 'claude statusLine',
                    'windows': {'5h': {'used': 25, 'resets_at': 2000}}}
        with tempfile.TemporaryDirectory() as tmp, patch.object(usage, 'STATE', Path(tmp)), \
                patch.object(usage.time, 'time', return_value=1250), \
                patch.object(usage, 'fetch_claude') as fetch, patch.object(usage, 'fetch_codex', return_value={}), \
                patch.object(usage, 'cached_claude', return_value=fallback):
            usage.save_json(Path(tmp) / 'usage.json', {'providers': {
                'Claude': {'attempted_at': 1000, 'retry_at': 4600, 'error': 'Sign in'}}})
            usage.refresh(force=True)
            result = usage.read_json(Path(tmp) / 'usage.json')['providers']['Claude']
            fetch.assert_not_called()
            self.assertEqual(result['windows'], fallback['windows'])
            self.assertNotIn('error', result)
            self.assertEqual(result['retry_at'], 4600)

    def test_claude_prefers_current_account_matched_cache_without_accessing_keychain(self):
        native = {'identity': 'account', 'observed_at': 1200, 'source': 'claude usage cache',
                  'windows': {'5h': {'used': 25, 'resets_at': 2000}}}
        with patch.object(usage, 'cached_claude', return_value=native), \
                patch.object(usage, 'claude_credentials') as credentials, \
                patch.object(usage.time, 'time', return_value=1250):
            self.assertEqual(usage.fetch_claude(), native)
        credentials.assert_not_called()

    def test_hourly_cooldown_does_not_extend_ancient_fallback_readings(self):
        data = {'observed_at': 1000, 'attempted_at': 10000, 'cache_until': 13600,
                'windows': {'5h': {'used': 25, 'resets_at': None}}, 'error': 'Sign in'}
        snapshot = {'providers': {'Claude': data}}
        self.assertIn('Claude 5h --', usage.render(snapshot, 10001))
        lines = modal.detail_lines(snapshot, 10001)
        self.assertIn(('5 hours  — aged out', 'muted'), lines)
        self.assertNotIn(('Sign in', 'red'), lines)
        self.assertTrue(usage.has_aged_out_quota(snapshot, 10001))

    def test_quota_ids_are_not_invented_model_names(self):
        raw = {'rateLimitsByLimitId': {'codex_bengalfox': {
            'primary': {'usedPercent': 30, 'windowDurationMins': 300, 'resetsAt': 2000}}}}
        details = usage.codex_details(raw, {})
        provider = {'observed_at': 1000, 'details': details, 'windows': {}}
        rendered = '\n'.join(line for line, _ in modal.detail_lines({'providers': {'Codex': provider}}, 1000))
        self.assertIn('Additional quota / 5h 0m', rendered)
        self.assertIn('Quota ID: codex_bengalfox', rendered)
        self.assertNotIn('Codex Bengalfox', rendered)
        raw['rateLimitsByLimitId']['codex_bengalfox']['limitName'] = 'Provider supplied label'
        provider['details'] = usage.codex_details(raw, {})
        rendered = '\n'.join(line for line, _ in modal.detail_lines({'providers': {'Codex': provider}}, 1000))
        self.assertIn('Provider supplied label', rendered)
        self.assertNotIn('Additional quota', rendered)

    def test_all_quota_pools_are_preserved_without_credentials(self):
        data = {'rateLimitsByLimitId': {'codex': {'primary': {'usedPercent': 75,
                'windowDurationMins': 300, 'resetsAt': 2000},
                'credits': {'hasCredits': True, 'balance': '12', 'accessToken': 'secret'}},
                'review': {'secondary': {'usedPercent': 40, 'windowDurationMins': 10080}}}}
        result = usage.codex_details(data, {'planType': 'pro', 'email': 'private', 'token': 'secret'})
        self.assertEqual(len(result['limits']), 2)
        self.assertEqual(result['plan'], 'pro')
        self.assertNotIn('secret', json.dumps(result))
        self.assertNotIn('private', json.dumps(result))

    def test_modal_distinguishes_remaining_stale_and_reset(self):
        data = {'observed_at': 900, 'windows': {'5h': {'used': 75, 'resets_at': 1500},
                '7d': {'used': 20, 'resets_at': 999}}, 'details': {'plan': 'pro'}}
        result = '\n'.join(text for text, _ in modal.detail_lines({'providers': {'Codex': data}}, 1000))
        self.assertIn('25.0% remaining', result)
        self.assertIn('Weekly  — unavailable', result)
        self.assertIn('Reset passed', result)
        old = '\n'.join(text for text, _ in modal.detail_lines({'providers': {'Codex': data}}, 1200))
        self.assertIn('(stale)', old)

    def test_missing_is_not_zero(self):
        self.assertEqual(usage.claude_windows({'five_hour': {'utilization': None}}), {})
        self.assertEqual(usage.claude_windows({'five_hour': {'utilization': 0}})['5h']['used'], 0)
        self.assertIsNone(usage.window(True, None))
        self.assertIsNone(usage.window(float('nan'), None))

    def test_real_window_lengths_not_primary_secondary_position(self):
        data = {'rateLimits': {'primary': {'usedPercent': 27, 'windowDurationMins': 10080},
                               'secondary': {'usedPercent': 75, 'windowDurationMins': 300}}}
        parsed = usage.codex_windows(data)
        self.assertEqual(parsed['5h']['used'], 75)
        self.assertEqual(parsed['7d']['used'], 27)
        data['rateLimits']['secondary']['windowDurationMins'] = 60
        self.assertNotIn('5h', usage.codex_windows(data))

    def test_other_model_pool_is_not_general_quota(self):
        self.assertEqual(usage.codex_windows({'rateLimits': {'limitId': 'codex_other',
                         'primary': {'usedPercent': 90, 'windowDurationMins': 300}}}), {})

    def test_official_statusline_shape(self):
        values = usage.claude_windows({'five_hour': {'used_percentage': 15, 'resets_at': 2000},
                                      'seven_day': {'used_percentage': 22, 'resets_at': 9000}},
                                     'used_percentage')
        self.assertEqual(values['5h'], {'used': 15, 'resets_at': 2000})
        self.assertEqual(values['7d']['used'], 22)

    def test_reset_and_old_snapshot_never_claim_fresh_zero(self):
        data = {'providers': {'Claude': {'observed_at': 900, 'windows': {
            '5h': {'used': 90, 'resets_at': 999}, '7d': {'used': 20, 'resets_at': 10000}}}}}
        self.assertIn('Claude 5h -- 7d 20%', usage.render(data, now=1000))
        self.assertIn('7d ~20%', usage.render(data, now=1200))
        self.assertIn('Claude 5h -- 7d --', usage.render(data, now=2000))

    def test_stale_cache_cannot_cross_accounts(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            usage.save_json(state / 'claude-statusline.json', {
                'identity': usage.fingerprint('account-a'), 'observed_at': 1000,
                'windows': {'5h': {'used': 99, 'resets_at': 9000}}})
            with patch.object(usage, 'STATE', state), patch.object(usage, 'claude_config',
                    return_value=(state, {'oauthAccount': {'accountUuid': 'account-b'}})):
                self.assertEqual(usage.cached_claude(), {})

    def test_existing_statusline_receives_identical_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            previous = {'command': f'{sys.executable} -c "import sys; sys.stdout.write(sys.stdin.read())"'}
            usage.save_json(state / 'previous-statusline.json', previous)
            import io
            incoming, outgoing = io.BytesIO(b'{"rate_limits":{}}'), io.BytesIO()
            with patch.object(usage, 'STATE', state), patch.object(sys, 'stdin') as stdin, \
                    patch.object(sys, 'stdout') as stdout:
                stdin.buffer, stdout.buffer = incoming, outgoing
                usage.capture_claude_statusline()
            self.assertEqual(outgoing.getvalue(), b'{"rate_limits":{}}')

    def test_rpc_handles_notification_and_response_in_same_read(self):
        code = '''import json, sys
for line in sys.stdin:
 msg=json.loads(line)
 if 'id' in msg:
  print(json.dumps({'method':'notice'}))
  print(json.dumps({'id':msg['id'],'result':{'ok':True}}),flush=True)
'''
        rpc = usage.RPC([sys.executable, '-u', '-c', code])
        try:
            self.assertEqual(rpc.call('initialize'), {'ok': True})
            self.assertEqual(rpc.call('account/rateLimits/read'), {'ok': True})
        finally:
            rpc.close()


class AdditionalProviderTests(unittest.TestCase):
    def test_provider_lookup_finds_installed_cli_when_ssh_path_is_minimal(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(usage, 'CONFIG', {}), \
                patch.dict(os.environ, {'PATH': '/usr/bin', 'HOME': tmp}):
            binary = Path(tmp) / '.local/bin/agy'
            binary.parent.mkdir(parents=True)
            binary.touch(mode=0o755)
            self.assertEqual(usage.provider_binary('agy'), str(binary))
            with patch.dict(usage.CONFIG, {'agy_binary': '~/.local/bin/agy'}):
                self.assertEqual(usage.provider_binary('agy'), str(binary))

    def test_codex_identifies_a_stale_executable_override(self):
        with patch.object(usage, 'CONFIG', {'codex_binary': '/missing/codex'}), \
                self.assertRaisesRegex(RuntimeError, 'Configured codex_binary could not be executed'):
            usage.fetch_codex()

    def test_opencode_reports_expired_key_without_provider_body(self):
        error = usage.urllib.error.HTTPError('https://opencode.ai/inference/go/v1/usage', 401, '', {},
                    io.BytesIO(b'{"error":{"code":"api_key_expired","message":"private detail"}}'))
        with patch.object(usage.urllib.request, 'urlopen', side_effect=error), \
                self.assertRaisesRegex(RuntimeError, 'OpenCode Go key expired'):
            usage.opencode_go_usage('test-key')

    def test_refresh_keeps_each_new_provider_result_when_one_fails(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(usage, 'STATE', Path(tmp)), \
                patch.object(usage, 'fetch_claude', return_value={'windows': {}}), \
                patch.object(usage, 'fetch_codex', return_value={'windows': {}}), \
                patch.object(usage, 'fetch_antigravity', side_effect=RuntimeError('agy unavailable')), \
                patch.object(usage, 'fetch_grok', return_value={'windows': {'7d': {'used': 25}}}), \
                patch.object(usage, 'fetch_opencode', return_value={'windows': {'monthly': {'used': 30}}}):
            usage.refresh()
            providers = usage.read_json(Path(tmp) / 'usage.json')['providers']
        self.assertEqual(providers['Antigravity']['error'], 'agy unavailable')
        self.assertEqual(providers['Grok']['windows']['7d']['used'], 25)
        self.assertEqual(providers['OpenCode Go']['windows']['monthly']['used'], 30)

    def test_antigravity_keeps_model_groups_counts_and_unstarted_windows(self):
        payload = {'command': {'data': {'groups': [
            {'name': 'Gemini Models', 'buckets': [
                {'id': 'gemini-5h', 'window': '5h', 'remaining_fraction': 0.75,
                 'reset_time': '2026-12-13T08:00:00.123456789Z'},
                {'id': 'gemini-weekly', 'window': 'weekly', 'remaining_fraction': 1,
                 'reset_time': '1970-01-01T00:00:00Z'}]},
            {'name': 'Claude and GPT models', 'buckets': [
                {'id': '3p-weekly', 'window': 'weekly', 'remaining_amount': 42},
                {'id': 'missing', 'window': '5h'},
                {'id': 'disabled', 'disabled': True, 'remaining_fraction': 0}]},
        ]}}}
        with patch.object(usage.shutil, 'which', return_value='/bin/agy'), \
                patch.object(usage, 'antigravity_version', return_value=(1, 5, 22)), \
                patch.object(usage.subprocess, 'run', return_value=subprocess.CompletedProcess(
                    [], 0, json.dumps(payload))) as run:
            provider = usage.fetch_antigravity()
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], ['/bin/agy', 'usage', '--json'])
        five_hour, weekly, counted = provider['details']['limits']
        self.assertEqual(five_hour['used'], 25)
        self.assertAlmostEqual(five_hour['resets_at'], 1797148800.123456)
        self.assertEqual(weekly['used'], 0)
        self.assertIsNone(weekly['resets_at'])
        self.assertEqual(counted['remaining'], 42)
        snapshot = {'providers': {'Antigravity': provider}}
        body = '\n'.join(line for line, _ in modal.detail_lines(snapshot, provider['observed_at']))
        self.assertIn('Gemini Models / Weekly', body)
        self.assertIn('Claude and GPT models / Weekly 42 remaining', body)

    def test_antigravity_1_5_20_uses_legacy_quota_command(self):
        payload = {'num_turns': 0, 'command': {'data': {'groups': [{'name': 'Gemini Models', 'buckets': [
            {'id': 'gemini-weekly', 'window': 'weekly', 'remaining_fraction': 0.5}]}]}}}
        with patch.object(usage, 'provider_binary', return_value='/opt/homebrew/bin/agy'), \
                patch.object(usage.subprocess, 'run', side_effect=[
                    subprocess.CompletedProcess([], 0, '1.5.20\n', ''),
                    subprocess.CompletedProcess([], 0, json.dumps(payload), '')]) as run:
            snapshot = usage.fetch_antigravity()
        self.assertEqual(run.call_args_list[0].args[0], ['/opt/homebrew/bin/agy', '--version'])
        self.assertEqual(run.call_args_list[1].args[0], ['/opt/homebrew/bin/agy', '-p', '/usage', '--output-format', 'json'])
        self.assertEqual(snapshot['details']['limits'][0]['used'], 50)
        self.assertEqual(snapshot['source'], 'agy /usage')

    def test_antigravity_skips_versions_that_treat_usage_as_a_prompt(self):
        with patch.object(usage, 'provider_binary', return_value='/bin/agy'), \
                patch.object(usage, 'antigravity_version', return_value=(1, 1, 10)), \
                patch.object(usage, 'cli_json') as probe, self.assertRaisesRegex(RuntimeError, 'Update agy'):
            usage.fetch_antigravity()
        probe.assert_not_called()

    def test_grok_reads_new_cli_or_legacy_billing_without_a_session(self):
        new = {'status': 'ok', 'plan': 'Pro', 'period': 'monthly', 'usedPercent': 12, 'resetsAt': 2000}
        legacy = {'config': {'creditUsagePercent': 48, 'currentPeriod': {'type': 'USAGE_PERIOD_TYPE_WEEKLY',
                   'end': '2026-01-01T00:00:00Z'}}, 'subscription_tier': 'Super'}
        with patch.object(usage.shutil, 'which', return_value='/bin/grok'), \
                patch.object(usage, 'cli_json', return_value=new) as cli, patch.object(usage, 'RPC') as rpc:
            self.assertEqual(usage.fetch_grok()['windows'], {'monthly': {'used': 12, 'resets_at': 2000}})
            cli.assert_called_once_with(['/bin/grok', 'usage', '--json'], timeout=10)
            rpc.assert_not_called()
            cli.side_effect = subprocess.CalledProcessError(2, [])
            client = rpc.return_value
            client.call.side_effect = [{'authMethods': [{'id': 'cached_token'}]}, {}, legacy]
            provider = usage.fetch_grok()
            self.assertEqual(provider['windows']['7d']['used'], 48)
            self.assertEqual(provider['details'], {'plan': 'Super'})
            self.assertEqual([call.args[0] for call in client.call.call_args_list],
                             ['initialize', 'authenticate', '_x.ai/billing'])
            client.close.assert_called_once()
        del legacy['config']['creditUsagePercent']
        self.assertEqual(usage.grok_windows(legacy), {})
        self.assertEqual(usage.grok_windows({'config': {'monthlyLimit': {'val': 2000}, 'used': {'val': 500}}}),
                         {'monthly': {'used': 25, 'resets_at': None}})

    def test_opencode_cli_reads_millisecond_resets_and_go_windows(self):
        payload = {'data': {'go': {'rolling': {'percent': 0, 'resetsAt': 2200000},
                                   'weekly': {'percent': 75}, 'monthly': {'percent': 10}},
                            'workspace': {'name': 'private workspace'}}}
        with patch.dict(os.environ, {}, clear=True), patch.object(usage.shutil, 'which', return_value='/bin/opencode'), \
                patch.object(usage, 'cli_json', return_value=payload), patch.object(usage, 'opencode_go_usage') as http:
            provider = usage.fetch_opencode()
        http.assert_not_called()
        self.assertEqual(provider['windows']['5h'], {'used': 0, 'resets_at': 2200})
        self.assertEqual(provider['windows']['monthly']['used'], 10)
        self.assertNotIn('private workspace', json.dumps(provider))

    def test_opencode_api_uses_local_go_key_and_omits_missing_meters(self):
        payload = {'usage': {'weekly': {'percent': 100, 'resetsAt': '2026-12-13T08:00:00Z'},
                             'rolling': {'status': 'ok'}}}
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'XDG_DATA_HOME': tmp}, clear=True), \
                patch.object(usage.shutil, 'which', return_value=None), \
                patch.object(usage.urllib.request, 'urlopen', return_value=io.StringIO(json.dumps(payload))) as http:
            usage.save_json(Path(tmp) / 'opencode/auth.json', {
                'opencode-go': {'type': 'api', 'key': 'go-secret'},
                'opencode': {'type': 'api', 'key': 'console-secret'}})
            provider = usage.fetch_opencode()
        request = http.call_args.args[0]
        self.assertEqual(request.full_url, 'https://opencode.ai/inference/go/v1/usage')
        self.assertEqual(request.get_header('Authorization'), 'Bearer go-secret')
        self.assertEqual(list(provider['windows']), ['7d'])
        self.assertEqual(provider['windows']['7d']['used'], 100)
        self.assertNotIn('secret', json.dumps(provider))


class InstallTests(unittest.TestCase):
    def test_custom_state_directory_and_config_survive_reinstall(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, state = root / 'home', root / 'custom-state'
            config = root / 'settings.toml'
            config.write_text('discover_saved_machines=false\nstate_dir=' + json.dumps(str(state)) + '\n')
            settings = home / '.claude/settings.json'
            settings.parent.mkdir(parents=True)
            settings.write_text(json.dumps({'statusLine': {'type': 'command', 'command': 'printf previous'}}))
            command = [sys.executable, str(Path(install.__file__)), '--home', str(home), '--no-reload']
            subprocess.run(command + ['--config', str(config)], check=True, capture_output=True)
            subprocess.run(command, check=True, capture_output=True)
            self.assertEqual((home / '.config/herdr-usage/config.toml').read_text(), config.read_text())
            self.assertEqual(usage.read_json(state / 'previous-statusline.json')['command'], 'printf previous')

    def test_remote_bundle_from_stdin(self):
        root = Path(install.__file__).parent
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            subprocess.run([sys.executable, '-', '--home', tmp, '--no-reload'],
                           input=(root / 'install-remote.py').read_text(),
                           text=True, capture_output=True, check=True)
            config = tomllib.loads((home / '.config/herdr/config.toml').read_text())
            command = shlex.split(config['ui']['tab_bar_right'][0]['command'])
            usage.save_json(home / '.local/state/herdr-usage/usage.json', {
                'attempted_at': time.time(), 'providers': {'Codex': {
                    'observed_at': time.time(), 'windows': {
                        '5h': {'used': 25, 'resets_at': None},
                        '7d': {'used': 45, 'resets_at': None}}},
                    'OpenCode Go': {'observed_at': time.time(), 'windows': {'monthly': {'used': 51}}}}})
            result = subprocess.run(command, env=dict(os.environ, HOME=tmp),
                                    capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.strip(), 'Usage')
            popup = shlex.split(config['keys']['command'][-1]['command'])
            result = subprocess.run(popup + ['--text'], env=dict(os.environ, HOME=tmp),
                                    capture_output=True, text=True, check=True)
            self.assertIn('75.0% remaining', result.stdout)
            self.assertIn('55.0% remaining', result.stdout)
            self.assertIn('OpenCode Go', result.stdout)
            self.assertIn('49.0% remaining', result.stdout)

    def test_preserves_local_and_remote_config_and_repeated_install(self):
        for original in ['onboarding = false\n[terminal]\nnew_cwd="~/workspace"\n[ui]\nagent_panel_sort="spaces"\n',
                         'onboarding=false\n[terminal]\nnew_cwd="/srv/projects"\n']:
            result = install.update_config(original, '/usr/bin/python3 /tmp/status.py')
            again = install.update_config(result, '/usr/bin/python3 /tmp/status.py')
            before, after = tomllib.loads(original), tomllib.loads(again)
            del after['ui']['tab_bar_right']
            del after['keys']['command'][-3:]
            if not after['keys']['command']:
                del after['keys']['command']
            if 'keys' not in before:
                del after['keys']
            if 'ui' not in before:
                del after['ui']
            self.assertEqual(before, after)
            self.assertEqual(result, again)

    def test_preserves_existing_custom_bar(self):
        with self.assertRaises(RuntimeError):
            install.update_config('[ui]\ntab_bar_right=[{type="hostname"}]\n', 'status')

    def test_full_install_preserves_hooks_and_previous_statusline(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            settings = home / '.claude/settings.json'
            settings.parent.mkdir()
            original = {'statusLine': {'type': 'command', 'command': 'printf old'},
                        'hooks': {'SessionStart': []}, 'permissions': {'allow': ['Read']}}
            settings.write_text(json.dumps(original))
            args = [sys.executable, str(Path(install.__file__)), '--home', tmp, '--no-reload']
            for _ in range(2):
                subprocess.run(args, check=True, capture_output=True)
            changed = json.loads(settings.read_text())
            self.assertEqual(changed['hooks'], original['hooks'])
            self.assertEqual(changed['permissions'], original['permissions'])
            saved = usage.read_json(home / '.local/state/herdr-usage/previous-statusline.json')
            self.assertEqual(saved, original['statusLine'])
            self.assertEqual((home / '.local/state/herdr-usage').stat().st_mode & 0o777, 0o700)

    def test_interpreter_alias_change_does_not_chain_wrapper_to_itself(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            args = [sys.executable, str(Path(install.__file__)), '--home', tmp, '--no-reload']
            subprocess.run(args, check=True, capture_output=True)
            settings = home / '.claude/settings.json'
            data = json.loads(settings.read_text())
            data['statusLine']['command'] = '/another/python ' + shlex.quote(
                str(home / '.local/share/herdr-usage/usage_status.py')) + ' --claude-statusline'
            settings.write_text(json.dumps(data))
            state = home / '.local/state/herdr-usage/previous-statusline.json'
            original = {'command': 'printf original', 'type': 'command'}
            usage.save_json(state, original)
            subprocess.run(args, check=True, capture_output=True)
            self.assertEqual(usage.read_json(state), original)


if __name__ == '__main__':
    unittest.main()
