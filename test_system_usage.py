import json
import unittest
from unittest.mock import Mock, patch

import machine_usage as machines
import system_usage as system
import usage_modal as modal
from test_machine_usage import CATALOG, ImmediateExecutor


class SystemTests(unittest.TestCase):
    def test_linux_cpu_uses_interval_and_excludes_iowait(self):
        self.assertEqual(system.cpu_percent((1000, 400), (1200, 450)), 75)
        with self.assertRaises(ValueError):
            system.cpu_percent((1000, 400), (1000, 400))

    def test_memory_accounts_for_reclaimable_pages_and_page_size(self):
        self.assertEqual(system.linux_memory('MemTotal: 100 kB\nMemFree: 10 kB\nMemAvailable: 40 kB\n'),
                         {'total': 102400, 'used': 61440, 'available': 40960})
        text = ('Mach Virtual Memory Statistics: (page size of 16384 bytes)\n'
                'Pages free: 10.\nPages inactive: 20.\nPages speculative: 5.\n')
        memory = system.mac_memory(text, 100 * 16384)
        self.assertEqual(memory['used'], 65 * 16384)

    def test_failed_cpu_read_still_shows_ram_and_disk(self):
        with patch.object(system.sys, 'platform', 'darwin'), \
                patch.object(system, 'command', side_effect=[OSError(),
                    'page size of 4096 bytes\nPages free: 1.\nPages inactive: 1.\nPages speculative: 0.\n', '16384']), \
                patch.object(system.shutil, 'disk_usage', return_value=Mock(total=100, used=25, free=75)):
            snapshot = system.collect()
        self.assertIn('cpu', snapshot['errors'])
        self.assertEqual(snapshot['memory']['used'], 8192)
        self.assertEqual(snapshot['disk']['available'], 75)

    def test_system_refreshes_local_and_remote_without_provider_requests(self):
        executor = ImmediateExecutor()
        model = machines.MachineUsage(CATALOG, lambda m: {'cpu': 10 if m['id'] == 'local' else 75},
                                      executor, system=True)
        try:
            with patch.object(machines.usage, 'read_json') as read:
                model.tick(1000)
                model.tick(1001)
                self.assertEqual(executor.calls, 2)
                self.assertEqual(model.entries['local']['snapshot']['cpu'], 10)
                self.assertEqual(model.entries['remote']['snapshot']['cpu'], 75)
                model.tick(1005)
                self.assertEqual(executor.calls, 4)
                model.request_refresh('local')
                model.tick(1006)
                self.assertEqual(executor.calls, 5)
                read.assert_not_called()
        finally:
            model.close()

    def test_remote_system_uses_separate_collector_and_validates_metrics(self):
        payload = {'cpu': 25, 'memory': {'used': 50, 'total': 100, 'available': 50},
                   'disk': {'used': 0, 'total': 0, 'available': 0}, 'token': 'secret'}
        process = Mock(returncode=0)
        process.communicate.return_value = (json.dumps(payload), '')
        process.poll.return_value = 0
        with patch.object(machines.subprocess, 'Popen', return_value=process) as spawn:
            snapshot = machines.fetch_remote(CATALOG[1], system=True)
        self.assertEqual(spawn.call_args.args[0][-1], machines.REMOTE_SYSTEM_COMMAND)
        self.assertEqual(snapshot['cpu'], 25)
        self.assertNotIn('disk', snapshot)
        self.assertNotIn('secret', json.dumps(snapshot))
        text = '\n'.join(line for line, _ in system.detail_lines(snapshot))
        self.assertIn('CPU  25.0% used', text)
        self.assertIn('RAM  50.0% used', text)
        self.assertIn('Disk — unavailable', text)

    def test_system_popup_never_launches_subscription_refresh(self):
        class Screen:
            def getmaxyx(self): return 50, 130
            def keypad(self, _): pass
            def timeout(self, _): pass
            def erase(self): pass
            def addnstr(self, *args): pass
            def refresh(self): pass
            def getch(self): return ord('q')
        model = machines.MachineUsage(CATALOG, lambda _: {'cpu': 20}, ImmediateExecutor(), system=True)
        with patch.object(modal, 'discover_machines', return_value=(CATALOG, None)), \
                patch.object(modal, 'MachineUsage', return_value=model), \
                patch.object(modal, 'launch_refresh') as refresh, \
                patch.object(modal.curses, 'curs_set'), patch.object(modal.curses, 'mousemask'), \
                patch.object(modal.curses, 'has_colors', return_value=False):
            modal.run(Screen(), system=True)
        refresh.assert_not_called()


if __name__ == '__main__':
    unittest.main()
