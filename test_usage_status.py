import json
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
                        '7d': {'used': 45, 'resets_at': None}}}}})
            result = subprocess.run(command, env=dict(os.environ, HOME=tmp),
                                    capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.strip(), 'Usage')
            popup = shlex.split(config['keys']['command'][-1]['command'])
            result = subprocess.run(popup + ['--text'], env=dict(os.environ, HOME=tmp),
                                    capture_output=True, text=True, check=True)
            self.assertIn('75.0% remaining', result.stdout)
            self.assertIn('55.0% remaining', result.stdout)

    def test_preserves_local_and_remote_config_and_repeated_install(self):
        for original in ['onboarding = false\n[terminal]\nnew_cwd="~/workspace"\n[ui]\nagent_panel_sort="spaces"\n',
                         'onboarding=false\n[terminal]\nnew_cwd="/srv/projects"\n']:
            result = install.update_config(original, '/usr/bin/python3 /tmp/status.py')
            again = install.update_config(result, '/usr/bin/python3 /tmp/status.py')
            before, after = tomllib.loads(original), tomllib.loads(again)
            del after['ui']['tab_bar_right']
            after['keys']['command'].pop()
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
