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
        (state / 'usage.json').write_text(json.dumps({'attempted_at': time.time(), 'providers': {
            'Codex': {'observed_at': time.time(), 'windows': {'5h': {'used': 25, 'resets_at': None}}}}}))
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
                          'command=' + json.dumps(command) + '\n')
        env = {key: value for key, value in os.environ.items() if not key.startswith('HERDR_')}
        env.update(XDG_CONFIG_HOME=tmp, HERDR_USAGE_CONFIG=str(usage_config), TERM='xterm-256color')
        clients = []

        def launch(binary):
            master, slave = pty.openpty()
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', 42, 140, 0, 0))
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
            detach(stock, master)
            client, master = launch(patched_binary)
            wait_text(master, b'Usage')
            drain(master)
            # Top-right button, SGR mouse press/release at column 137, row 1.
            os.write(master, b'\x1b[<0;137;1M\x1b[<0;137;1m')
            wait_text(master, b'75.0% remaining')
            drain(master)
            os.write(master, b'\x1b')
            wait_popup_exit(master, 1)
            drain(master)
            os.write(master, b'\x02u')
            wait_text(master, b'75.0% remaining')
            drain(master)
            os.write(master, b'q')
            wait_popup_exit(master, 2)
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
            print('PASS: session overlay; mouse/shortcut open; Esc/q close; worker exits; pane identities preserved')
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
