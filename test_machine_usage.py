import concurrent.futures
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

import machine_usage as machines
import usage_modal as modal


CATALOG = [{'id': 'local', 'label': 'Local', 'host': 'local-host', 'enabled': True},
           {'id': 'remote', 'label': 'Development', 'host': 'development-host',
            'target': 'development-host', 'enabled': True}]


def snapshot(used):
    return {'providers': {'Codex': {'observed_at': 1000,
            'windows': {'5h': {'used': used, 'resets_at': 2000}}}}}


class ImmediateExecutor:
    def __init__(self):
        self.calls = 0

    def submit(self, fetcher, machine):
        self.calls += 1
        future = concurrent.futures.Future()
        try:
            future.set_result(fetcher(machine))
        except Exception as error:
            future.set_exception(error)
        return future

    def shutdown(self, **kwargs):
        pass


class MachineTests(unittest.TestCase):
    def test_saved_machine_is_listed_without_connecting_to_it(self):
        result = subprocess.CompletedProcess([], 0, json.dumps([
            {'id': 'remote', 'label': 'Development', 'target': 'development-host', 'enabled': False}]))
        with patch.object(machines.subprocess, 'run', return_value=result) as run:
            found, error = machines.discover_machines()
        self.assertIsNone(error)
        self.assertEqual([item['label'] for item in found], ['Local', 'Development'])
        self.assertFalse(found[1]['enabled'])
        self.assertEqual(run.call_args.args[0][-3:], ['machine', 'list', '--json'])

    def test_machine_data_is_separate_and_requests_are_throttled(self):
        executor = ImmediateExecutor()
        model = machines.MachineUsage(CATALOG, lambda _: snapshot(75), executor)
        try:
            with patch.object(machines.usage, 'read_json', return_value=snapshot(10)):
                model.tick(1000)
                model.tick(1001)
                model.tick(1010)
                model.tick(5000)
            self.assertEqual(executor.calls, 1)
            local = model.entries['local']['snapshot']['providers']['Codex']['windows']['5h']['used']
            remote = model.entries['remote']['snapshot']['providers']['Codex']['windows']['5h']['used']
            self.assertEqual((local, remote), (10, 75))
        finally:
            model.close()

    def test_offline_machine_remains_visible_without_local_values(self):
        def offline(_):
            raise RuntimeError('Machine is offline')
        model = machines.MachineUsage(CATALOG, offline, ImmediateExecutor())
        try:
            model.tick(1000)
            model.tick(1001)
            text = '\n'.join(line for line, _ in modal.machine_lines(CATALOG[1], model.entries['remote'], 1001))
            self.assertIn('Development', text)
            self.assertIn('Machine is offline', text)
            self.assertIn('5 hours  — unavailable', text)
            self.assertEqual(model.entries['remote']['snapshot'], {})
        finally:
            model.close()

    def test_close_cancels_remote_work(self):
        model = machines.MachineUsage(CATALOG, executor=ImmediateExecutor())
        model.close()
        self.assertTrue(model.stop.is_set())

    def test_remote_command_is_fixed_and_snapshot_excludes_secrets(self):
        payload = snapshot(45)
        payload['providers']['Codex']['accessToken'] = 'secret'
        process = unittest.mock.Mock()
        process.communicate.return_value = (json.dumps(payload), '')
        process.poll.return_value = 0
        process.returncode = 0
        with patch.object(machines.subprocess, 'Popen', return_value=process) as spawn:
            result = machines.fetch_remote(CATALOG[1])
        self.assertNotIn('secret', json.dumps(result))
        self.assertEqual(spawn.call_args.args[0][-3:], ['--', 'development-host', machines.REMOTE_COMMAND + ' --refresh'])

    def test_remote_preserves_new_provider_limits_and_filters_unknown_fields(self):
        payload = {'version': machines.usage.SNAPSHOT_VERSION, 'providers': {
            'Antigravity': {'observed_at': 1000, 'details': {'limits': [
                {'pool': 'gemini-5h', 'display_name': 'Gemini Models / 5 hours', 'used': 25, 'resets_at': 2000},
                {'pool': 'counted', 'display_name': 'Counted quota', 'remaining': 12, 'private': 'secret'}]}},
            'Grok': {'observed_at': 1000, 'windows': {'7d': {'used': 42}, 'unexpected': {'used': 30}}},
            'OpenCode Go': {'observed_at': 1000, 'windows': {'monthly': {'used': 60}}},
            'Unknown': {'error': 'secret'},
        }}
        process = unittest.mock.Mock(returncode=0)
        process.communicate.return_value = (json.dumps(payload), '')
        process.poll.return_value = 0
        with patch.object(machines.subprocess, 'Popen', return_value=process):
            result = machines.fetch_remote(CATALOG[1])
        self.assertNotIn('secret', json.dumps(result))
        self.assertEqual(result['version'], machines.usage.SNAPSHOT_VERSION)
        self.assertNotIn('Unknown', result['providers'])
        self.assertEqual(list(result['providers']['Grok']['windows']), ['7d'])
        rendered = '\n'.join(line for line, _ in modal.detail_lines(result, 1001))
        for text in ('Gemini Models / 5 hours', '12 remaining', '42.0% used', '60.0% used'):
            self.assertIn(text, rendered)

    def test_older_remote_collector_shows_its_reading_and_upgrade_message(self):
        entry = {'snapshot': snapshot(41), 'error': None}
        lines = '\n'.join(line for line, _ in modal.machine_lines(CATALOG[1], entry, 1000))
        self.assertIn('41.0% used', lines)
        self.assertIn('Update this machine’s collector', lines)

    def test_session_charts_reference_each_machines_quota_rows(self):
        model = machines.MachineUsage(CATALOG, executor=ImmediateExecutor())
        try:
            model.entries['local']['snapshot'] = snapshot(0)
            model.entries['remote']['snapshot'] = snapshot(100)
            frame = modal.session_frame(CATALOG, model, None, 1001)
            for machine, used, glyph, tone in zip(frame['machines'], (0, 100), ('─', '█'), ('green', 'red')):
                chart, = machine['charts']
                self.assertEqual(chart['used'], used)
                self.assertIn(f'{used:.1f}% used', machine['lines'][chart['row'] - 1][0])
                self.assertEqual(machine['lines'][chart['row']], (glyph * 24 + '  ' + chart['reset'], tone))
        finally:
            model.close()

    def test_ssh_connection_failure_is_distinct_from_authentication(self):
        process = unittest.mock.Mock(returncode=255)
        process.communicate.return_value = ('', 'ssh: connect to host example port 22: Permission denied')
        process.poll.return_value = 255
        with patch.object(machines.subprocess, 'Popen', return_value=process), \
                self.assertRaisesRegex(RuntimeError, 'SSH could not connect'):
            machines.fetch_remote(CATALOG[1])

    def test_real_modal_keyboard_and_mouse_select_remote(self):
        class Screen:
            def __init__(self, key):
                self.keys = iter([key, ord('q')])
                self.frames = []
                self.current = []

            def getmaxyx(self): return 50, 130
            def keypad(self, _): pass
            def timeout(self, _): pass
            def erase(self): self.current = []
            def addnstr(self, y, x, text, count, attr): self.current.append((y, x, text[:count], attr))
            def refresh(self): self.frames.append(self.current)
            def getch(self): return next(self.keys)

        tabs, _ = modal.tab_layout(CATALOG, 0, 130)
        remote_x, remote_y = tabs[1][:2]
        for key in (ord('2'), modal.curses.KEY_MOUSE):
            screen = Screen(key)
            model = machines.MachineUsage(CATALOG, lambda _: snapshot(75), ImmediateExecutor())
            process = unittest.mock.Mock()
            process.poll.return_value = 0
            with patch.object(modal, 'discover_machines', return_value=(CATALOG, None)), \
                    patch.object(modal, 'MachineUsage', return_value=model), \
                    patch.object(modal, 'launch_refresh', return_value=process), \
                    patch.object(modal.usage, 'read_json', return_value=snapshot(10)), \
                    patch.object(modal.time, 'time', return_value=1001), \
                    patch.object(modal.curses, 'curs_set'), patch.object(modal.curses, 'mousemask'), \
                    patch.object(modal.curses, 'has_colors', return_value=False), \
                    patch.object(modal.curses, 'getmouse', return_value=(0, remote_x, remote_y, 0, modal.curses.BUTTON1_CLICKED)):
                modal.run(screen)
            first = '\n'.join(text for _, _, text, _ in screen.frames[0])
            second = '\n'.join(text for _, _, text, _ in screen.frames[1])
            self.assertIn('Development', first)
            self.assertIn('Machine: Local', first)
            self.assertIn('Machine: Development', second)
            self.assertIn('75.0% used', second)
            self.assertNotIn('10.0% used', second)

    def test_narrow_popup_keeps_machine_tab_clickable(self):
        tabs, start = modal.tab_layout(CATALOG, 1, 24)
        self.assertEqual(len(tabs), 2)
        for x, y, label, _, _ in tabs:
            self.assertLessEqual(x + len(label), 23)
            self.assertLess(y, start)

    def test_leaving_subscription_popup_open_does_not_repeat_local_refresh(self):
        class Screen:
            def __init__(self): self.keys = iter([-1, -1, ord('q')])
            def getmaxyx(self): return 50, 130
            def keypad(self, _): pass
            def timeout(self, _): pass
            def erase(self): pass
            def addnstr(self, *args): pass
            def refresh(self): pass
            def getch(self): return next(self.keys)
        model = machines.MachineUsage(CATALOG[:1], executor=ImmediateExecutor())
        process = unittest.mock.Mock()
        process.poll.return_value = 0
        with patch.object(modal, 'discover_machines', return_value=(CATALOG[:1], None)), \
                patch.object(modal, 'MachineUsage', return_value=model), \
                patch.object(modal, 'launch_refresh', return_value=process) as refresh, \
                patch.object(modal.usage, 'read_json', return_value=snapshot(10)), \
                patch.object(modal.time, 'time', side_effect=[1000, 5000, 9000]), \
                patch.object(modal.curses, 'curs_set'), patch.object(modal.curses, 'mousemask'), \
                patch.object(modal.curses, 'has_colors', return_value=False):
            modal.run(Screen())
        refresh.assert_called_once()


if __name__ == '__main__':
    unittest.main()
