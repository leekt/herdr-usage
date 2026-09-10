#!/usr/bin/env python3
"""Live, read-only usage details in a Herdr terminal popup (Python 3.9+)."""
import argparse
import curses
import datetime
import json
import select
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import usage_status as usage
from machine_usage import MachineUsage, discover_machines


def duration(seconds):
    seconds = max(0, int(seconds))
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes = seconds // 60
    return (f'{days}d ' if days else '') + (f'{hours}h ' if hours else '') + f'{minutes}m'


def reset_text(value, now):
    if value is None:
        return 'Reset time not supplied'
    when = datetime.datetime.fromtimestamp(value).astimezone().strftime('%a %b %d, %H:%M %Z')
    return f'Resets {when}  ·  in {duration(value - now)}' if value > now else f'Reset passed ({when}); awaiting update'


def quota_lines(label, value, data, now):
    age = now - data.get('observed_at', 0)
    reset = value.get('resets_at') if value else None
    if not value or age > usage.EXPIRE_SECONDS or (reset is not None and reset <= now):
        return [(label + '  — unavailable', 'muted'),
                (reset_text(reset, now) if value else 'No current reading from this account', 'muted')]
    used = value['used']
    filled = max(0, min(24, round(used * 24 / 100)))
    mark = '  (stale)' if age > usage.STALE_SECONDS or data.get('error') else ''
    tone = 'red' if used >= 90 else 'yellow' if used >= 70 else 'green'
    return [(f'{label:<18} {used:5.1f}% used  /  {100-used:5.1f}% remaining{mark}', tone),
            ('█' * filled + '░' * (24 - filled) + '  ' + reset_text(reset, now), 'muted')]


def detail_lines(snapshot, now=None):
    now = time.time() if now is None else now
    lines = []
    for name in ('Claude', 'Codex'):
        data = snapshot.get('providers', {}).get(name, {})
        details = data.get('details') or {}
        plan = details.get('plan')
        lines.append((name + (f'  ·  {plan}' if plan else ''), 'heading'))
        for label, title in [('5h', '5 hours'), ('7d', 'Weekly')]:
            lines.extend(quota_lines(title, data.get('windows', {}).get(label), data, now))
            lines.append(('', 'normal'))
        for limit in details.get('limits', []):
            pool, minutes = limit.get('pool', ''), limit.get('minutes')
            if name == 'Claude' and pool in ('five_hour', 'seven_day'):
                continue
            if name == 'Codex' and pool == 'codex' and minutes in (300, 10080):
                continue
            supplied = limit.get('display_name')
            title = supplied.strip() if isinstance(supplied, str) else ''
            # A metered limit ID does not establish a public model name.
            # Older remote collectors lack display_name; preserve their readings too.
            unidentified = not title or title.casefold() == pool.casefold()
            if unidentified:
                title = 'Additional quota'
            if minutes:
                title += ' / ' + duration(minutes * 60)
            lines.extend(quota_lines(title, limit, data, now))
            if unidentified:
                lines.append(('Quota ID: ' + pool + '  ·  provider display name unavailable', 'muted'))
            lines.append(('', 'normal'))
        if details.get('tier'):
            lines.append(('Rate limit tier: ' + str(details['tier']), 'muted'))
        credits = details.get('credits') or {}
        if credits:
            if credits.get('unlimited'):
                credit_text = 'Unlimited'
            elif credits.get('balance') is not None:
                credit_text = str(credits['balance'])
            else:
                credit_text = 'Available' if credits.get('hasCredits') else 'None available'
            lines.append(('Additional credits: ' + credit_text, 'normal'))
        extra = details.get('extra_usage') or {}
        if extra:
            lines.append(('Extra usage: ' + ('enabled' if extra.get('is_enabled') else 'disabled'), 'normal'))
            if extra.get('is_enabled'):
                for key in ('utilization', 'used_credits', 'monthly_limit'):
                    if extra.get(key) is not None:
                        unit = '%' if key == 'utilization' else ' credits'
                        lines.append((f'  {key.replace("_", " ").title()}: {extra[key]}{unit}', 'normal'))
        if data.get('error'):
            lines.append((data['error'], 'red'))
        observed = data.get('observed_at')
        if observed:
            age = max(0, int(now - observed))
            state = 'stale' if age > usage.STALE_SECONDS or data.get('error') else 'fresh'
            lines.append((f'Updated {age}s ago · {state} · {data.get("source", "unknown source")}', 'muted'))
        else:
            lines.append(('Waiting for the first successful reading', 'muted'))
        if data.get('retry_at', 0) > now:
            lines.append(('Next attempt in ' + duration(data['retry_at'] - now), 'muted'))
        lines.extend([('', 'normal'), ('', 'normal')])
    lines.append(('Limits belong to the account signed in on this machine.', 'muted'))
    return lines


def tab_layout(machines, selected, width):
    """Keep the active tab visible and provide exact mouse hit regions, even when narrow."""
    rows, x, y = [], 1, 2
    for index, machine in enumerate(machines):
        label = f' {index + 1} {machine["label"]} '
        label = label[:max(1, width - 2)]
        if x > 1 and x + len(label) > width - 1:
            x, y = 1, y + 1
        rows.append((x, y, label, index, index == selected))
        x += len(label) + 1
    return rows, y + 2


def machine_lines(machine, entry, now=None):
    lines = [('Machine: ' + machine['label'] + '  ·  ' + machine['host'], 'heading')]
    if entry['error']:
        lines.extend([(entry['error'], 'red'), ('Press r to retry this machine.', 'muted'), ('', 'normal')])
    elif machine['id'] != 'local' and not entry['snapshot']:
        lines.extend([('Connecting…', 'muted'), ('', 'normal')])
    lines.extend(detail_lines(entry['snapshot'], now))
    return lines


def launch_refresh():
    return subprocess.Popen([sys.executable, str(Path(usage.__file__).resolve()), '--refresh'],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)


def session_frame(machines, model, catalog_error, now=None):
    return {'machines': [dict(id=machine['id'], label=machine['label'],
                             lines=machine_lines(machine, model.entries[machine['id']], now))
                         for machine in machines], 'error': catalog_error}


def stream_session():
    """Client-owned worker. Its stdin supplies the session IDs, never shell commands."""
    reader = sys.stdin.buffer.raw
    identities = json.loads(reader.readline())
    if not isinstance(identities, list) or not identities or not all(isinstance(x, str) for x in identities):
        raise ValueError('Expected a nonempty list of session machine IDs')
    machines, error = discover_machines(identities)
    model = MachineUsage(machines)
    last_attempt, process = 0, None
    try:
        while True:
            now = time.time()
            model.tick(now)
            if 'local' in model.entries and now - last_attempt >= usage.REFRESH_SECONDS and (process is None or process.poll() is not None):
                process, last_attempt = launch_refresh(), now
            print(json.dumps(session_frame(machines, model, error, now)), flush=True)
            if select.select([reader], [], [], 1)[0]:
                raw = reader.readline()
                if not raw:
                    break
                identity = json.loads(raw)
                if isinstance(identity, str) and identity in model.entries:
                    if identity == 'local':
                        last_attempt = 0
                    else:
                        model.request_refresh(identity)
    except BrokenPipeError:
        pass
    finally:
        model.close()
        if process is not None:
            process.poll()


def run(screen):
    curses.curs_set(0)
    screen.keypad(True)
    screen.timeout(250)
    curses.mousemask(curses.ALL_MOUSE_EVENTS)
    colors = {'normal': 0, 'heading': curses.A_BOLD, 'muted': curses.A_DIM,
              'green': 0, 'yellow': 0, 'red': curses.A_BOLD}
    if curses.has_colors():
        curses.start_color()
        curses.use_default_colors()
        for number, (name, color) in enumerate([('green', curses.COLOR_GREEN),
                ('yellow', curses.COLOR_YELLOW), ('red', curses.COLOR_RED),
                ('heading', curses.COLOR_CYAN)], 1):
            curses.init_pair(number, color, -1)
            colors[name] = curses.color_pair(number) | (curses.A_BOLD if name == 'heading' else 0)
    offset, last_attempt, process = 0, 0, None
    machines, catalog_error = discover_machines()
    model = MachineUsage(machines)
    selected = 0

    def put(y, x, text, attr=0):
        height, width = screen.getmaxyx()
        clean = ''.join(char for char in str(text) if char >= ' ' and char != '\x7f')
        if 0 <= y < height and x < width - 1:
            try:
                screen.addnstr(y, x, clean, max(0, width - x - 1), attr)
            except curses.error:
                pass  # Terminal resized between measuring and painting.

    try:
        while True:
            now = time.time()
            model.tick(now)
            if now - last_attempt >= usage.REFRESH_SECONDS and (process is None or process.poll() is not None):
                process, last_attempt = launch_refresh(), now
            height, width = screen.getmaxyx()
            tabs, start_row = tab_layout(machines, selected, width)
            machine = machines[selected]
            entry = model.entries[machine['id']]
            details = machine_lines(machine, entry, now)
            if catalog_error:
                details.insert(0, (catalog_error, 'red'))
            lines = [(part, tone) for text, tone in details
                     for part in (textwrap.wrap(text, max(1, width - 4),
                                               replace_whitespace=False) or [''])]
            viewport = max(1, height - start_row - 1)
            offset = max(0, min(offset, max(0, len(lines) - viewport)))
            screen.erase()
            put(0, 1, 'Usage  ·  Machines', colors['heading'])
            put(0, max(1, width - 5), '[×]', colors['muted'])
            put(1, 1, 'Claude + Codex  ·  account limits  ·  refreshes every 60s', colors['muted'])
            for x, y, label, index, active in tabs:
                put(y, x, label, curses.A_REVERSE | curses.A_BOLD if active else colors['heading'])
            for index, (text, tone) in enumerate(lines[offset:offset + viewport]):
                put(index + start_row, 2, text, colors[tone])
            refreshing = (process is not None and process.poll() is None) if selected == 0 else entry['future'] is not None
            put(height - 1, 1, ('Refreshing…  ' if refreshing else '') +
                'Esc / q close   Tab / ←→ machine   r refresh   ↑↓ scroll' +
                (f'   {offset+1}–{min(len(lines),offset+viewport)}/{len(lines)}' if len(lines) > viewport else ''),
                colors['muted'])
            screen.refresh()
            key = screen.getch()
            if key in (27, ord('q'), ord('Q')):
                break
            if key in (ord('r'), ord('R')):
                if selected == 0:
                    last_attempt = 0  # Collector still respects endpoint backoff/rate limits.
                else:
                    model.request_refresh(machine['id'])
            elif key in (9, curses.KEY_RIGHT, curses.KEY_LEFT, curses.KEY_BTAB):
                selected = (selected + (-1 if key in (curses.KEY_LEFT, curses.KEY_BTAB) else 1)) % len(machines)
                offset = 0
            elif ord('1') <= key <= ord('9') and key - ord('1') < len(machines):
                selected, offset = key - ord('1'), 0
            elif key in (curses.KEY_DOWN, ord('j')):
                offset += 1
            elif key in (curses.KEY_UP, ord('k')):
                offset -= 1
            elif key == curses.KEY_NPAGE:
                offset += viewport
            elif key == curses.KEY_PPAGE:
                offset -= viewport
            elif key == curses.KEY_MOUSE:
                try:
                    _, x, y, _, buttons = curses.getmouse()
                    if y == 0 and x >= width - 5 and buttons & (curses.BUTTON1_CLICKED | curses.BUTTON1_PRESSED):
                        break
                    if buttons & (curses.BUTTON1_CLICKED | curses.BUTTON1_PRESSED):
                        for tab_x, tab_y, label, index, _ in tabs:
                            if y == tab_y and tab_x <= x < tab_x + len(label):
                                selected, offset = index, 0
                                break
                    if buttons & curses.BUTTON4_PRESSED:
                        offset -= 3
                    elif buttons & getattr(curses, 'BUTTON5_PRESSED', 0):
                        offset += 3
                except curses.error:
                    pass
    finally:
        model.close()
        # A bounded refresh may finish after the popup closes, updating the shared cache.
        # Do not interrupt its app-server cleanup or an in-progress atomic cache write.
        if process is not None:
            process.poll()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--text', action='store_true', help='Print the same details for diagnostics')
    parser.add_argument('--machines', action='store_true', help='List available modal tabs without contacting remote machines')
    parser.add_argument('--session', action='store_true', help='Opt into the patched client’s session usage overlay')
    parser.add_argument('--stream', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.stream:
        stream_session()
    elif args.machines:
        machines, error = discover_machines()
        print('\n'.join(machine['label'] for machine in machines))
        if error:
            print(error, file=sys.stderr)
    elif args.text:
        print('\n'.join(text for text, _ in detail_lines(usage.read_json(usage.STATE / 'usage.json'))))
    else:
        curses.wrapper(run)


if __name__ == '__main__':
    main()
