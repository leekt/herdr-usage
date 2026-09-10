#!/usr/bin/env python3
"""Exercise a patched client against the stock server in a disposable session."""
import fcntl
import json
import os
from pathlib import Path
import pty
import select
import struct
import subprocess
import tempfile
import termios
import time

ROOT = Path(__file__).resolve().parent
STOCK = Path.home() / '.local/bin/herdr'
PATCHED = ROOT.parent / 'herdr/target/release/herdr'


def main():
    session = 'usage-smoke-' + str(os.getpid())
    # macOS Unix sockets need a short path; its default TMPDIR is too long.
    with tempfile.TemporaryDirectory(prefix='hu-', dir='/private/tmp') as tmp:
        config = Path(tmp) / 'herdr/config.toml'
        config.parent.mkdir()
        command = '/usr/bin/python3 ' + str(ROOT / 'usage_modal.py')
        config.write_text('onboarding=false\n[terminal]\ndefault_shell="/bin/sh"\n'
                          'shell_mode="non_login"\n[update]\nversion_check=false\n'
                          'manifest_check=false\n[ui]\ntab_bar_right=[{type="text",text=" Usage "}]\n'
                          '[[keys.command]]\nkey="prefix+u"\ntype="popup"\n'
                          'description="Usage"\nwidth="90%"\nheight="85%"\n'
                          'command=' + json.dumps(command) + '\n')
        env = {key: value for key, value in os.environ.items() if not key.startswith('HERDR_')}
        env.update(XDG_CONFIG_HOME=tmp, TERM='xterm-256color')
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
            result = subprocess.run([str(STOCK), '--session', session, 'pane', 'list'], env=env,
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
                logs = list(Path(tmp).rglob('herdr-server.log'))
                if logs and logs[0].read_text().count('pane child exited') >= count:
                    return
            raise AssertionError('Popup did not exit')

        try:
            stock, master = launch(STOCK)
            wait_text(master, b'Usage')
            before = panes()
            detach(stock, master)
            client, master = launch(PATCHED)
            wait_text(master, b'Usage')
            drain(master)
            # Top-right button, SGR mouse press/release at column 137, row 1.
            os.write(master, b'\x1b[<0;137;1M\x1b[<0;137;1m')
            wait_text(master, b'account limits')
            drain(master)
            os.write(master, b'\x1b')
            wait_popup_exit(master, 1)
            drain(master)
            os.write(master, b'\x02u')
            wait_text(master, b'account limits')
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
            print('PASS: patched client + stock server; mouse opens; Esc closes; shortcut opens; q closes; panes preserved')
        except Exception:
            for log in Path(tmp).rglob('*.log'):
                print(log.name + ': ' + log.read_text(errors='replace')[-1800:])
            raise
        finally:
            stopped = subprocess.run([str(STOCK), 'session', 'stop', session, '--json'], env=env,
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
            deleted = subprocess.run([str(STOCK), 'session', 'delete', session, '--json'], env=env,
                                     capture_output=True, timeout=10)
            if deleted.returncode:
                print('Cleanup:', stopped.stderr.decode(), deleted.stderr.decode())
            else:
                print('Disposable session stopped and deleted')


if __name__ == '__main__':
    main()
