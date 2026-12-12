import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import approval


class ApprovalTests(unittest.TestCase):
    def test_status_points_to_disabled_codex_hook_even_with_a_live_timer(self):
        info = SimpleNamespace(st_dev=1, st_ino=2, st_ctime_ns=3)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'CODEX_HOME': tmp}), \
                patch.object(approval.usage, 'STATE', Path(tmp)), \
                patch.object(approval, 'local_socket', return_value=(Path(tmp) / 'socket', info)):
            hooks = Path(tmp) / 'hooks.json'
            command = shlex.join([sys.executable, str(Path(approval.__file__).resolve()), 'hook', 'codex'])
            hooks.write_text(json.dumps({'hooks': {'PermissionRequest': [
                {'hooks': [{'command': 'other'}]}, {'hooks': [{'command': command}]}]}}))
            config = Path(tmp) / 'config.toml'
            config.write_text(f'[hooks.state."{hooks}:permission_request:1:0"]\nenabled = false\n')
            status = approval.local_action(None, 'on', 30, ('codex',))
            self.assertIn('Hook disabled', status)
            self.assertIn('/hooks', status)
            self.assertNotIn('auto-approve is on', status)
            config.write_text(f'[hooks.state."{hooks}:permission_request:1:0"]\ntrusted_hash = "test"\n')
            self.assertIn('auto-approve is on', approval.local_action(None, 'status', 30, ('codex',)))

    def test_managed_launcher_routes_approval_to_the_installed_collector(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            launcher = root / 'client_launcher.py'
            shutil.copy2(Path(__file__).with_name('client_launcher.py'), launcher)
            (root / 'approval.py').write_text('import sys\nprint(" ".join(sys.argv[1:]))\n')
            args = [sys.executable, str(launcher), 'approve', 'status', '--machine', 'development']
            self.assertEqual(subprocess.check_output(args, text=True).strip(), 'status --machine development')

    def test_session_leases_are_agent_specific_and_expire(self):
        socket = Path('/tmp/herdr/one.sock')
        info = SimpleNamespace(st_dev=1, st_ino=2, st_ctime_ns=3)
        replacement = SimpleNamespace(st_dev=1, st_ino=3, st_ctime_ns=4)
        codex = {'hook_event_name': 'PermissionRequest', 'session_id': 'test', 'tool_name': 'Bash'}
        agy = {'conversationId': 'test', 'toolCall': {'name': 'run_command'}}
        with tempfile.TemporaryDirectory() as tmp, patch.object(approval.usage, 'STATE', Path(tmp)), \
                patch.object(approval, 'local_socket', return_value=(socket, info)), \
                patch.object(approval, 'session_socket', return_value=(socket, info)) as hook_socket, \
                patch.dict(os.environ, {'HERDR_ENV': '1', 'HERDR_PANE_ID': 'w1:p1'}), \
                patch.object(approval.time, 'time', return_value=1000) as now:
            self.assertEqual(approval.hook_decision('codex', codex), {})
            self.assertEqual(approval.hook_decision('agy', agy), {'decision': 'allow'})
            approval.local_action(None, 'on', 10, ('codex', 'agy'))
            output = approval.hook_decision('codex', codex)
            self.assertEqual(output['hookSpecificOutput']['decision'], {'behavior': 'allow'})
            self.assertEqual(approval.hook_decision('agy', agy), {'decision': 'auto_approve'})
            self.assertEqual(approval.hook_decision('claude', codex), {})
            self.assertEqual(approval.hook_decision('codex', dict(codex, tool_name='AskUserQuestion')), {})
            hook_socket.return_value = (socket, replacement)
            self.assertEqual(approval.hook_decision('agy', agy), {'decision': 'allow'})
            hook_socket.return_value = (socket, info)
            approval.local_action(None, 'off', 10, ('codex',))
            self.assertEqual(approval.hook_decision('codex', codex), {})
            self.assertEqual(approval.hook_decision('agy', agy), {'decision': 'auto_approve'})
            now.return_value = 1600
            self.assertEqual(approval.hook_decision('agy', agy), {'decision': 'allow'})

    def test_remote_uses_saved_target_and_session_and_quotes_args(self):
        profiles = [{'id': 'dev', 'label': 'Development', 'target': 'host', 'session': 'agents', 'enabled': True},
                    {'id': 'offline', 'label': 'Offline', 'target': 'other', 'session': 'default', 'enabled': False}]
        with patch.object(approval, 'herdr_json', return_value=profiles), \
                patch.object(approval.subprocess, 'run', return_value=subprocess.CompletedProcess(
                    [], 0, 'enabled\n')) as run:
            self.assertEqual(approval.remote_action('Development', None, 'on', 20, ('agy',)), 'enabled')
            command = run.call_args.args[0]
            self.assertEqual(command[-3:-1], ['--', 'host'])
            self.assertIn('StrictHostKeyChecking=yes', command)
            self.assertEqual(shlex.split(command[-1])[-7:], ['on', '--session', 'agents', '--minutes', '20',
                                                              '--agent', 'agy'])
            with self.assertRaisesRegex(RuntimeError, 'enabled saved Herdr machine'):
                approval.remote_action('offline', None, 'on', 20, ('agy',))
            run.assert_called_once()

    def test_bundle_approval_install_preserves_hooks_and_registers_without_arming(self):
        root = Path(__file__).parent
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            codex = home / '.codex/hooks.json'
            codex.parent.mkdir()
            existing = {'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': 'my-review'}]}
            codex.write_text(json.dumps({'hooks': {'PermissionRequest': [existing]}}))
            args = [sys.executable, '-', '--home', tmp, '--no-reload', '--auto-approve',
                    '--approval-agent', 'claude', '--approval-agent', 'opencode']
            for _ in range(2):
                subprocess.run(args, input=(root / 'install-remote.py').read_text(), capture_output=True,
                               text=True, check=True, env={'HOME': tmp, 'PATH': os.environ['PATH']})
            hooks = json.loads(codex.read_text())['hooks']['PermissionRequest']
            self.assertEqual(hooks[0], existing)
            self.assertEqual(len(hooks), 2)
            self.assertEqual(shlex.split(hooks[1]['hooks'][0]['command'])[-2:], ['hook', 'codex'])
            agy = json.loads((home / '.gemini/config/hooks.json').read_text())
            hook = agy['herdr-usage-auto-approve']['PreToolUse'][0]['hooks'][0]
            self.assertEqual(shlex.split(hook['command'])[-2:], ['hook', 'agy'])
            claude = json.loads((home / '.claude/settings.json').read_text())
            self.assertIn('PermissionRequest', claude['hooks'])
            plugin = (home / '.config/opencode/plugins/herdr-usage-auto-approve.js').read_text()
            self.assertIn(str(home / '.local/share/herdr-usage/approval.py'), plugin)
            self.assertFalse((home / '.local/state/herdr-usage/approvals').exists())


if __name__ == '__main__':
    unittest.main()
