#!/usr/bin/env python3
"""On-demand CPU, memory and home-filesystem readings; standard library only."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time


def command(*args):
    return subprocess.check_output(args, text=True, timeout=5, stderr=subprocess.DEVNULL,
                                   env=dict(os.environ, LC_ALL='C'))


def linux_cpu():
    # guest/guest_nice are already included in user/nice.
    ticks = [int(value) for value in Path('/proc/stat').read_text().splitlines()[0].split()[1:9]]
    return sum(ticks), ticks[3] + ticks[4]


def cpu_percent(before, after):
    total, idle = after[0] - before[0], after[1] - before[1]
    if total <= 0 or not 0 <= idle <= total:
        raise ValueError('CPU sample unavailable')
    return 100 * (total - idle) / total


def linux_memory(text):
    values = {key: int(value) * 1024 for key, value in
              re.findall(r'^(\w+):\s+(\d+) kB', text, re.M)}
    return memory(values['MemTotal'], values['MemAvailable'])


def memory(total, available):
    if total <= 0 or not 0 <= available <= total:
        raise ValueError('Invalid memory reading')
    return {'total': total, 'used': total - available, 'available': available}


def mac_memory(text, total):
    page_size = int(re.search(r'page size of (\d+) bytes', text).group(1))
    pages = {key: int(value) for key, value in re.findall(r'^([^:\n]+):\s+(\d+)\.', text, re.M)}
    available = sum(pages[key] for key in ('Pages free', 'Pages inactive', 'Pages speculative'))
    return memory(total, available * page_size)


def collect():
    snapshot = {'observed_at': time.time(), 'errors': {}}
    try:
        if sys.platform == 'darwin':
            samples = re.findall(r'CPU usage:.*?([\d.]+)% idle',
                                 command('/usr/bin/top', '-l', '2', '-s', '1', '-n', '0'))
            snapshot['cpu'] = 100 - float(samples[-1])
        elif sys.platform.startswith('linux'):
            before = linux_cpu()
            time.sleep(.2)
            snapshot['cpu'] = cpu_percent(before, linux_cpu())
        else:
            raise ValueError('Unsupported platform')
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        snapshot['errors']['cpu'] = 'CPU reading unavailable'
    try:
        if sys.platform == 'darwin':
            snapshot['memory'] = mac_memory(command('/usr/bin/vm_stat'),
                                           int(command('/usr/sbin/sysctl', '-n', 'hw.memsize')))
        elif sys.platform.startswith('linux'):
            snapshot['memory'] = linux_memory(Path('/proc/meminfo').read_text())
        else:
            raise ValueError('Unsupported platform')
    except (OSError, ValueError, KeyError, AttributeError, subprocess.SubprocessError):
        snapshot['errors']['memory'] = 'RAM reading unavailable'
    try:
        path = Path.home()
        disk = shutil.disk_usage(path)
        snapshot['disk'] = dict(total=disk.total, used=disk.used, available=disk.free, path=str(path))
    except OSError:
        snapshot['errors']['disk'] = 'Disk reading unavailable'
    snapshot['observed_at'] = time.time()
    return snapshot


def gib(value):
    return f'{value / 1024**3:.1f} GiB'


def detail_lines(snapshot, now=None):
    if not snapshot:
        return [('Reading system usage…', 'muted')]
    lines = []
    for key, label in [('cpu', 'CPU'), ('memory', 'RAM'), ('disk', 'Disk')]:
        value = snapshot.get(key)
        if value is None:
            lines.extend([(label + ' — unavailable', 'heading'),
                          (snapshot.get('errors', {}).get(key, 'No reading supplied'), 'muted')])
        else:
            used = value if key == 'cpu' else 100 * value['used'] / value['total']
            tone = 'red' if used >= 90 else 'yellow' if used >= 70 else 'green'
            filled = max(0, min(24, round(used * 24 / 100)))
            lines.extend([(f'{label}  {used:.1f}% used', 'heading'),
                          ('█' * filled + '░' * (24 - filled), tone)])
            if key != 'cpu':
                lines.append((f'{gib(value["used"])} used / {gib(value["total"])} total'
                              f' · {gib(value["available"])} available', 'normal'))
            if key == 'disk':
                lines.append(('Filesystem containing ' + value.get('path', '~'), 'muted'))
        lines.append(('', 'normal'))
    lines.append(('RAM available includes reclaimable memory (inactive pages on macOS).', 'muted'))
    age = max(0, int((time.time() if now is None else now) - snapshot.get('observed_at', 0)))
    lines.append((f'Updated {age}s ago · refreshes every 5s while open', 'muted'))
    return lines


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--button', action='store_true')
    args = parser.parse_args()
    if args.button:
        print(' System ')
        return
    snapshot = collect()
    print(json.dumps(snapshot) if args.json else '\n'.join(text for text, _ in detail_lines(snapshot)))


if __name__ == '__main__':
    main()
