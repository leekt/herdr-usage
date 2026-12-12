#!/usr/bin/env python3
"""Exercise a patched client against the stock server in a disposable session."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import pty
import select
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import time

ROOT = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--stock', required=True, type=Path)
    parser.add_argument('--patched', required=True, type=Path)
    parser.add_argument('--simulate-update', type=Path,
                        help='Install a separate client/launcher, then replace stock with this binary')
    args = parser.parse_args()
    stock_binary, patched_binary = args.stock.expanduser().resolve(), args.patched.expanduser().resolve()
    session = 'usage-smoke-' + str(os.getpid())
    # macOS Unix sockets need a short path; its default TMPDIR is too long.
    with tempfile.TemporaryDirectory(prefix='hu-', dir='/tmp') as tmp:
        config = Path(tmp) / 'herdr/config.toml'
        config.parent.mkdir()
        # Exercise the real UI and worker using synthetic cache data only.
        state = Path(tmp) / 'state'
        state.mkdir()
        now = time.time()
        (state / 'usage.json').write_text(json.dumps({'attempted_at': now, 'providers': {
            'Claude': {'windows': {}, 'attempted_at': now},
            'Codex': {'observed_at': now, 'windows': {'5h': {'used': 25, 'resets_at': None}}},
            'Antigravity': {'observed_at': now, 'details': {'limits': [
                {'pool': 'gemini-5h', 'display_name': 'Gemini Models / 5 hours', 'used': 15}]}},
            'Grok': {'observed_at': now, 'windows': {'7d': {'used': 35}}},
            'OpenCode Go': {'observed_at': now, 'windows': {'monthly': {'used': 45}}},
        }}))
        usage_config = Path(tmp) / 'usage.toml'
        usage_config.write_text('discover_saved_machines=false\nstate_dir=' + json.dumps(str(state)) + '\n')
        worker_log = Path(tmp) / 'worker.log'
        wrapper = Path(tmp) / 'worker.py'
        wrapper.write_text('import runpy, sys\nfrom pathlib import Path\n' +
                           'sys.path.insert(0, ' + repr(str(ROOT)) + ')\n' +
                           'try:\n    runpy.run_path(' + repr(str(ROOT / 'usage_modal.py')) + ', run_name="__main__")\n' +
                           'finally:\n    with Path(' + repr(str(worker_log)) + ').open("a") as log:\n        log.write("closed\\n")\n')
        command = shlex.join([sys.executable, str(wrapper), '--session'])
        config.write_text('onboarding=false\n[terminal]\ndefault_shell="/bin/sh"\n'
                          'shell_mode="non_login"\n[update]\nversion_check=false\n'
                          'manifest_check=false\n[ui]\ntab_bar_right=[{type="text",text=" Usage "}]\n'
                          '[[keys.command]]\nkey="prefix+u"\ntype="popup"\n'
                          'description="Usage"\nwidth="90%"\nheight="85%"\n'
                          'command=' + json.dumps(command) + '\n'
                          '[[keys.command]]\nkey="prefix+shift+s"\ntype="popup"\n'
                          'description="System"\nwidth="90%"\nheight="85%"\n'
                          'command=' + json.dumps(command + ' --system') + '\n'
                          '[[keys.command]]\nkey="prefix+shift+a"\ntype="popup"\n'
                          'description="Auto-approve"\nwidth="66%"\nheight="42%"\n'
                          'command=' + json.dumps(shlex.join([sys.executable, str(ROOT / 'approval.py'), '--popup'])) + '\n')
        env = {key: value for key, value in os.environ.items() if not key.startswith('HERDR_')}
        home = Path(tmp) / 'home'
        home.mkdir()
        # Saved SSH endpoints live in state, independently of config. Isolate every
        # user directory so a test client cannot attach to the user's real machines.
        env.update(HOME=str(home), XDG_CONFIG_HOME=tmp,
                   XDG_STATE_HOME=str(Path(tmp) / 'herdr-state'),
                   XDG_DATA_HOME=str(Path(tmp) / 'data'),
                   XDG_CACHE_HOME=str(Path(tmp) / 'cache'),
                   HERDR_USAGE_CONFIG=str(usage_config), TERM='xterm-256color')
        env.pop('SSH_AUTH_SOCK', None)
        env.pop('OPENCODE_API_KEY', None)
        if args.simulate_update:
            upstream = home / 'bin/herdr'
            upstream.parent.mkdir(parents=True)
            shutil.copy2(stock_binary, upstream)
            subprocess.run([sys.executable, str(ROOT / 'install-client.py'), str(patched_binary),
                            '--upstream', str(upstream)],
                           env=dict(env, HOME=str(home)), check=True, capture_output=True, text=True)
            assert upstream.read_bytes() == stock_binary.read_bytes()
            private_client = home / '.local/share/herdr-usage/client/herdr'
            patched_binary = home / '.local/bin/herdr-usage'
            client_before = private_client.read_bytes()
            launcher_before = patched_binary.read_bytes()
            replacement = upstream.with_suffix('.new')
            shutil.copy2(args.simulate_update.expanduser().resolve(), replacement)
            os.replace(replacement, upstream)
            assert private_client.read_bytes() == client_before
            assert patched_binary.read_bytes() == launcher_before
            expected_version = subprocess.check_output([str(upstream), '--version'], text=True)
            assert subprocess.check_output([str(patched_binary), '--version'], text=True) == expected_version
            guarded = subprocess.run([str(private_client), 'update'], env=env, capture_output=True, text=True)
            assert guarded.returncode != 0 and 'self-update is disabled for the managed Usage client' in guarded.stderr
            assert private_client.read_bytes() == client_before
            print('PASS: stock replacement preserves client/launcher; CLI follows updated stock; private self-update blocked')
        clients = []

        def launch(binary):
            master, slave = pty.openpty()
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', 54, 140, 0, 0))
            process = subprocess.Popen([str(binary), '--session', session], env=env,
                                       stdin=slave, stdout=slave, stderr=slave, start_new_session=True,
                                       preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0))
            os.close(slave)
            clients.append((process, master))
            return process, master

        def wait_text(master, needle, seconds=15):
            data, deadline = b'', time.monotonic() + seconds
            while time.monotonic() < deadline:
                if select.select([master], [], [], .2)[0]:
                    try:
                        data += os.read(master, 65536)
                    except OSError:
                        break
                    if needle in data:
                        return data
            raise AssertionError('Missing terminal output ' + repr(needle) + ': ' + repr(data[-1500:]))

        def panes():
            result = subprocess.run([str(stock_binary), '--session', session, 'pane', 'list'], env=env,
                                    check=True, text=True, capture_output=True)
            return json.loads(result.stdout)

        def drain(master, seconds=.5):
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                if select.select([master], [], [], .05)[0]:
                    try:
                        os.read(master, 65536)
                    except OSError:
                        return

        def detach(process, master):
            drain(master)
            os.write(master, b'\x02q')
            deadline = time.monotonic() + 8
            while process.poll() is None and time.monotonic() < deadline:
                drain(master, .1)
            process.wait(timeout=1)

        def wait_popup_exit(master, count):
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                drain(master, .1)
                if worker_log.exists() and worker_log.read_text().count('closed') >= count:
                    return
            raise AssertionError('Popup did not exit')

        try:
            stock, master = launch(stock_binary)
            wait_text(master, b'Usage')
            before = panes()
            approval = [sys.executable, str(ROOT / 'approval.py')]
            approval_env = dict(env, HERDR_BIN_PATH=str(stock_binary))
            sessions = json.loads(subprocess.check_output([str(stock_binary), 'session', 'list', '--json'],
                                                          env=approval_env, text=True))['sessions']
            socket = next(row['socket_path'] for row in sessions if row['name'] == session and row['running'])
            hook_env = dict(approval_env, HERDR_ENV='1', HERDR_PANE_ID='test-pane', HERDR_SOCKET_PATH=socket)
            payload = json.dumps({'conversationId': 'synthetic', 'toolCall': {'name': 'run_command'}})
            subprocess.run(approval + ['on', '--session', session, '--agent', 'agy'],
                           env=approval_env, check=True, capture_output=True)
            result = subprocess.check_output(approval + ['hook', 'agy'], env=hook_env, input=payload, text=True)
            assert json.loads(result) == {'decision': 'auto_approve'}
            subprocess.run(approval + ['off', '--session', session], env=approval_env, check=True, capture_output=True)
            result = subprocess.check_output(approval + ['hook', 'agy'], env=hook_env, input=payload, text=True)
            assert json.loads(result) == {'decision': 'allow'}
            print('PASS: Scoped approval hook enables and disables for the disposable Herdr session')
            detach(stock, master)
            client, master = launch(patched_binary)
            wait_text(master, b'Usage')
            drain(master)
            # Top-right button, SGR mouse press/release at column 137, row 1.
            os.write(master, b'\x1b[<0;137;1M\x1b[<0;137;1m')
            rendered = wait_text(master, b'55.0% remaining')
            assert '█'.encode() in rendered, 'quota chart did not render'
            for quota in (b'75.0% remaining', b'85.0% remaining', b'65.0% remaining'):
                assert quota in rendered, quota
            drain(master)
            os.write(master, b'\x1b')
            wait_popup_exit(master, 1)
            drain(master)
            os.write(master, b'\x02u')
            wait_text(master, b'75.0% remaining')
            drain(master)
            os.write(master, b'q')
            wait_popup_exit(master, 2)
            drain(master)
            # System sits immediately to the left of Usage.
            os.write(master, b'\x1b[<0;127;1M\x1b[<0;127;1m')
            wait_text(master, b'GiB')
            drain(master)
            os.write(master, b'q')
            wait_popup_exit(master, 3)
            drain(master)
            os.write(master, b'\x02S')
            wait_text(master, b'GiB')
            drain(master)
            os.write(master, b'\x1b')
            wait_popup_exit(master, 4)
            drain(master)
            os.write(master, b'\x02A')
            wait_text(master, b'Antigravity auto-approve is off')
            os.write(master, b'g')
            wait_text(master, b'for 30 more minute(s)')
            result = subprocess.check_output(approval + ['hook', 'agy'], env=hook_env, input=payload, text=True)
            assert json.loads(result) == {'decision': 'auto_approve'}
            os.write(master, b'g')
            drain(master)
            result = subprocess.check_output(approval + ['hook', 'agy'], env=hook_env, input=payload, text=True)
            assert json.loads(result) == {'decision': 'allow'}
            os.write(master, b'q')
            drain(master)
            after = panes()
            # Popup is session-modal, so the tiled pane identities must be identical.
            def ids(value):
                if isinstance(value, dict):
                    return ([value['pane_id']] if 'pane_id' in value else []) + sum(
                        (ids(child) for child in value.values()), [])
                if isinstance(value, list):
                    return sum((ids(child) for child in value), [])
                return []
            assert ids(before) == ids(after), (before, after)
            detach(client, master)
            print('PASS: Usage, System and Auto-approve popups; scoped in-session toggle; pane identities preserved')
        except Exception:
            for log in Path(tmp).rglob('*.log'):
                print(log.name + ': ' + log.read_text(errors='replace')[-1800:])
            raise
        finally:
            stopped = subprocess.run([str(stock_binary), 'session', 'stop', session, '--json'], env=env,
                                     capture_output=True, timeout=10)
            for process, master in clients:
                os.close(master)
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        try:
                            process.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            print('Client cleanup pending for test-only PID', process.pid)
            deleted = subprocess.run([str(stock_binary), 'session', 'delete', session, '--json'], env=env,
                                     capture_output=True, timeout=10)
            if deleted.returncode:
                print('Cleanup:', stopped.stderr.decode(), deleted.stderr.decode())
            else:
                print('Disposable session stopped and deleted')


if __name__ == '__main__':
    main()
