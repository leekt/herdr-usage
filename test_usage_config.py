import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import machine_usage
import usage_config


class ConfigTests(unittest.TestCase):
    def test_defaults_and_explicit_config_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'settings.toml'
            with patch.dict(os.environ, {'HERDR_USAGE_CONFIG': str(path)}):
                self.assertEqual(usage_config.load_config(), {})
                path.write_text('refresh_seconds=120\ndiscover_saved_machines=false\n')
                self.assertEqual(usage_config.load_config()['refresh_seconds'], 120)
                path.write_text('refresh_seconds=0')
                with self.assertRaises(RuntimeError):
                    usage_config.load_config()

    def test_invalid_machine_targets_and_duplicate_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'settings.toml'
            with patch.dict(os.environ, {'HERDR_USAGE_CONFIG': str(path)}):
                for target in ('-oProxyCommand=bad', 'host name', ''):
                    path.write_text('[[machines]]\nid="remote"\nlabel="Remote"\ntarget=' + json.dumps(target))
                    with self.assertRaises(RuntimeError):
                        usage_config.load_config()
                path.write_text('[[machines]]\nid="local"\nlabel="Remote"\ntarget="host"')
                with self.assertRaises(RuntimeError):
                    usage_config.load_config()

    def test_session_filters_saved_machines_and_applies_config_overrides(self):
        profiles = [dict(id='dev', label='Old', target='old-host'),
                    dict(id='unrelated', label='Other session', target='other-host')]
        config = {'machines': [dict(id='dev', label='Development', target='dev-host')]}
        result = subprocess.CompletedProcess([], 0, json.dumps(profiles))
        with patch.object(machine_usage.usage, 'CONFIG', config), \
                patch.object(machine_usage.subprocess, 'run', return_value=result):
            found, error = machine_usage.discover_machines(['local', 'dev'])
        self.assertIsNone(error)
        self.assertEqual([m['id'] for m in found], ['local', 'dev'])
        self.assertEqual(found[1]['target'], 'dev-host')

    def test_manual_config_works_without_herdr_and_missing_session_ids_stay_visible(self):
        config = {'discover_saved_machines': False,
                  'machines': [dict(id='dev', label='Development', target='dev-host')]}
        with patch.object(machine_usage.usage, 'CONFIG', config), \
                patch.object(machine_usage.subprocess, 'run') as run:
            found, error = machine_usage.discover_machines(['local', 'dev', 'missing'])
        run.assert_not_called()
        self.assertEqual([m['id'] for m in found], ['local', 'dev', 'missing'])
        self.assertFalse(found[2]['enabled'])
        self.assertIn('no configured SSH target', error)

    def test_session_stream_uses_config_and_exits_on_client_disconnect(self):
        root = Path(__file__).resolve().parent
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            config = home / 'config.toml'
            state = home / 'state'
            state.mkdir()
            (state / 'usage.json').write_text(json.dumps({'attempted_at': time.time(), 'providers': {
                'Claude': {'windows': {}, 'attempted_at': time.time()},
                'Codex': {'observed_at': time.time(), 'windows': {'5h': {'used': 25, 'resets_at': None}}}}}))
            config.write_text('discover_saved_machines=false\nstate_dir=' + json.dumps(str(state)) +
                              '\n[[machines]]\nid="dev"\nlabel="Development"\ntarget="example.invalid"\nenabled=false\n')
            env = dict(os.environ, HERDR_USAGE_CONFIG=str(config))
            process = subprocess.Popen([sys.executable, str(root / 'usage_modal.py'), '--session', '--stream'],
                                       env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, text=True)
            output, errors = process.communicate('["local", "dev"]\n', timeout=10)
            self.assertEqual(process.returncode, 0, errors)
            frame = json.loads(output.splitlines()[0])
            self.assertEqual([m['id'] for m in frame['machines']], ['local', 'dev'])
            self.assertIn('75.0% remaining', json.dumps(frame['machines'][0]['lines']))
            self.assertIn('disabled', json.dumps(frame['machines'][1]['lines']))


if __name__ == '__main__':
    unittest.main()
