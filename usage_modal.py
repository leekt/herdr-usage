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
import system_usage
from machine_usage import MachineUsage, discover_machines


def duration(seconds):
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f'{seconds}s'
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes = seconds // 60
    return (f'{days}d ' if days else '') + (f'{hours}h ' if hours else '') + f'{minutes}m'


def reset_text(value, now):
    if value is None:
        return 'Reset time not supplied'
    when = datetime.datetime.fromtimestamp(value).astimezone().strftime('%a %b %d, %H:%M %Z')
    return f'Resets {when}  ·  in {duration(value - now)}' if value > now else f'Reset passed ({when}); awaiting update'


def append_quota(lines, label, value, data, now, charts):
    age = now - data.get('observed_at', 0)
    reset = value.get('resets_at') if value else None
    if not usage.quota_is_current(value, data, now):
        reason = 'aged out' if usage.quota_aged_out(value, data, now) else 'unavailable'
        lines.append((label + '  — ' + reason, 'muted'))
        if value:
            lines.append((reset_text(reset, now), 'muted'))
        return
    mark = '  (stale)' if age > usage.STALE_SECONDS or data.get('error') else ''
    reset = reset_text(reset, now)
    if 'remaining' in value:
        lines.extend([(f"{label} {value['remaining']:,} remaining{mark}", 'normal'), (reset, 'muted')])
        return
    used = value['used']
    tone = 'red' if used >= 90 else 'yellow' if used >= 70 else 'green'
    lines.append((f'{label}  ·  {used:.1f}% used  /  {100-used:.1f}% remaining{mark}', 'normal'))
    if charts is not None:
        charts.append({'row': len(lines), 'used': used, 'reset': reset})
    width = 24
    filled, fraction = divmod(round(used * width * 8 / 100), 8)
    partial = '▏▎▍▌▋▊▉'[fraction - 1] if fraction else ''
    bar = '█' * filled + partial + '─' * (width - filled - len(partial))
    lines.append((bar + '  ' + reset, tone))


def detail_lines(snapshot, now=None):
    lines = []
    append_details(lines, snapshot, now)
    return lines


def append_details(lines, snapshot, now=None, charts=None):
    now = time.time() if now is None else now
    for name in usage.provider_names(snapshot):
        data = snapshot.get('providers', {}).get(name, {})
        details = data.get('details') or {}
        plan = details.get('plan')
        if lines:
            lines.append(('', 'normal'))
        lines.append((name + (f'  ·  {plan}' if plan else ''), 'heading'))
        values = data.get('windows', {})
        for label in usage.PROVIDER_WINDOWS[name]:
            if label in values or name in usage.DEFAULT_PROVIDERS:
                append_quota(lines, usage.WINDOW_TITLES[label], values.get(label), data, now, charts)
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
            append_quota(lines, title, limit, data, now, charts)
            if unidentified:
                lines.append(('Quota ID: ' + pool + '  ·  provider display name unavailable', 'muted'))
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
        aged_out = any(usage.quota_aged_out(value, data, now)
                       for value in [*values.values(), *details.get('limits', [])])
        if data.get('error') and not aged_out:
            lines.append((data['error'], 'red'))
        observed = data.get('observed_at')
        if observed:
            age = max(0, int(now - observed))
            state = 'stale' if age > usage.STALE_SECONDS or data.get('error') else 'fresh'
            state = 'aged out' if aged_out else state
            lines.append((f'Updated {duration(age)} ago · {state} · {data.get("source", "unknown source")}', 'muted'))
        elif not data.get('error'):
            lines.append(('Waiting for the first successful reading', 'muted'))
        if data.get('retry_at', 0) > now:
            lines.append(('Retry available in ' + duration(data['retry_at'] - now) + ' on request', 'muted'))
        elif data.get('cache_until', 0) > now:
            lines.append(('Cached · refresh available in ' + duration(data['cache_until'] - now), 'muted'))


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


def machine_lines(machine, entry, now=None, system=False, charts=None):
    lines = [('Machine: ' + machine['label'] + '  ·  ' + machine['host'], 'heading')]
    if entry['error']:
        lines.extend([(entry['error'], 'red'), ('Press r to retry this machine.', 'muted')])
    elif machine['id'] != 'local' and not entry['snapshot']:
        lines.append(('Connecting…', 'muted'))
    elif not system and machine['id'] != 'local' and entry['snapshot'].get('version', 0) < usage.SNAPSHOT_VERSION:
        lines.append(('Update this machine’s collector to show Antigravity, Grok, and OpenCode Go.', 'muted'))
    if system:
        lines.extend(system_usage.detail_lines(entry['snapshot'], now))
    else:
        append_details(lines, entry['snapshot'], now, charts)
    return lines


def launch_refresh():
    return subprocess.Popen([sys.executable, str(Path(usage.__file__).resolve()), '--refresh'],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)


def maybe_refresh_local(model, pending, process, last_attempt, now):
    if process is not None and process.poll() is None:
        return pending, process, last_attempt
    snapshot = model.entries.get('local', {}).get('snapshot', {})
    due = now - last_attempt >= usage.REFRESH_SECONDS and usage.has_aged_out_quota(snapshot, now)
    if pending or due:
        return False, launch_refresh(), now
    return False, process, last_attempt


def session_frame(machines, model, catalog_error, now=None):
    frames = []
    for machine in machines:
        charts = []
        lines = machine_lines(machine, model.entries[machine['id']], now, model.system, charts)
        frames.append(dict(id=machine['id'], label=machine['label'], lines=lines, charts=charts))
    return {'machines': frames, 'error': catalog_error}


def stream_session(system=False):
    """Client-owned worker. Its stdin supplies the session IDs, never shell commands."""
    reader = sys.stdin.buffer.raw
    identities = json.loads(reader.readline())
    if not isinstance(identities, list) or not identities or not all(isinstance(x, str) for x in identities):
        raise ValueError('Expected a nonempty list of session machine IDs')
    machines, error = discover_machines(identities)
    model = MachineUsage(machines, system=system)
    pending, process, last_attempt = not system, None, 0
    try:
        while True:
            now = time.time()
            model.tick(now)
            if not system and 'local' in model.entries:
                pending, process, last_attempt = maybe_refresh_local(model, pending, process, last_attempt, now)
            print(json.dumps(session_frame(machines, model, error, now)), flush=True)
            if select.select([reader], [], [], 1)[0]:
                raw = reader.readline()
                if not raw:
                    break
                identity = json.loads(raw)
                if isinstance(identity, str) and identity in model.entries:
                    if identity == 'local' and not system:
                        pending = True
                    else:
                        model.request_refresh(identity)
    except BrokenPipeError:
        pass
    finally:
        model.close()
        if process is not None:
            process.poll()


def run(screen, system=False):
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
    offset, pending, process, last_attempt = 0, not system, None, 0
    machines, catalog_error = discover_machines()
    model = MachineUsage(machines, system=system)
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
            if not system:
                pending, process, last_attempt = maybe_refresh_local(model, pending, process, last_attempt, now)
            height, width = screen.getmaxyx()
            tabs, start_row = tab_layout(machines, selected, width)
            machine = machines[selected]
            entry = model.entries[machine['id']]
            details = machine_lines(machine, entry, now, system)
            if catalog_error:
                details.insert(0, (catalog_error, 'red'))
            lines = [(part, tone) for text, tone in details
                     for part in (textwrap.wrap(text, max(1, width - 4),
                                               replace_whitespace=False) or [''])]
            viewport = max(1, height - start_row - 1)
            offset = max(0, min(offset, max(0, len(lines) - viewport)))
            screen.erase()
            put(0, 1, ('System' if system else 'Usage') + '  ·  Machines', colors['heading'])
            put(0, max(1, width - 5), '[×]', colors['muted'])
            put(1, 1, 'CPU · RAM · Disk · refreshes every 5s' if system else
                'On demand · Claude cached at least 1 hour', colors['muted'])
            for x, y, label, index, active in tabs:
                put(y, x, label, curses.A_REVERSE | curses.A_BOLD if active else colors['heading'])
            for index, (text, tone) in enumerate(lines[offset:offset + viewport]):
                put(index + start_row, 2, text, colors[tone])
            refreshing = (process is not None and process.poll() is None) if machine['id'] == 'local' and not system else entry['future'] is not None
            put(height - 1, 1, ('Refreshing…  ' if refreshing else '') +
                'Esc / q close   Tab / ←→ machine   r refresh   ↑↓ scroll' +
                (f'   {offset+1}–{min(len(lines),offset+viewport)}/{len(lines)}' if len(lines) > viewport else ''),
                colors['muted'])
            screen.refresh()
            key = screen.getch()
            if key in (27, ord('q'), ord('Q')):
                break
            if key in (ord('r'), ord('R')):
                if machine['id'] == 'local' and not system:
                    pending = True  # Collector still respects endpoint backoff/rate limits.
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
    parser.add_argument('--system', action='store_true', help='Show CPU, RAM and disk space')
    args = parser.parse_args()
    if args.stream:
        stream_session(args.system)
    elif args.machines:
        machines, error = discover_machines()
        print('\n'.join(machine['label'] for machine in machines))
        if error:
            print(error, file=sys.stderr)
    elif args.text:
        lines = system_usage.detail_lines(system_usage.collect()) if args.system else detail_lines(usage.read_json(usage.STATE / 'usage.json'))
        print('\n'.join(text for text, _ in lines))
    else:
        curses.wrapper(run, args.system)


if __name__ == '__main__':
    main()
