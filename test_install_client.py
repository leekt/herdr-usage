import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from client_launcher import uses_usage_client

ROOT = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location('install_client', ROOT / 'install-client.py')
INSTALL = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(INSTALL)
VERSION = json.loads((ROOT / 'client-build.json').read_text())['herdr_version']


class ClientInstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='usage install ')
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.source = self.home / 'built-herdr'
        self.upstream = self.home / 'bin/herdr'
        self.upstream.parent.mkdir()
        self.upstream.write_text('#!/bin/sh\nprintf "upstream:%s\\n" "$@"\n')
        self.upstream.chmod(0o755)
        self.original_upstream = self.upstream.read_bytes()
        self.data = self.home / '.local/share/herdr-usage'
        self.target = self.data / 'client/herdr'
        self.launcher = self.home / '.local/bin/herdr-usage'
        self.env = dict(os.environ, HOME=str(self.home), HERDR_USAGE_CONFIG=str(self.home / 'missing.toml'))
        self.make_client()

    def make_client(self, version=VERSION, protected=True, patch=2):
        info = dict(herdr_version=version, usage_patch=patch, self_update_disabled=protected)
        self.source.write_text('#!' + sys.executable + '\nimport json,sys\n' +
                               'if sys.argv[1:] == ["--usage-client-info"]:\n    print(' +
                               repr(json.dumps(info)) + ')\nelse:\n    print(json.dumps(sys.argv[1:]))\n')
        self.source.chmod(0o755)

    def install(self, *extra):
        return subprocess.run([sys.executable, str(ROOT / 'install-client.py'), str(self.source),
                               '--upstream', str(self.upstream), *map(str, extra)],
                              env=self.env, capture_output=True, text=True)

    def run_launcher(self, *args):
        return subprocess.run([str(self.launcher), *args], env=self.env,
                              capture_output=True, text=True, check=True).stdout

    def test_install_preserves_stock_and_reinstall_backs_up_private_client(self):
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.target.read_bytes(), self.source.read_bytes())
        self.assertEqual(self.upstream.read_bytes(), self.original_upstream)
        self.target.write_bytes(b'previous private client')
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        backups = list((self.home / '.local/state/herdr-usage/backups').glob('*/client'))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), b'previous private client')
        self.assertTrue(os.access(self.target, os.X_OK))

    def test_stock_update_cannot_replace_usage_client_or_launcher(self):
        # This stand-in updater atomically replaces its own executable, like Herdr.
        replacement = '#!/bin/sh\nprintf "updated-stock:%s\\n" "$@"\n'
        self.upstream.write_text('#!' + sys.executable + '\nfrom pathlib import Path\nimport os,sys\n' +
                                 'assert sys.argv[1:] == ["update", "--handoff"]\n' +
                                 'p=Path(__file__)\nt=p.with_suffix(".new")\n' +
                                 't.write_text(' + repr(replacement) + ')\nt.chmod(0o755)\nos.replace(t,p)\n')
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        private_before = self.target.read_bytes()
        launcher_before = self.launcher.read_bytes()
        self.run_launcher('update', '--handoff')
        self.assertEqual(self.upstream.read_text(), replacement)
        self.assertEqual(self.target.read_bytes(), private_before)
        self.assertEqual(self.launcher.read_bytes(), launcher_before)
        self.assertEqual(json.loads(self.run_launcher('--session', 'project with spaces')), ['--session', 'project with spaces'])
        self.assertIn('updated-stock:status', self.run_launcher('status'))

    def test_reinstall_keeps_stock_path_when_path_contains_a_launcher_wrapper(self):
        self.assertEqual(self.install().returncode, 0)
        wrapper = self.launcher.with_name('herdr')
        wrapper.write_text('#!/bin/sh\nexec "$(dirname "$0")/herdr-usage" "$@"\n')
        wrapper.chmod(0o755)
        env = dict(self.env, PATH=str(wrapper.parent) + os.pathsep + self.env['PATH'])
        result = subprocess.run([sys.executable, str(ROOT / 'install-client.py'), str(self.source)],
                                env=env, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.run_launcher('status').strip(), 'upstream:status')

    def test_stock_target_and_symlink_target_are_rejected_before_writes(self):
        link = self.home / 'stock-link'
        link.symlink_to(self.upstream)
        for target in (self.upstream, link):
            with self.subTest(target=target):
                result = self.install('--target', target)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('separate', result.stderr)
                self.assertEqual(self.upstream.read_bytes(), self.original_upstream)
                self.assertFalse(self.data.exists())

    def test_package_manager_can_retarget_stock_symlink(self):
        first = self.home / 'stock-v1'
        self.upstream.rename(first)
        self.upstream.symlink_to(first)
        self.assertEqual(self.install().returncode, 0)
        second = self.home / 'stock-v2'
        second.write_text('#!/bin/sh\necho updated-package\n')
        second.chmod(0o755)
        self.upstream.unlink()
        self.upstream.symlink_to(second)
        first.unlink()
        self.assertEqual(self.run_launcher('status').strip(), 'updated-package')
        self.assertEqual(json.loads(self.run_launcher()), [])

    def test_unprotected_stock_or_wrong_version_client_is_rejected(self):
        for kwargs in ({'version': '0.0.0'}, {'version': VERSION + '0'}, {'protected': False}, {'patch': 1}):
            with self.subTest(kwargs=kwargs):
                self.make_client(**kwargs)
                result = self.install()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('Expected the protected Usage client', result.stderr)
                self.assertFalse(self.data.exists())
                self.assertEqual(self.upstream.read_bytes(), self.original_upstream)
        self.source.write_text('#!/bin/sh\necho "herdr ' + VERSION + '"\n')
        self.assertNotEqual(self.install().returncode, 0)

    def test_shell_integration_preserves_content_is_idempotent_and_quotes_paths(self):
        rc = self.home / '.zshrc'
        original = 'export EXISTING_SETTING=kept\n'
        rc.write_text(original)
        for _ in range(2):
            result = self.install('--shell-rc', rc)
            self.assertEqual(result.returncode, 0, result.stderr)
        text = rc.read_text()
        self.assertTrue(text.startswith(original))
        self.assertEqual(text.count(INSTALL.BEGIN), 1)
        for shell in ('bash', 'zsh'):
            executable = shutil.which(shell)
            if executable:
                result = subprocess.run([executable, '-c', '. "$1"; herdr --session "a b"', 'test', str(rc)],
                                        env=self.env, check=True, text=True, capture_output=True)
                self.assertEqual(json.loads(result.stdout), ['--session', 'a b'])
        backups = list((self.home / '.local/state/herdr-usage/backups').glob('*/shell-rc'))
        self.assertTrue(any(p.read_text() == original for p in backups))

    def test_existing_shell_override_and_unmanaged_launcher_are_preserved(self):
        rc = self.home / '.zshrc'
        rc.write_text('alias herdr=my-herdr\n')
        result = self.install('--shell-rc', rc)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(rc.read_text(), 'alias herdr=my-herdr\n')
        self.assertFalse(self.data.exists())
        self.launcher.parent.mkdir(parents=True)
        self.launcher.write_text('unrelated program')
        result = self.install()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.launcher.read_text(), 'unrelated program')
        self.assertFalse(self.data.exists())

    def test_dry_run_does_not_write_installation(self):
        result = self.install('--dry-run', '--shell-rc', self.home / '.zshrc')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.data.exists())
        self.assertFalse(self.launcher.exists())
        self.assertFalse((self.home / '.zshrc').exists())

    def test_missing_private_client_reports_error_without_stock_fallback(self):
        self.assertEqual(self.install().returncode, 0)
        self.target.unlink()
        result = subprocess.run([str(self.launcher)], env=self.env, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Repair the installation', result.stderr)
        self.assertNotIn('upstream:', result.stdout)


class ClientRoutingTests(unittest.TestCase):
    def test_ui_launches(self):
        for args in ([], ['--session', 'api'], ['--session=api'], ['--remote', 'dev'],
                     ['--remote=dev', '--remote-keybindings=local', '--handoff'],
                     ['session', 'attach', 'api'], ['--session', 'api', 'client'],
                     ['--usage-client-info']):
            with self.subTest(args=args):
                self.assertTrue(uses_usage_client(args))

    def test_cli_commands_flags_and_unknown_arguments_stay_upstream(self):
        for args in (['update'], ['update', '--handoff'], ['channel', 'set', 'preview'],
                     ['--session', 'api', 'update'], ['--session=api', 'pane', 'list'],
                     ['--machine', 'dev', 'pane', 'list'], ['server'], ['server', 'reload-config'],
                     ['status'], ['--version'], ['--help'], ['--default-config'], ['--skill'],
                     ['session', 'stop', 'api'], ['future-command'], ['--future-option'], ['--session']):
            with self.subTest(args=args):
                self.assertFalse(uses_usage_client(args))


if __name__ == '__main__':
    unittest.main()
